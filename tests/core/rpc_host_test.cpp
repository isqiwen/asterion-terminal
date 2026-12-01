#include "support/timing.hpp"
#include <asterion/system/rpc_host.hpp>
#include <asterion/base/error.hpp>
#include <asterion/system/ipc/rpc_client.hpp>
#include <asio.hpp>
#include <cerrno>
#include <csignal>
#include <unistd.h>
#include <filesystem>
#include <tuple>
#include <map>
#include <asterion/system/ipc/local_channel.hpp>
#include <asterion/system/process/child.hpp>
#include <asterion/system/thread_pool.hpp>
#include <gtest/gtest.h>
#include <atomic>
#include <future>
#include <thread>
using namespace asterion;
using namespace std::chrono_literals;

TEST(ServiceSignalsDeathTest, BrokenPipeDoesNotKillTheServiceAndTerminationStillStopsIt)
{
    GTEST_FLAG_SET(death_test_style, "threadsafe");
    ASSERT_EXIT(
        {
            // Do not inherit SIG_IGN from a Python/Node parent and get a false pass.
            struct sigaction action{};
            action.sa_handler = SIG_DFL;
            sigemptyset(&action.sa_mask);
            if (::sigaction(SIGPIPE, &action, nullptr) != 0)
                _exit(10);
            service::reset_stop_request();
            service::install_stop_signals();
            int pipe[2];
            if (::pipe(pipe) != 0)
                _exit(11);
            ::close(pipe[0]);
            errno = 0;
            const auto written = ::write(pipe[1], "test", 4);
            const auto failure = errno;
            ::close(pipe[1]);
            if (written != -1 || failure != EPIPE || service::stop_requested())
                _exit(12);
            if (::raise(SIGTERM) != 0 || !service::stop_requested())
                _exit(13);
            _exit(0);
        },
        ::testing::ExitedWithCode(0),
        "");
}

TEST(ServiceTransport, RequiresExactlyOneCompleteTransport)
{
    const std::string peer(64, 'a');
    EXPECT_NO_THROW((service::Transport{"/tmp/x", {}, 0, {}}.validate()));
    // Plain TCP without an identity, TLS with a complete one.
    EXPECT_NO_THROW((service::Transport{{}, "127.0.0.1", 9000, {}}.validate()));
    EXPECT_NO_THROW(
        (service::Transport{{}, "127.0.0.1", 9000, {"/cert", "/key", {peer}}}.validate()));
    EXPECT_THROW((service::Transport{}.validate()), std::invalid_argument);
    EXPECT_THROW(
        (service::Transport{"/tmp/x", "127.0.0.1", 9000, {}}.validate()),
        std::invalid_argument);
    EXPECT_THROW((service::Transport{{}, "127.0.0.1", 0, {}}.validate()), std::invalid_argument);
    EXPECT_THROW(
        (service::Transport{{}, "127.0.0.1", 9000, {"/cert", "", {peer}}}.validate()),
        std::invalid_argument);
    EXPECT_THROW(
        (service::Transport{{}, "127.0.0.1", 9000, {"/cert", "/key", {}}}.validate()),
        std::invalid_argument);
    EXPECT_THROW(
        (service::Transport{{}, "127.0.0.1", 9000, {"/cert", "/key", {"AA"}}}.validate()),
        std::invalid_argument);
    EXPECT_THROW(
        (service::Transport{"/tmp/x", {}, 0, {"/cert", "/key", {peer}}}.validate()),
        std::invalid_argument);
}

TEST(RpcHost, RecreatesTransientSocketDirectoryForLoginServices)
{
    const auto root = std::filesystem::path("/tmp") / ("ast-login-" + unique_process_id());
    const auto endpoint = root / "node.sock";
    Progress progress;
    {
        service::RpcHost host(
            {endpoint.string()},
            [](const auto&, std::string) -> service::RpcHost::Reply {
                return [] {
                    return std::optional<std::string>("ready");
                };
            },
            {},
            progress);
        EXPECT_TRUE(std::filesystem::exists(endpoint));
        EXPECT_EQ(std::filesystem::status(root).permissions(), std::filesystem::perms::owner_all);
    }
    EXPECT_FALSE(std::filesystem::exists(endpoint));
    // A leftover socket file from a crashed process is replaced on startup.
    {
        asio::io_context io;
        asio::local::stream_protocol::acceptor stale(io);
        stale.open();
        stale.bind(asio::local::stream_protocol::endpoint(endpoint.string()));
        stale.close();
        ASSERT_TRUE(std::filesystem::exists(endpoint));
        service::RpcHost recovered(
            {endpoint.string()},
            [](const auto&, std::string) -> service::RpcHost::Reply {
                return [] {
                    return std::optional<std::string>("ready");
                };
            },
            {},
            progress);
        EXPECT_TRUE(std::filesystem::exists(endpoint));
    }
    std::filesystem::remove(root);
}

