#include "lab_supervisor.hpp"
#include "program_paths.hpp"
#include <asterion/base/error.hpp>
#include <asterion/base/id.hpp>
#include <asterion/lab.pb.h>
#include <asterion/system/durable_file.hpp>
#include <asterion/system/environment.hpp>
#include <asterion/system/ipc/rpc_client.hpp>
#include <asterion/system/log.hpp>
#include <asterion/system/process/child.hpp>
#include <asterion/system/process/file_lock.hpp>
#include <asterion/system/process/owner.hpp>
#include <atomic>
#include <condition_variable>
#include <deque>
#include <fstream>
#include <mutex>
#include <thread>
#include <vector>

namespace asterion::terminal {
namespace fs = std::filesystem;
using namespace std::chrono_literals;
using Clock = std::chrono::steady_clock;

namespace {

std::string utf8(const fs::path& path)
{
    const auto value = path.u8string();
    return {value.begin(), value.end()};
}

// One heartbeat on Lab's private health endpoint, bounded to 1.5 s: whether it
// has finished starting.
bool heartbeat(const std::string& endpoint, const std::atomic<bool>& stop)
{
    ipc::RpcClient channel(endpoint, 1, PayloadBudget{256 * 1024}, 64 * 1024);
    ::lab::Request ping;
    ping.set_id(1);
    ping.mutable_get_health();
    auto pending = channel.request(ping.SerializeAsString(), 1500ms);
    while (pending.wait_for(0ms) != std::future_status::ready) {
        if (stop.load(std::memory_order_relaxed))
            channel.cancel();
        else
            channel.poll();
        std::this_thread::sleep_for(1ms);
    }
    ::lab::Response reply;
    if (!reply.ParseFromString(*pending.get()) || !reply.has_get_health())
        throw std::runtime_error("invalid lab health");
    return reply.get_health().ready();
}

} // namespace

struct LabSupervisor::Impl
{
    std::string endpoint() const
    {
        return utf8(sockets / "lab.sock");
    }

    std::string health_endpoint() const
    {
        return utf8(sockets / "lab.health");
    }

    // Lab's directories and logging defaults, and the built-in strategies.
    std::unique_ptr<ChildProcess> launch() const
    {
        if (const auto builtin = environment_path("ASTERION_BUILTIN_RESEARCH"))
            sync_builtin_research(*builtin, asterion_root() / "research");
        const auto folder = program_directory("lab");
        for (const auto* part : {"config", "logs", "data"})
            create_directories_durably(folder / part);
        if (const auto logging = folder / "config" / "logging.json"; !fs::exists(logging)) {
            const auto source = configuration_templates() / "lab-logging.json";
            std::ifstream input(source, std::ios::binary);
            if (!input)
                throw std::runtime_error("cannot read configuration default: " + source.string());
            replace_file_durably(logging, std::string{std::istreambuf_iterator<char>(input), {}});
        }
        const auto interpreter = python();
        if (!interpreter || !fs::is_regular_file(*interpreter))
            throw Error(
                ErrorCode::unavailable,
                "lab needs the Python runtime; it is installed at the first launch");
        fs::remove(endpoint());
        fs::remove(health_endpoint());
        const auto directory = folder / "data" / "lab";
        create_directories_durably(directory);
        // Isolated from the user's environment and site; no bytecode written.
        return std::make_unique<ChildProcess>(
            *interpreter,
            std::vector<std::string>{
                "-I",
                "-B",
                "-X",
                "faulthandler",
                "-m",
                "asterion_lab",
                "--owner-pid",
                std::to_string(current_process_id()),
                "--session",
                "lab",
                "--directory",
                utf8(directory),
                "--terminal-data",
                utf8(program_directory("terminal") / "data"),
                "--health-endpoint",
                health_endpoint(),
                "--endpoint",
                endpoint()
            },
            false,
            program_directory("lab") / "logs" / ("python-" + unique_process_id() + ".log"),
            true);
    }