TEST(RpcHost, StreamingRepliesShareIoAndReturnToRequestsAfterTheirFinalFrame)
{
    service::reset_stop_request();
    using Host = service::RpcHost;
    service::Transport transport;
    transport.endpoint = "/tmp/ast-stream-" + unique_process_id() + ".sock";
    Progress progress;
    Host server(
        transport,
        [](const auto&, std::string request) -> Host::Reply {
            if (request == "watch")
                return [sequence = 0]() mutable -> std::optional<Host::Message> {
                    ++sequence;
                    return Host::Message(std::to_string(sequence), sequence < 3);
                };
            return [request] {
                return std::optional<std::string>(request);
            };
        },
        {},
        progress);
    auto running = std::async(std::launch::async, [&] {
        return server.run();
    });

    struct Stop
    {
        ~Stop()
        {
            service::request_stop();
        }
    } stop;

    auto watcher = ipc::Channel::connect(transport.endpoint, 1s);
    watcher.send("watch", 1s);
    EXPECT_EQ(watcher.receive(1s), "1");
    auto control = ipc::Channel::connect(transport.endpoint, 1s);
    control.send("control", 1s);
    EXPECT_EQ(control.receive(1s), "control");
    EXPECT_EQ(watcher.receive(1s), "2");
    EXPECT_EQ(watcher.receive(1s), "3");
    watcher.send("next request", 1s);
    EXPECT_EQ(watcher.receive(1s), "next request");
    service::request_stop();
    ASSERT_EQ(running.wait_for(1s), std::future_status::ready);
    EXPECT_TRUE(running.get());
}

TEST(RpcHost, PendingRepliesLeaveReadAndControlConnectionsAvailable)
{
    service::reset_stop_request();
    const auto endpoint = "/tmp/ast-rpc-" + unique_process_id() + ".sock";
    std::promise<void> completed;
    auto completion = completed.get_future().share();
    std::size_t pending = 0;
    std::promise<void> resources;
    auto stopped = resources.get_future().share();
    using Host = service::RpcHost;
    auto stage = Host::Stage::running;
    Host::Options options;
    options.connections = 26;
    options.request_bytes = 128;
    options.payload_bytes = 128;
    options.drain = 2s;
    Host::LocalEndpoint health_endpoint{endpoint + ".health", {}, 4, true};
    health_endpoint.request_bytes = 16;
    health_endpoint.handler = [&](const Host::Peer&, std::string request) -> Host::Reply {
        if (request == "release")
            completed.set_value();
        return [value = std::to_string(static_cast<int>(stage))] {
            return std::optional<std::string>(value);
        };
    };
    options.local_endpoints.push_back(std::move(health_endpoint));
    std::promise<void> private_accepted;
    auto accepted = private_accepted.get_future();
    options.local_endpoints.push_back(
        {endpoint + ".workers",
            [&](const Host::Peer&, std::string) -> Host::Reply {
                private_accepted.set_value();
                return [completion]() -> std::optional<std::string> {
                    if (completion.wait_for(0ms) != std::future_status::ready)
                        return {};
                    return "private completed";
                };
            },
            2,
            false,
            64});
    options.advance = [&](Host::Stage current) {
        stage = current;
        return stopped.wait_for(0ms) == std::future_status::ready;
    };
    service::Transport transport;
    transport.endpoint = endpoint;
    Progress progress;
    service::RpcHost server(
        transport,
        [&](const service::RpcHost::Peer& peer, std::string request) -> service::RpcHost::Reply {
            EXPECT_TRUE(peer.address.empty());
            if (request == "wait") {
                ++pending;
                return [completion]() -> std::optional<std::string> {
                    if (completion.wait_for(0ms) != std::future_status::ready)
                        return {};
                    completion.get();
                    return "done";
                };
            }
            return [value = std::to_string(pending)] {
                return std::optional<std::string>(value);
            };
        },
        std::move(options),
        progress);
    std::promise<bool> ended;
    auto drained = ended.get_future();
    std::jthread worker([&] {
        try {
            ended.set_value(server.run());
        } catch (...) {
            ended.set_exception(std::current_exception());
        }
    });

    struct Stop
    {
        ~Stop()
        {
            service::request_stop();
        }
    } stop;

    std::vector<ipc::Channel> waiting;
    for (int i = 0; i < 24; ++i) {
        auto peer = ipc::Channel::connect(endpoint, 1s);
        peer.send("wait", 1s);
        waiting.push_back(std::move(peer));
    }
    auto control = ipc::Channel::connect(endpoint, 1s);
    const auto deadline = std::chrono::steady_clock::now() + 2s;
    std::string observed;
    do {
        control.send("read", 1s);
        observed = control.receive(1s);
    } while (observed != "24" && std::chrono::steady_clock::now() < deadline);
    ASSERT_EQ(observed, "24");
    // The 24 pending four-byte inputs retain 96 bytes of the 128 even after their
    // handlers have taken ownership. The last two-byte reply stays retained
    // until the host's write completes, which may be after this side read it,
    // so 30 more always fit; 33 never do and are rejected before allocation.
    control.send(std::string(30, 'x'), 1s);
    EXPECT_EQ(control.receive(1s), "24");
    auto excess = ipc::Channel::connect(endpoint, 1s);
    // Rejection after the header can reach either send or receive.
    EXPECT_THROW(
        {
            excess.send(std::string(33, 'x'), 1s);
            excess.receive(1s);
        },
        Error);
    auto private_client = ipc::Channel::connect(endpoint + ".workers", 1s);
    private_client.send(std::string(32, 'x'), 1s);
    ASSERT_EQ(accepted.wait_for(1s), std::future_status::ready);
    auto oversized = ipc::Channel::connect(endpoint + ".health", 1s);
    EXPECT_THROW(
        {
            oversized.send(std::string(32, 'x'), 1s);
            oversized.receive(1s);
        },
        Error);
    auto health = ipc::Channel::connect(endpoint + ".health", 1s);
    health.send("read", 1s);
    EXPECT_EQ(health.receive(1s), std::to_string(static_cast<int>(Host::Stage::running)));
    service::request_stop();
    do {
        health.send("read", 1s);
        observed = health.receive(1s);
    } while (observed == "0" && std::chrono::steady_clock::now() < deadline);
    ASSERT_EQ(observed, std::to_string(static_cast<int>(Host::Stage::draining_replies)));
    health.send("release", 1s);
    static_cast<void>(health.receive(1s));
    for (auto& peer : waiting)
        EXPECT_EQ(peer.receive(1s), "done");
    EXPECT_EQ(private_client.receive(1s), "private completed");
    do {
        health.send("read", 1s);
        observed = health.receive(1s);
    } while (observed != "2" && std::chrono::steady_clock::now() < deadline);
    ASSERT_EQ(observed, std::to_string(static_cast<int>(Host::Stage::stopping_resources)));
    EXPECT_EQ(drained.wait_for(50ms), std::future_status::timeout);
    resources.set_value();
    ASSERT_EQ(drained.wait_for(1s), std::future_status::ready);
    EXPECT_TRUE(drained.get());
}

TEST(RpcHost, ShutdownDeadlineIncludesResourceOwnersAfterRepliesDrain)
{
    service::reset_stop_request();
    service::Transport transport;
    transport.endpoint = "/tmp/ast-drain-" + unique_process_id() + ".sock";
    service::RpcHost::Options options;
    options.drain = 50ms;
    options.advance = [](service::RpcHost::Stage stage) {
        EXPECT_EQ(stage, service::RpcHost::Stage::stopping_resources);
        return false; // An SDK owner has not finished release.
    };
    Progress progress;
    service::RpcHost server(
        transport,
        [](const service::RpcHost::Peer&, std::string) -> service::RpcHost::Reply {
            return [] {
                return std::optional<std::string>("unused");
            };
        },
        std::move(options),
        progress);
    service::request_stop();
    const auto started = std::chrono::steady_clock::now();
    EXPECT_FALSE(server.run());
    EXPECT_GE(std::chrono::steady_clock::now() - started, 50ms);
    EXPECT_LT(std::chrono::steady_clock::now() - started, 1s);
    // The caller exits without destroying owners; the socket must not outlive it.
    EXPECT_FALSE(std::filesystem::exists(transport.endpoint));
}

TEST(RpcHost, IncompleteDrainRetainsAdmittedReplyUntilProcessExit)
{
    service::reset_stop_request();
    service::Transport transport;
    transport.endpoint = "/tmp/ast-pending-" + unique_process_id() + ".sock";
    service::RpcHost::Options options;
    options.drain = 50ms;
    Progress progress;
    std::promise<void> accepted;
    std::weak_ptr<int> lifetime;
    service::RpcHost server(
        transport,
        [&](const auto&, std::string) -> service::RpcHost::Reply {
            auto state = std::make_shared<int>(1);
            lifetime = state;
            accepted.set_value();
            return [state] {
                return std::optional<std::string>{};
            };
        },
        std::move(options),
        progress);
    auto running = std::async(std::launch::async, [&] {
        return server.run();
    });

    struct Stop
    {
        ~Stop()
        {
            service::request_stop();
        }
    } stop;

    auto client = ipc::Channel::connect(transport.endpoint, 2s);
    client.send("accepted file work", 2s);
    ASSERT_EQ(accepted.get_future().wait_for(2s), std::future_status::ready);
    service::request_stop();
    ASSERT_EQ(running.wait_for(1s), std::future_status::ready);
    EXPECT_FALSE(running.get());
    // Production exits here. Destroying the request earlier would invalidate
    // coroutine locals that a file worker may still be reading or writing.
    EXPECT_FALSE(lifetime.expired());
}

TEST(RpcHost, FinishedPoolWorkIsAnsweredWithoutWaitingForAPeriodicCheck)
{
    service::reset_stop_request();
    service::Transport transport;
    transport.endpoint = "/tmp/ast-prompt-" + unique_process_id() + ".sock";
    ThreadPool pool(1, 8, service::wake_io_owner);
    Progress progress;
    service::RpcHost::Options options;
    // A missing completion wake must hit the request deadline before the timer.
    options.periodic_check = 1min;
    options.advance = [](service::RpcHost::Stage stage) {
        if (stage != service::RpcHost::Stage::running)
            service::wake_io_owner();
        return true;
    };
    service::RpcHost server(
        transport,
        [&](const auto&, std::string request) -> service::RpcHost::Reply {
            auto work = std::make_shared<std::future<void>>(pool.submit([](std::stop_token) {
                std::this_thread::sleep_for(200us);
            }));
            return [work, request = std::move(request)]() -> std::optional<std::string> {
                if (work->wait_for(0ms) != std::future_status::ready)
                    return {};
                return request;
            };
        },
        options,
        progress);
    std::jthread worker([&] {
        static_cast<void>(server.run());
    });

    struct Stop
    {
        ~Stop()
        {
            service::request_stop();
            service::wake_io_owner();
        }
    } stop;

    ipc::Reactor reactor;
    ipc::RpcClient client(reactor, transport.endpoint, 1, PayloadBudget{128 * 1024 * 1024});
    constexpr int rounds = 40;
    for (int round = 0; round < rounds; ++round) {
        auto reply = client.request(std::to_string(round), 5s);
        // The owner only waits on its reactor; nothing pumps the client by itself.
        while (reply.wait_for(0ms) != std::future_status::ready)
            reactor.wait(1s);
        ASSERT_EQ(*reply.get(), std::to_string(round));
    }
}