    void start(bool automatic)
    {
        if (automatic)
            ++restarts;
        process.reset();
        try {
            process = launch();
            log::info("lab started: pid={}", process->id());
            answered = ready = false;
            failures = 0;
            started = Clock::now();
            probe = started + 200ms;
            error.clear();
        } catch (const std::exception& failure) {
            process.reset();
            error = failure.what();
            log::error("lab did not start: {}", failure.what());
        }
        retry = Clock::now() + 5s;
    }

    void stop()
    {
        if (process) {
            process->request_stop();
            process.reset();
        }
    }

    void supervise()
    {
        if (!wanted)
            return;
        if (process && process->exited()) {
            log::warn("lab exited: exit_code={}", process->exit_code());
            process.reset();
            error = "process exited; restarting";
        }
        if (process && Clock::now() >= probe) {
            probe = Clock::now() + 5s;
            try {
                ready = heartbeat(health_endpoint(), stop_flag);
                if (!ready)
                    probe = Clock::now() + 250ms;
                answered = true;
                failures = 0;
                error.clear();
            } catch (const std::exception& failure) {
                if (!answered && Clock::now() - started < 20s) {
                    probe = Clock::now() + 250ms;
                } else {
                    log::warn(
                        "lab heartbeat failed ({} in a row): {}",
                        failures + 1,
                        failure.what());
                    if (++failures >= 3 || !answered) {
                        error = "lab heartbeat unavailable";
                        stop();
                        retry = Clock::now() + 5s;
                    }
                }
            }
        }
        if (!process && Clock::now() >= retry)
            start(true);
    }

    // Lab is usable once it answers a heartbeat; until then its socket may not
    // exist yet. Waiting callers fail when it stops running or never answers.
    void answer_waiting()
    {
        if (waiting.empty())
            return;
        if (process && !answered)
            return;
        for (auto& promise : waiting) {
            if (!process)
                promise.set_exception(
                    std::make_exception_ptr(Error(
                        ErrorCode::unavailable,
                        error.empty() ? "lab did not start" : error)));
            else
                promise.set_value(ServiceEndpoint{"", "lab", 0, endpoint()});
        }
        waiting.clear();
    }

    Json report() const
    {
        if (!wanted)
            return nullptr;
        return {
            {"state",
                !process    ? "restarting"
                    : ready ? "ready"
                            : "starting"},
            {"pid", process ? process->id() : 0},
            {"restarts", restarts},
            {"error", error}
        };
    }

    void publish()
    {
        auto next = report();
        std::lock_guard lock(mutex);
        published = std::move(next);
    }

    // Runs `task` on the supervisor thread.
    void post(std::function<void()> task)
    {
        {
            std::lock_guard lock(mutex);
            if (stopping)
                throw Error(ErrorCode::unavailable, "lab supervisor is stopping");
            work.push_back(std::move(task));
        }
        wake.notify_one();
    }

    void run()
    {
        for (;;) {
            std::deque<std::function<void()>> jobs;
            {
                std::unique_lock lock(mutex);
                wake.wait_for(lock, 200ms, [&] {
                    return stopping || !work.empty();
                });
                if (stopping)
                    break;
                jobs.swap(work);
            }
            for (auto& job : jobs) {
                if (stop_flag.load(std::memory_order_relaxed))
                    break;
                job();
            }
            if (stop_flag.load(std::memory_order_relaxed))
                break;
            supervise();
            answer_waiting();
            publish();
        }
        stop();
        error = "the Terminal is closing";
        answer_waiting();
        // Drop queued serving() closures so their promises break immediately on shutdown.
        std::lock_guard lock(mutex);
        work.clear();
    }

    void shutdown() noexcept
    {
        try {
            stop_flag.store(true, std::memory_order_relaxed);
            {
                std::lock_guard lock(mutex);
                stopping = true;
            }
            wake.notify_one();
            if (supervisor.joinable())
                supervisor.join();
            std::error_code ignored;
            fs::remove_all(sockets, ignored);
        } catch (...) {
        }
    }

    explicit Impl(std::function<std::optional<fs::path>()> interpreter)
        : python(std::move(interpreter))
    {
        const auto state = program_directory("terminal") / "data";
        create_directories_durably(state);
        owner = std::make_unique<FileLock>(state, "services.lock");
        // Short and private: socket paths have a small length limit.
        sockets = fs::path("/tmp") / ("ast-" + instance.substr(0, 12));
        if (!fs::create_directory(sockets))
            throw std::runtime_error("cannot create the private service socket directory");
        fs::permissions(sockets, fs::perms::owner_all, fs::perm_options::replace);
        supervisor = std::jthread([this] {
            run();
        });
    }