TEST(Reactor, AWakeUpEndsTheNextWaitOrTheOneInProgress)
{
    ipc::Reactor reactor;
    reactor.wake();
    reactor.wait(std::nullopt);
    std::atomic<bool> woken = false;
    std::jthread other([&] {
        std::this_thread::sleep_for(20ms);
        woken = true;
        reactor.wake();
    });
    // Without a limit only the wake-up can end this.
    while (!woken)
        reactor.wait(std::nullopt);
}

TEST(RpcClient, PendingReplyDoesNotBlockControlAndTimeoutNeverResends)
{
    service::reset_stop_request();
    service::Transport transport;
    transport.endpoint = "/tmp/ast-client-" + unique_process_id() + ".sock";
    unsigned commands = 0;
    Progress progress;
    service::RpcHost server(
        transport,
        [&](const auto&, std::string request) -> service::RpcHost::Reply {
            if (request == "slow") {
                ++commands;
                return [] {
                    return std::optional<std::string>{};
                };
            }
            return [count = commands] {
                return std::optional<std::string>(std::to_string(count));
            };
        },
        {},
        progress);
    std::jthread worker([&] {
        static_cast<void>(server.run());
    });

    struct Stop
    {
        ~Stop()
        {
            service::request_stop();
        }
    } stop;

    ipc::RpcClient client(transport.endpoint, 2, PayloadBudget{128 * 1024 * 1024});
    const auto wait = [&](auto& future) {
        const auto until = std::chrono::steady_clock::now() + 2s;
        while (future.wait_for(0ms) != std::future_status::ready
            && std::chrono::steady_clock::now() < until) {
            client.poll();
            std::this_thread::sleep_for(1ms);
        }
        ASSERT_EQ(future.wait_for(0ms), std::future_status::ready);
    };
    auto slow = client.request("slow", 5s, std::chrono::steady_clock::now() + 300ms);
    auto control = client.request("read", 1s);
    EXPECT_THROW(client.request("over-capacity", 1s), Error);
    wait(control);
    // Read until the server has accepted the one slow command; connection arrival
    // order is not used as an ordering guarantee between separate requests.
    while (*control.get() == "0") {
        control = client.request("read", 1s);
        wait(control);
    }
    EXPECT_EQ(slow.wait_for(0ms), std::future_status::timeout);
    wait(slow);
    EXPECT_THROW(static_cast<void>(slow.get()), Error);
    control = client.request("read", 1s);
    wait(control);
    EXPECT_EQ(*control.get(), "1");
    auto expired = client.request("slow", 5s, std::chrono::steady_clock::now() - 1ms);
    EXPECT_THROW(static_cast<void>(expired.get()), Error);
    control = client.request("read", 1s);
    wait(control);
    EXPECT_EQ(*control.get(), "1");
    std::future<Payload> cancelled;
    {
        ipc::RpcClient retiring(transport.endpoint, 1, PayloadBudget{128 * 1024 * 1024});
        cancelled = retiring.request("read", 1s);
    }
    EXPECT_THROW(static_cast<void>(cancelled.get()), Error);
}

TEST(RpcClient, MaximumReplyCompletesWithinTheServiceSendDeadline)
{
    service::reset_stop_request();
    service::Transport transport;
    transport.endpoint = "/tmp/ast-large-reply-" + unique_process_id() + ".sock";
    Progress progress;
    service::RpcHost::Options options;
    options.send = 3s; // Task service's actual reply budget.
    service::RpcHost server(
        transport,
        [](const auto&, std::string) -> service::RpcHost::Reply {
            return [] {
                return std::optional<std::string>(std::string(ipc::Channel::max_frame, 'x'));
            };
        },
        options,
        progress);
    std::jthread worker([&] {
        static_cast<void>(server.run());
    });

    struct Stop
    {
        ~Stop()
        {
            service::request_stop();
        }
    } stop;

    ipc::RpcClient client(transport.endpoint, 1, PayloadBudget{128 * 1024 * 1024});
    auto reply = client.request("maximum", 5s);
    const auto started = std::chrono::steady_clock::now();
    while (reply.wait_for(0ms) != std::future_status::ready)
        client.poll(10ms); // The worker's I/O and supervision cadence.
    RecordProperty(
        "transfer_ms",
        std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::steady_clock::now() - started)
            .count());
    const auto payload = reply.get();
    EXPECT_EQ(payload->size(), ipc::Channel::max_frame);
    EXPECT_EQ(payload->find_first_not_of('x'), std::string::npos);
}

TEST(RpcClient, StreamingFramesYieldToControlsAndReleaseTheirCapacityOnFailure)
{
    service::reset_stop_request();
    service::Transport transport;
    transport.endpoint = "/tmp/ast-watch-" + unique_process_id() + ".sock";
    Progress progress;
    service::RpcHost server(
        transport,
        [](const auto&, std::string request) -> service::RpcHost::Reply {
            if (request == "watch")
                return [sequence = 0]() mutable -> std::optional<service::RpcHost::Message> {
                    return service::RpcHost::Message(std::to_string(++sequence), true);
                };
            return [request] {
                return std::optional<std::string>(request);
            };
        },
        {},
        progress);
    std::jthread worker([&] {
        static_cast<void>(server.run());
    });

    struct Stop
    {
        ~Stop()
        {
            service::request_stop();
        }
    } stop;

    ipc::RpcClient client(transport.endpoint, 2, PayloadBudget{128 * 1024 * 1024});
    unsigned frames = 0;
    auto watching = client.watch("watch", 1s, [&](Payload value) {
        EXPECT_EQ(*value, std::to_string(++frames));
    });
    auto control = client.request("control", 1s);
    const auto deadline = std::chrono::steady_clock::now() + 2s;
    while ((frames < 5 || control.wait_for(0ms) != std::future_status::ready)
        && std::chrono::steady_clock::now() < deadline) {
        const auto before = frames;
        client.poll();
        EXPECT_LE(frames - before, 1U);
        std::this_thread::sleep_for(1ms);
    }
    ASSERT_GE(frames, 5U);
    ASSERT_EQ(control.wait_for(0ms), std::future_status::ready);
    EXPECT_EQ(*control.get(), "control");
    client.cancel();
    EXPECT_THROW(watching.get(), Error);
    auto invalid = client.watch("watch", 1s, [](Payload) {
        throw std::invalid_argument("fixture rejects the stream frame");
    });
    const auto until = std::chrono::steady_clock::now() + 2s;
    while (invalid.wait_for(0ms) != std::future_status::ready
        && std::chrono::steady_clock::now() < until) {
        client.poll();
        std::this_thread::sleep_for(1ms);
    }
    ASSERT_EQ(invalid.wait_for(0ms), std::future_status::ready);
    EXPECT_THROW(invalid.get(), std::invalid_argument);

    // Reactor-driven watch preserves the first frame across poll() and keeps reading on wait().
    ipc::Reactor reactor;
    ipc::RpcClient watched(reactor, transport.endpoint, 1, PayloadBudget{128 * 1024 * 1024});
    std::vector<std::string> received;
    std::optional<Payload> slot;
    auto stream = watched.watch("watch", 1s, [&](Payload value) {
        slot = std::move(value);
    });
    while (received.size() < 4 && stream.wait_for(0ms) != std::future_status::ready) {
        watched.poll();
        if (slot) {
            received.push_back(**slot);
            slot.reset();
            continue;
        }
        reactor.wait(std::nullopt);
    }
    watched.cancel();
    EXPECT_THROW(stream.get(), Error);
    ASSERT_EQ(received.size(), 4U);
    EXPECT_EQ(received[0], "1");
    EXPECT_EQ(received[1], "2");
    EXPECT_EQ(received[2], "3");
    EXPECT_EQ(received[3], "4");
}

TEST(RpcClient, SharedPayloadAllowanceFollowsRepliesBeyondConnectionsAndTheirReaders)
{
    service::reset_stop_request();
    service::Transport transport;
    transport.endpoint = "/tmp/ast-payload-" + unique_process_id() + ".sock";
    Progress progress;
    service::RpcHost server(
        transport,
        [](const auto&, std::string) -> service::RpcHost::Reply {
            return [] {
                return std::optional<std::string>(std::string(48, 'x'));
            };
        },
        {},
        progress);
    std::jthread worker([&] {
        static_cast<void>(server.run());
    });

    struct Stop
    {
        ~Stop()
        {
            service::request_stop();
        }
    } stop;

    const auto read = [](ipc::RpcClient& client) {
        auto pending = client.request("read", 1s);
        const auto deadline = std::chrono::steady_clock::now() + 2s;
        while (pending.wait_for(0ms) != std::future_status::ready) {
            if (std::chrono::steady_clock::now() >= deadline)
                throw std::runtime_error("fixture RPC did not complete");
            client.poll();
            std::this_thread::sleep_for(1ms);
        }
        return pending.get();
    };
    PayloadBudget shared(64);
    Payload held;
    {
        ipc::RpcClient first(transport.endpoint, 1, shared, 64);
        held = read(first);
    }
    ASSERT_EQ(*held, std::string(48, 'x'));
    ipc::RpcClient second(transport.endpoint, 1, shared, 64);
    EXPECT_THROW(second.request(std::string(17, 'q'), 1s), Error);
    try {
        (void)read(second);
        FAIL() << "connection completion released bytes still owned by a reader";
    } catch (const Error& error) {
        EXPECT_EQ(error.code(), ErrorCode::resource_exhausted);
        EXPECT_STREQ(
            error.what(),
            "RPC response payload capacity reached; command outcome may be unknown");
    }
    // A separate control allowance remains usable while the data reader is full.
    ipc::RpcClient control(transport.endpoint, 1, PayloadBudget{64}, 64);
    EXPECT_EQ(*read(control), *held);
    std::jthread consumer([held = std::move(held)]() mutable {
        held.reset();
    });
    consumer.join();
    EXPECT_EQ(*read(second), std::string(48, 'x'));
}