    ~Impl() noexcept
    {
        shutdown();
    }

    std::function<std::optional<fs::path>()> python;
    std::unique_ptr<FileLock> owner;
    const std::string instance = unique_process_id();
    fs::path sockets;

    // Owned by the supervisor thread.
    bool wanted = false, answered = false, ready = false;
    std::unique_ptr<ChildProcess> process;
    Clock::time_point started{}, probe{}, retry{};
    unsigned failures = 0, restarts = 0;
    std::string error;
    // Callers of serving() waiting for Lab to answer its first heartbeat.
    std::vector<std::promise<ServiceEndpoint>> waiting;

    mutable std::mutex mutex;
    std::condition_variable wake;
    std::deque<std::function<void()>> work;
    Json published = nullptr;
    bool stopping = false;
    std::atomic<bool> stop_flag{false};
    std::jthread supervisor;
};

LabSupervisor::LabSupervisor(std::function<std::optional<fs::path>()> python)
    : impl_(std::make_unique<Impl>(std::move(python)))
{}

LabSupervisor::~LabSupervisor() = default;

void LabSupervisor::stop() noexcept
{
    impl_->shutdown();
}

Json LabSupervisor::view() const
{
    std::lock_guard lock(impl_->mutex);
    return impl_->published;
}

std::future<ServiceEndpoint> LabSupervisor::serving()
{
    auto promise = std::make_shared<std::promise<ServiceEndpoint>>();
    auto result = promise->get_future();
    impl_->post([impl = impl_.get(), promise] {
        impl->wanted = true;
        if (!impl->process) {
            impl->restarts = 0;
            impl->start(false);
        }
        impl->waiting.push_back(std::move(*promise));
        impl->answer_waiting();
        impl->publish();
    });
    return result;
}

std::future<void> LabSupervisor::restart()
{
    auto promise = std::make_shared<std::promise<void>>();
    auto result = promise->get_future();
    impl_->post([impl = impl_.get(), promise] {
        impl->wanted = true;
        impl->stop();
        impl->answered = impl->ready = false;
        impl->restarts = 0;
        impl->start(false);
        impl->publish();
        if (!impl->process)
            promise->set_exception(
                std::make_exception_ptr(Error(
                    ErrorCode::unavailable,
                    impl->error.empty() ? "lab did not start" : impl->error)));
        else
            promise->set_value();
    });
    return result;
}

std::future<std::uint64_t> LabSupervisor::clear_cache()
{
    auto promise = std::make_shared<std::promise<std::uint64_t>>();
    auto result = promise->get_future();
    impl_->post([impl = impl_.get(), promise] {
        const bool was_wanted = impl->wanted;
        impl->stop();
        impl->answered = impl->ready = false;
        std::exception_ptr failure;
        try {
            fs::remove_all(cache_directory());
        } catch (...) {
            failure = std::current_exception();
        }
        if (was_wanted) {
            impl->restarts = 0;
            impl->start(false);
        }
        impl->publish();
        if (failure)
            promise->set_exception(failure);
        else
            promise->set_value(cache_bytes());
    });
    return result;
}

fs::path LabSupervisor::cache_directory()
{
    return program_directory("lab") / "data" / "lab" / "warehouse-cache";
}

std::uint64_t LabSupervisor::cache_bytes()
{
    std::error_code ec;
    const auto dir = cache_directory();
    if (!fs::exists(dir, ec))
        return 0;
    std::uint64_t total = 0;
    for (fs::recursive_directory_iterator it(
             dir,
             fs::directory_options::skip_permission_denied,
             ec);
        !ec && it != fs::recursive_directory_iterator();
        it.increment(ec)) {
        std::error_code entry_ec;
        if (it->is_regular_file(entry_ec) && !entry_ec) {
            const auto size = it->file_size(entry_ec);
            if (!entry_ec)
                total += size;
        }
    }
    return total;
}

} // namespace asterion::terminal