namespace {

// An echo host on a free loopback port, plain or with the given TLS identity.
struct TcpEcho
{
    explicit TcpEcho(ipc::TlsIdentity tls = {})
    {
        service::reset_stop_request();
        asio::io_context io;
        asio::ip::tcp::acceptor reserve(io, {asio::ip::make_address("127.0.0.1"), 0});
        transport.bind = "127.0.0.1";
        transport.port = reserve.local_endpoint().port();
        transport.tls = std::move(tls);
        reserve.close();
        server = std::make_unique<service::RpcHost>(
            transport,
            [this](const auto& peer, std::string request) -> service::RpcHost::Reply {
                EXPECT_EQ(peer.address, "127.0.0.1");
                EXPECT_EQ(
                    peer.fingerprint,
                    transport.tls.empty() ? std::string{} : transport.tls.peers.front());
                ++requests;
                return [request = std::move(request)] {
                    return std::optional<std::string>(request);
                };
            },
            service::RpcHost::Options{},
            progress);
        worker = std::jthread([this] {
            static_cast<void>(server->run());
        });
    }

    ~TcpEcho()
    {
        service::request_stop();
    }

    service::Transport transport;
    Progress progress;
    std::atomic<int> requests{0};
    std::unique_ptr<service::RpcHost> server;
    std::jthread worker;
};

std::future<Payload> ask(ipc::RpcClient& client, std::string request)
{
    auto response = client.request(std::move(request), 1s);
    const auto deadline = std::chrono::steady_clock::now() + 6s;
    while (response.wait_for(0ms) != std::future_status::ready
        && std::chrono::steady_clock::now() < deadline) {
        client.poll();
        std::this_thread::sleep_for(1ms);
    }
    return response;
}

} // namespace

TEST(RpcClient, PlainTcpNeedsTheConnectionMagic)
{
    TcpEcho echo;
    ipc::RpcClient
        client("127.0.0.1", echo.transport.port, {}, 1, PayloadBudget{128 * 1024 * 1024});
    auto response = ask(client, "plain");
    ASSERT_EQ(response.wait_for(0ms), std::future_status::ready);
    EXPECT_EQ(*response.get(), "plain");
    // A connection that starts with anything else is closed before any request.
    asio::io_context io;
    asio::ip::tcp::socket stranger(io);
    stranger.connect({asio::ip::make_address("127.0.0.1"), echo.transport.port});
    const std::string frame("HTTP\0\0\0\x05hello", 13);
    asio::write(stranger, asio::buffer(frame));
    char byte;
    asio::error_code closed;
    asio::read(stranger, asio::buffer(&byte, 1), closed);
    EXPECT_TRUE(closed);
    EXPECT_EQ(echo.requests.load(), 1);
}

TEST(RpcClient, TlsAcceptsOnlyThePinnedPeers)
{
    const auto root =
        std::filesystem::temp_directory_path() / ("ast-client-tls-" + unique_process_id());
    std::filesystem::create_directory(root);

    struct Remove
    {
        ~Remove()
        {
            std::filesystem::remove_all(root);
        }

        std::filesystem::path root;
    } remove{root};

    std::map<std::string, std::string> fingerprints;
    for (const auto* name : {"server", "client", "stranger"})
        fingerprints[name] = ipc::create_identity(
            root / (std::string(name) + ".crt"),
            root / (std::string(name) + ".key"),
            name);
    EXPECT_EQ(ipc::certificate_fingerprint((root / "client.crt").string()), fingerprints["client"]);
    const auto identity = [&](std::string name, std::string peer) {
        return ipc::TlsIdentity{
            (root / (name + ".crt")).string(),
            (root / (name + ".key")).string(),
            {fingerprints[peer]}
        };
    };
    // Who connects, and whom that client expects to reach.
    for (const auto& [client_name, expected_server, succeeds] :
        {std::tuple{"client", "server", true},
            {"stranger", "server", false},
            {"client", "stranger", false}}) {
        TcpEcho echo(identity("server", "client"));
        ipc::RpcClient client(
            "127.0.0.1",
            echo.transport.port,
            identity(client_name, expected_server),
            1,
            PayloadBudget{128 * 1024 * 1024});
        auto response = ask(client, "authenticated");
        ASSERT_EQ(response.wait_for(0ms), std::future_status::ready);
        if (succeeds)
            EXPECT_EQ(*response.get(), "authenticated");
        else
            EXPECT_THROW(static_cast<void>(response.get()), Error);
    }
    // A plain client cannot reach a TLS host.
    TcpEcho echo(identity("server", "client"));
    ipc::RpcClient plain("127.0.0.1", echo.transport.port, {}, 1, PayloadBudget{128 * 1024 * 1024});
    auto response = ask(plain, "plain");
    ASSERT_EQ(response.wait_for(0ms), std::future_status::ready);
    EXPECT_THROW(static_cast<void>(response.get()), Error);
    EXPECT_EQ(echo.requests.load(), 0);
}

TEST(RpcClient, KeepAliveTlsReusesConnectionAndRecoversAfterIdleClose)
{
    const auto root =
        std::filesystem::temp_directory_path() / ("ast-client-keepalive-" + unique_process_id());
    std::filesystem::create_directory(root);

    struct Remove
    {
        ~Remove()
        {
            std::filesystem::remove_all(root);
        }

        std::filesystem::path root;
    } remove{root};

    std::map<std::string, std::string> fingerprints;
    for (const auto* name : {"server", "client"})
        fingerprints[name] = ipc::create_identity(
            root / (std::string(name) + ".crt"),
            root / (std::string(name) + ".key"),
            name);
    const auto identity = [&](std::string name, std::string peer) {
        return ipc::TlsIdentity{
            (root / (name + ".crt")).string(),
            (root / (name + ".key")).string(),
            {fingerprints[peer]}
        };
    };

    const auto run_query = [](ipc::RpcClient& client, std::string request, bool reuse) {
        auto response = client.request(
            std::move(request),
            500ms,
            std::chrono::steady_clock::time_point::max(),
            5s,
            reuse);
        const auto deadline = std::chrono::steady_clock::now() + 6s;
        while (response.wait_for(0ms) != std::future_status::ready
            && std::chrono::steady_clock::now() < deadline) {
            client.poll();
            std::this_thread::sleep_for(1ms);
        }
        return response;
    };

    // With connections = 1 and a long idle receive timeout, subsequent requests
    // can only succeed promptly if they reuse the single open TLS connection.
    {
        service::reset_stop_request();
        asio::io_context io;
        asio::ip::tcp::acceptor reserve(io, {asio::ip::make_address("127.0.0.1"), 0});
        service::Transport transport;
        transport.bind = "127.0.0.1";
        transport.port = reserve.local_endpoint().port();
        transport.tls = identity("server", "client");
        reserve.close();
        service::RpcHost::Options options;
        options.connections = 1;
        options.receive = 5s;
        Progress progress;
        service::RpcHost server(
            transport,
            [](const auto&, std::string request) -> service::RpcHost::Reply {
                return [request = std::move(request)] {
                    return std::optional<std::string>(request);
                };
            },
            std::move(options),
            progress);
        std::jthread worker([&] {
            static_cast<void>(server.run());
        });

        struct Stop
        {
            ~Stop()
            {
                service::request_stop();
            }
        } stop;

        ipc::RpcClient client(
            "127.0.0.1",
            transport.port,
            identity("client", "server"),
            2,
            PayloadBudget{128 * 1024 * 1024});
        for (const auto* message : {"first", "second", "third"}) {
            auto response = run_query(client, message, true);
            ASSERT_EQ(response.wait_for(0ms), std::future_status::ready);
            EXPECT_EQ(*response.get(), message);
        }
    }

    // After the server closes an idle pooled TLS socket, one reconnect recovers a keep-alive query.
    {
        service::reset_stop_request();
        asio::io_context io;
        asio::ip::tcp::acceptor reserve(io, {asio::ip::make_address("127.0.0.1"), 0});
        service::Transport transport;
        transport.bind = "127.0.0.1";
        transport.port = reserve.local_endpoint().port();
        transport.tls = identity("server", "client");
        reserve.close();
        service::RpcHost::Options options;
        options.receive = 80ms;
        Progress progress;
        service::RpcHost server(
            transport,
            [](const auto&, std::string request) -> service::RpcHost::Reply {
                return [request = std::move(request)] {
                    return std::optional<std::string>(request);
                };
            },
            std::move(options),
            progress);
        std::jthread worker([&] {
            static_cast<void>(server.run());
        });

        struct Stop
        {
            ~Stop()
            {
                service::request_stop();
            }
        } stop;

        ipc::RpcClient client(
            "127.0.0.1",
            transport.port,
            identity("client", "server"),
            2,
            PayloadBudget{128 * 1024 * 1024});
        auto first = run_query(client, "before-idle", true);
        ASSERT_EQ(first.wait_for(0ms), std::future_status::ready);
        EXPECT_EQ(*first.get(), "before-idle");
        std::this_thread::sleep_for(180ms);
        auto second = run_query(client, "after-idle-close", true);
        ASSERT_EQ(second.wait_for(0ms), std::future_status::ready);
        EXPECT_EQ(*second.get(), "after-idle-close");
    }
}

TEST(RpcClient, DistinguishesConnectionTlsStreamAndCommandFailures)
{
    const auto expect_error = [](auto&& future, auto& client, std::string_view expected) {
        const auto deadline = std::chrono::steady_clock::now() + 6s;
        while (future.wait_for(0ms) != std::future_status::ready
            && std::chrono::steady_clock::now() < deadline) {
            client.poll();
            std::this_thread::sleep_for(1ms);
        }
        ASSERT_EQ(future.wait_for(0ms), std::future_status::ready);
        try {
            static_cast<void>(future.get());
            FAIL() << "expected RPC error: " << expected;
        } catch (const Error& error) {
            EXPECT_EQ(error.code(), ErrorCode::unavailable);
            EXPECT_EQ(std::string_view(error.what()), expected);
        }
    };

    // Unbound port reports connection refused without implying an uncertain command outcome.
    {
        asio::io_context io;
        asio::ip::tcp::acceptor reserve(io, {asio::ip::make_address("127.0.0.1"), 0});
        const auto closed_port = reserve.local_endpoint().port();
        reserve.close();
        ipc::RpcClient client("127.0.0.1", closed_port, {}, 1, PayloadBudget{128 * 1024 * 1024});
        auto pending = client.request("ping", 500ms);
        expect_error(pending, client, "RPC connection refused");
    }

    // TLS fingerprint mismatch vs server rejection of client certificate are distinguished.
    {
        const auto root =
            std::filesystem::temp_directory_path() / ("ast-client-err-" + unique_process_id());
        std::filesystem::create_directory(root);

        struct Remove
        {
            ~Remove()
            {
                std::filesystem::remove_all(root);
            }

            std::filesystem::path root;
        } remove{root};

        std::map<std::string, std::string> fingerprints;
        for (const auto* name : {"server", "client", "other"})
            fingerprints[name] = ipc::create_identity(
                root / (std::string(name) + ".crt"),
                root / (std::string(name) + ".key"),
                name);
        const auto identity = [&](std::string name, std::string peer) {
            return ipc::TlsIdentity{
                (root / (name + ".crt")).string(),
                (root / (name + ".key")).string(),
                {fingerprints[peer]}
            };
        };

        TcpEcho echo(identity("server", "client"));
        {
            ipc::RpcClient wrong_server(
                "127.0.0.1",
                echo.transport.port,
                identity("client", "other"),
                1,
                PayloadBudget{128 * 1024 * 1024});
            auto pending = wrong_server.request("ping", 1s);
            expect_error(pending, wrong_server, "RPC server certificate fingerprint mismatch");
        }
        {
            ipc::RpcClient unregistered(
                "127.0.0.1",
                echo.transport.port,
                identity("other", "server"),
                1,
                PayloadBudget{128 * 1024 * 1024});
            auto pending = unregistered.request("ping", 1s);
            expect_error(pending, unregistered, "RPC client certificate rejected by server");
        }
        // A silent TCP peer during TLS handshake still respects a shorter caller deadline.
        {
            asio::io_context silent_io;
            asio::ip::tcp::acceptor acceptor(silent_io, {asio::ip::make_address("127.0.0.1"), 0});
            const auto silent_port = acceptor.local_endpoint().port();
            asio::ip::tcp::socket accepted(silent_io);
            acceptor.async_accept(accepted, [](asio::error_code) {});
            std::jthread accept_thread([&](std::stop_token token) {
                std::stop_callback stop_io(token, [&] {
                    silent_io.stop();
                });
                silent_io.run();
            });
            ipc::RpcClient silent_client(
                "127.0.0.1",
                silent_port,
                identity("client", "server"),
                1,
                PayloadBudget{128 * 1024 * 1024});
            auto pending =
                silent_client.request("ping", 1s, std::chrono::steady_clock::now() + 80ms);
            expect_error(pending, silent_client, "RPC TLS handshake timed out");
        }
    }

    // Silent server distinguishes stream frame timeout, read-only timeout and mutating timeout.
    {
        service::reset_stop_request();
        service::Transport transport;
        transport.endpoint = "/tmp/ast-timeout-" + unique_process_id() + ".sock";
        Progress progress;
        service::RpcHost server(
            transport,
            [](const auto&, std::string) -> service::RpcHost::Reply {
                return []() -> std::optional<service::RpcHost::Message> {
                    return std::nullopt;
                };
            },
            {},
            progress);
        std::jthread worker([&] {
            static_cast<void>(server.run());
        });

        struct Stop
        {
            ~Stop()
            {
                service::request_stop();
            }
        } stop;

        ipc::RpcClient client(transport.endpoint, 4, PayloadBudget{128 * 1024 * 1024});
        auto stream = client.watch("stream", 60ms, [](Payload) {});
        expect_error(stream, client, "RPC stream timed out waiting for next frame");

        auto read =
            client.request("read", 60ms, std::chrono::steady_clock::time_point::max(), 5s, true);
        expect_error(read, client, "RPC read timed out");

        auto command = client.request("order", 60ms);
        expect_error(command, client, "RPC request timed out; command outcome may be unknown");
    }
}

TEST(Fingerprint, AcceptsTheCommonSpellings)
{
    const std::string hex(64, 'a');
    std::string colons;
    for (int i = 0; i < 32; ++i)
        colons += (i ? ":" : "") + std::string("AA");
    EXPECT_EQ(ipc::normalize_fingerprint(colons), hex);
    EXPECT_EQ(ipc::normalize_fingerprint(hex), hex);
    EXPECT_THROW(ipc::normalize_fingerprint("abc"), std::invalid_argument);
    EXPECT_THROW(ipc::normalize_fingerprint(std::string(64, 'g')), std::invalid_argument);
}
