#include <asterion/system/rpc_host.hpp>
#include <asterion/system/durable_file.hpp>
#include "../apps/clients/terminal/native/application_impl.hpp"
#include "support/timing.hpp"
#include "support/warehouse_host.hpp"
#include "support/market_host.hpp"
#include <fstream>
#include <asterion/system/environment.hpp>
#include <asterion/protocol/trading.hpp>
#include "terminal/blocking_service.hpp"
#include <asterion/system/process/artifact.hpp>
#include <future>
#include <asio.hpp>
#include <latch>
#include <gtest/gtest.h>
#include <asterion/version.hpp>
#include <regex>
#include <spdlog/spdlog.h>
#include <spdlog/sinks/base_sink.h>
using namespace asterion;
using namespace std::chrono_literals;

namespace {

// Application now locks the installed node directory before starting clients.
// These IPC doubles own a disposable installation root, never the user's node.
class IsolatedTerminalEnvironment final : public testing::Environment
{
    void SetUp() override
    {
        std::filesystem::create_directory(root_);
        ASSERT_EQ(::setenv("ASTERION_ROOT", root_.c_str(), 1), 0);
    }

    void TearDown() override
    {
        if (previous_)
            ::setenv("ASTERION_ROOT", previous_->c_str(), 1);
        else
            ::unsetenv("ASTERION_ROOT");
        std::error_code ignored;
        std::filesystem::remove_all(root_, ignored);
    }

    std::filesystem::path root_ =
        std::filesystem::temp_directory_path() / ("ast-terminal-query-" + unique_process_id());
    std::optional<std::string> previous_ = environment_variable("ASTERION_ROOT");
};

[[maybe_unused]] const auto isolated_terminal_environment =
    testing::AddGlobalTestEnvironment(new IsolatedTerminalEnvironment);

} // namespace

namespace asterion::terminal {

// Install a real IPC client without provisioning an Agent or touching user state.
struct ApplicationTestAccess
{
    static void snapshot_budget(Application& app, std::size_t bytes)
    {
        app.impl_->service_io
            .submit<void>([&](std::stop_token) -> PolledTask<void> {
                app.impl_->snapshot_payloads = PayloadBudget{bytes};
                co_return;
            })
            .get();
    }

    static std::function<Json()> capture(Application& app)
    {
        return app.impl_->service_io
            .submit<std::function<Json()>>(
                [&](std::stop_token) -> PolledTask<std::function<Json()>> {
                    auto snapshot = app.impl_->capture();
                    co_return [snapshot = std::move(snapshot)] {
                        return snapshot.render();
                    };
                })
            .get();
    }

    static std::future<Json> submit(Application& app, Json command)
    {
        return app.impl_->service_io.submit<Json>(
            [&app, command = std::move(command)](std::stop_token) -> PolledTask<Json> {
                auto response = co_await app.impl_->dispatch(command);
                co_return co_await app.impl_->service_io.read<Json>(
                    [&] {
                        return std::move(response).render();
                    },
                    ServiceIo::ReadLane::response);
            },
            ServiceIo::Lane::application);
    }

    static std::future<void> slow_settings(
        Application& app,
        std::promise<void>& entered,
        const std::shared_future<void>& released)
    {
        return app.impl_->service_io.submit<void>([&](std::stop_token) -> PolledTask<void> {
            co_await app.impl_->settings<void>([&] {
                entered.set_value();
                released.wait();
            });
        });
    }

    static std::future<void> slow_read(
        Application& app,
        std::latch& entered,
        const std::shared_future<void>& released,
        ServiceIo::ReadLane lane = ServiceIo::ReadLane::data)
    {
        return app.impl_->service_io.submit<void>([&, lane](std::stop_token) -> PolledTask<void> {
            co_await app.impl_->service_io.read<void>(
                [&] {
                    entered.count_down();
                    released.wait();
                },
                lane);
        });
    }

    // Changes what the core publishes, as an owner operation does.
    static void advance_publication(Application& app)
    {
        app.impl_->service_io
            .submit<void>([&](std::stop_token) -> PolledTask<void> {
                ++app.impl_->succeeded;
                ++app.impl_->refresh_failures;
                app.impl_->publish();
                co_return;
            })
            .get();
    }

    static void count_success(Application& app)
    {
        app.impl_->service_io
            .submit<void>([&](std::stop_token) -> PolledTask<void> {
                ++app.impl_->succeeded;
                app.impl_->publish();
                co_return;
            })
            .get();
    }
};

} // namespace asterion::terminal

namespace {

Json request(const std::string& method, Json params = Json::object())
{
    return {{"version", 1}, {"method", method}, {"params", std::move(params)}};
}

} // namespace

namespace {} // namespace

TEST(TerminalCommands, TracesContainOnlyMetadata)
{
    terminal::Application app;
    // The Terminal's log, written to a file of its own here.
    const auto installation =
        std::filesystem::temp_directory_path() / ("ast-terminal-log-" + unique_process_id());
    std::filesystem::create_directories(installation / "config");
    std::ofstream(installation / "config" / "logging.json")
        << R"({"console":{"enabled":false,"level":"info"},)" R"("file":{"enabled":true,"level":"info","pattern":"%v","path":"../logs/commands.log","retention_days":1}})";
    log::init(installation, "terminal");
    const std::string outer = "fixture.outer";
    TraceScope trace(outer);
    EXPECT_TRUE(app.dispatch(request("market.endpoint.clear")).at("market_endpoint").is_null());
    EXPECT_THROW(app.dispatch(request("missing", {{"password", "fixture-secret"}})), Error);
    EXPECT_THROW(
        app.dispatch(request("market.endpoint.clear", {{"token", "fixture-secret"}})),
        std::invalid_argument);
    EXPECT_EQ(current_trace_id(), outer);
    std::vector<std::string> lines;
    for (const auto& entry : std::filesystem::directory_iterator(installation / "logs")) {
        std::ifstream input(entry.path());
        for (std::string line; std::getline(input, line);)
            lines.push_back(line);
    }
    ASSERT_EQ(lines.size(), 3U);
    std::set<std::string> ids;
    const std::regex shape(
        R"((\S+) (completed:|failed: code=([a-z_]+)) trace_id=(\S+) duration_ns=\d+)");
    for (const auto& line : lines) {
        std::smatch match;
        ASSERT_TRUE(std::regex_match(line, match, shape)) << line;
        EXPECT_NE(match[4].str(), outer);
        EXPECT_NO_THROW(validate_id(match[4].str()));
        EXPECT_TRUE(ids.insert(match[4].str()).second);
        EXPECT_EQ(line.find("fixture-secret"), std::string::npos);
    }
    EXPECT_NE(lines[0].find(" completed: "), std::string::npos);
    EXPECT_TRUE(lines[1].starts_with("terminal.unknown failed: code=invalid_request ")) << lines[1];
    EXPECT_TRUE(lines[2].starts_with("market.endpoint.clear failed: code=invalid_request "))
        << lines[2];
    EXPECT_TRUE(app.dispatch(request("market.endpoint.clear")).at("market_endpoint").is_null());
    const auto diagnostics = app.dispatch(request("runtime.snapshot")).at("diagnostics");
    EXPECT_EQ(diagnostics.at("version"), build::version);
    EXPECT_EQ(diagnostics.at("commit"), build::commit);
    EXPECT_EQ(diagnostics.at("succeeded"), 2);
    EXPECT_EQ(diagnostics.at("failed"), 2);
    EXPECT_EQ(current_trace_id(), outer);
    std::filesystem::remove_all(installation);
}

namespace {

// A real account IPC channel with an explicitly held mutation. No Agent or
// broker state is touched: this exercises Terminal concurrency at its boundary.
struct LiveService
{
    explicit LiveService(bool block)
        : released(!block)
    {
        service::reset_stop_request();
        std::filesystem::create_directory(root);
        ipc::create_identity(root / "server.crt", root / "server.key", "test server");
        ipc::create_identity(root / "client.crt", root / "client.key", "test client");
        asio::io_context io;
        asio::ip::tcp::acceptor reserve(io, {asio::ip::make_address("127.0.0.1"), 0});
        const auto port = reserve.local_endpoint().port();
        reserve.close();
        target = {
            "127.0.0.1",
            "live-fixture",
            port,
            {(root / "client.crt").string(),
                (root / "client.key").string(),
                {ipc::certificate_fingerprint(root / "server.crt")}}
        };
        host = std::make_unique<service::RpcHost>(
            service::Transport{
                {},
                "127.0.0.1",
                port,
                {(root / "server.crt").string(),
                    (root / "server.key").string(),
                    {ipc::certificate_fingerprint(root / "client.crt")}}
            },
            [this](const service::RpcHost::Peer&, std::string frame) -> service::RpcHost::Reply {
                auto work = std::make_shared<std::future<std::string>>(
                    std::async(std::launch::async, [this, frame = std::move(frame)] {
                        ::trading::Request message;
                        if (!message.ParseFromString(frame))
                            throw std::runtime_error("invalid fixture request");
                        ::trading::Response response;
                        response.set_id(message.id());
                        if (message.has_get_health()) {
                            auto* health = response.mutable_get_health();
                            health->set_account_open(true);
                            health->mutable_io()->set_observed(true);
                            health->mutable_state()->set_observed(true);
                            health->mutable_persistence()->set_observed(true);
                            health->set_ready(true);
                        } else if (message.has_get_emergency() || message.has_emergency_control()) {
                            std::lock_guard lock(mutex);
                            if (message.has_emergency_control()) {
                                const auto& ctl = message.emergency_control();
                                if (ctl.has_revoke())
                                    emergency_authorized = false;
                                else if (ctl.has_stop_strategy()
                                    && ctl.stop_strategy().instance_id() == emergency_strategy)
                                    emergency_strategy.clear();
                                else if (ctl.has_cancel_order())
                                    std::erase(emergency_orders, ctl.cancel_order().order_id());
                            }
                            auto* state = message.has_get_emergency()
                                ? response.mutable_get_emergency()
                                : response.mutable_emergency_control();
                            state->set_protocol(build::emergency_protocol);
                            state->set_account_id("fixture-record");
                            state->set_policy_revision("fixture-policy");
                            state->set_account_open(true);
                            state->set_broker_ready(true);
                            state->set_authorized(emergency_authorized);
                            state->set_active_strategy_id(emergency_strategy);
                            for (const auto& oid : emergency_orders) {
                                auto* item = state->add_working_orders();
                                item->set_id(oid);
                                item->set_exchange("SHFE");
                                item->set_symbol("rb2610");
                                item->set_side("buy");
                                item->set_offset("open");
                                item->set_lots("2");
                                item->set_price("3500");
                            }
                        } else {
                            {
                                std::unique_lock lock(mutex);
                                // Reads are answered at once; anything else may be held.
                                if (!message.has_get_account()) {
                                    entered = true;
                                    condition.notify_all();
                                    if (!condition.wait_for(lock, 10s, [&] {
                                            return released;
                                        }))
                                        throw std::runtime_error(
                                            "fixture mutation was not released");
                                }
                            }
                            const Json identity{
                                {"account_id", "fixture-record"},
                                {"environment", "simulation"},
                                {"broker",
                                    {{"front", "tcp://127.0.0.1:1"},
                                        {"broker_id", "9999"},
                                        {"user_id", "000001"},
                                        {"app_id", "test"}}}
                            };
                            auto account = protocol::encode_account(identity);
                            auto* session = account.mutable_session();
                            *session->mutable_policy() = protocol::encode_policy(
                                {{"risk",
                                     {{"max_order_quantity", "5"},
                                         {"max_gross_quantity", "10"},
                                         {"max_contract_quantity", "10"},
                                         {"max_working_orders", std::uint64_t{3}}}},
                                    {"max_price_deviation", "0.02"},
                                    {"contracts",
                                        Json::array(
                                            {{{"venue", "SHFE"},
                                                {"symbol", "rb2610"},
                                                {"currency", "CNY"},
                                                {"price_increment", "1"},
                                                {"multiplier", "10"},
                                                {"quantity_increment", "1"},
                                                {"product", "rb"},
                                                {"delivery_month", "2026-10"}}})}});
                            session->set_policy_revision("fixture-policy");
                            session->set_broker_state(::trading::BROKER_STATE_READY);
                            session->set_trading_day("2026-10-09");
                            response.GetReflection()
                                ->MutableMessage(
                                    &response,
                                    response.GetDescriptor()->FindFieldByNumber(
                                        message.call_case()))
                                ->CopyFrom(account);
                        }
                        return response.SerializeAsString();
                    }));
                return [work]() -> std::optional<service::RpcHost::Message> {
                    if (work->wait_for(0ms) != std::future_status::ready)
                        return std::nullopt;
                    return work->get();
                };
            },
            service::RpcHost::Options{},
            progress);
        running = std::async(std::launch::async, [&] {
            return host->run();
        });
    }

    terminal::TradingEndpoint address() const
    {
        return target;
    }

    bool wait()
    {
        std::unique_lock lock(mutex);
        return condition.wait_for(lock, testing_support::bound(5s), [&] {
            return entered;
        });
    }

    void release()
    {
        std::lock_guard lock(mutex);
        released = true;
        condition.notify_all();
    }

    ~LiveService()
    {
        release();
        service::request_stop();
        if (running.valid())
            running.wait();
        host.reset();
        std::error_code ignored;
        std::filesystem::remove_all(root, ignored);
        service::reset_stop_request();
    }

    std::filesystem::path root =
        std::filesystem::path("/tmp") / ("ast-live-" + unique_process_id().substr(0, 12));
    std::string endpoint = (root / "service").string();
    std::mutex mutex;
    std::condition_variable condition;
    bool entered = false, released;
    std::unique_ptr<service::RpcHost> host;
    Progress progress;
    terminal::TradingEndpoint target;
    std::future<bool> running;
    bool emergency_authorized = true;
    std::string emergency_strategy = "inst-1";
    std::vector<std::string> emergency_orders{"ord-1"};
};

} // namespace

TEST(TerminalApplication, DelayedSnapshotKeepsItsRevisionWithoutReplacingANewerPublication)
{
    terminal::Application app;
    app.dispatch(request("runtime.snapshot"));
    std::future<void> old;
    Payload encoded;
    std::exception_ptr failure;
    {
        std::latch entered(1);
        std::promise<void> release;
        auto released = release.get_future().share();
        std::future<void> pending;

        struct Release
        {
            ~Release()
            {
                signal.set_value();
                if (pending.valid())
                    pending.wait();
                if (old.valid())
                    old.wait();
            }

            std::promise<void>& signal;
            std::future<void>& pending;
            std::future<void>& old;
        } guard{release, pending, old};

        pending = terminal::ApplicationTestAccess::slow_read(
            app,
            entered,
            released,
            terminal::ServiceIo::ReadLane::response);
        entered.wait();
        old = app.request(
            request("runtime.snapshot").dump(),
            [&](Payload value, std::exception_ptr error) noexcept {
                encoded = std::move(value);
                failure = error;
            });
        // This owner operation follows capture of the old request, while its renderer
        // is still waiting. Publishing cannot depend on the response worker.
        terminal::ApplicationTestAccess::advance_publication(app);
        EXPECT_EQ(old.wait_for(0s), std::future_status::timeout);
    }
    old.get();
    ASSERT_FALSE(failure);
    const auto delayed = parse_json(*encoded).at("result");
    const auto current = app.dispatch(request("runtime.snapshot", {{"since", std::uint64_t{0}}}));
    EXPECT_GT(current.at("diagnostics").at("succeeded"), delayed.at("diagnostics").at("succeeded"));
    EXPECT_GT(current.at("revision"), delayed.at("revision"));
}

TEST(TerminalApplication, CommandCountersAloneDoNotAdvanceSnapshotRevision)
{
    terminal::Application app;
    const auto initial = app.dispatch(request("runtime.snapshot"));
    const auto revision = initial.at("revision").get<std::uint64_t>();
    terminal::ApplicationTestAccess::count_success(app);
    const auto polled = app.dispatch(request("runtime.snapshot", {{"since", revision}}));
    EXPECT_TRUE(polled.value("unchanged", false));
    EXPECT_EQ(polled.at("revision"), revision);
}

TEST(TerminalApplication, ClosingDrainsAdmittedRequestsBeforeReleasingApplicationState)
{
    auto app = std::make_unique<terminal::Application>();
    app->dispatch(request("runtime.snapshot"));
    std::promise<void> entered, release;
    const auto released = release.get_future().share();
    auto held = terminal::ApplicationTestAccess::slow_settings(*app, entered, released);
    entered.get_future().wait();
    std::atomic<unsigned> completions{0};
    auto pending = app->request(
        request("market.endpoint.clear").dump(),
        [&](Payload, std::exception_ptr) noexcept {
            ++completions;
        });
    std::promise<void> closing;
    auto stopped = std::async(std::launch::async, [owned = std::move(app), &closing]() mutable {
        closing.set_value();
        owned.reset();
    });
    closing.get_future().wait();
    EXPECT_EQ(stopped.wait_for(30ms), std::future_status::timeout);
    release.set_value();
    EXPECT_NO_THROW(stopped.get());
    EXPECT_NO_THROW(held.get());
    EXPECT_NO_THROW(pending.get());
    EXPECT_EQ(completions.load(), 1U);
}

TEST(TerminalApplication, WireResponsesCompleteWhileReadWorkersAreBlocked)
{
    terminal::Application app;
    std::latch entered(2);
    std::promise<void> release;
    const auto released = release.get_future().share();
    Payload response;
    std::exception_ptr failure;
    std::vector<std::future<void>> pending;

    struct Release
    {
        ~Release()
        {
            signal.set_value();
            for (auto& operation : pending)
                operation.wait();
        }

        std::promise<void>& signal;
        std::vector<std::future<void>>& pending;
    } guard{release, pending};

    for (unsigned i = 0; i < 2; ++i)
        pending.push_back(terminal::ApplicationTestAccess::slow_read(app, entered, released));
    entered.wait();
    auto complete = [&](Payload value, std::exception_ptr error) noexcept {
        response = std::move(value);
        failure = error;
    };
    pending.push_back(app.request(request("runtime.snapshot").dump(), complete));
    ASSERT_EQ(pending.back().wait_for(testing_support::bound(1s)), std::future_status::ready);
    EXPECT_FALSE(failure);
    EXPECT_TRUE(parse_json(*response).contains("result"));
    pending.push_back(app.request(request("market.endpoint.clear").dump(), complete));
    ASSERT_EQ(pending.back().wait_for(testing_support::bound(1s)), std::future_status::ready);
    EXPECT_FALSE(failure);
    EXPECT_TRUE(parse_json(*response).contains("result"));
    pending.push_back(app.request("{", complete));
    ASSERT_EQ(pending.back().wait_for(testing_support::bound(1s)), std::future_status::ready);
    EXPECT_FALSE(failure);
    EXPECT_EQ(parse_json(*response).at("error").at("code"), "invalid_request");
}

TEST(TerminalApplication, QueuedSnapshotRepliesKeepTheirAllowanceAndLeaveCommandRepliesAvailable)
{
    Payload held;
    {
        terminal::Application app;
        const auto call = [&](std::string wire) {
            Payload response;
            std::exception_ptr failure;
            app.request(
                   std::move(wire),
                   [&](Payload value, std::exception_ptr error) noexcept {
                       response = std::move(value);
                       failure = error;
                   })
                .get();
            if (failure)
                std::rethrow_exception(failure);
            return response;
        };
        const auto wire = request("runtime.snapshot").dump();
        const auto size = call(wire)->size();
        terminal::ApplicationTestAccess::snapshot_budget(app, size + size / 2);
        held = call(wire);
        EXPECT_TRUE(parse_json(*held).contains("result"));
        try {
            (void)call(wire);
            FAIL() << "queued snapshot reply lost its byte allowance";
        } catch (const Error& error) {
            EXPECT_EQ(error.code(), ErrorCode::resource_exhausted);
            EXPECT_STREQ(
                error.what(),
                "Native response capacity reached; command outcome may be unknown");
        }
        EXPECT_EQ(parse_json(*call("{")).at("error").at("code"), "invalid_request");
        std::jthread consumer([reply = std::move(held)]() mutable {
            reply.reset();
        });
        consumer.join();
        held = call(wire);
    }
    EXPECT_TRUE(parse_json(*held).contains("result"));
}

TEST(TerminalApplication, ServiceIoReleasesLaneSlotBeforeSignalingCompletion)
{
    terminal::ServiceIo io;
    std::atomic<bool> release{false};
    std::vector<std::future<void>> held;
    held.reserve(terminal::ServiceIo::application_capacity - 1);
    for (std::size_t i = 0; i + 1 < terminal::ServiceIo::application_capacity; ++i)
        held.push_back(io.submit<void>(
            [&](std::stop_token) -> PolledTask<void> {
                co_await PollUntil{[&] {
                    return release.load(std::memory_order_acquire);
                }};
            },
            terminal::ServiceIo::Lane::application));

    std::future<int> followup;
    std::exception_ptr followup_error;
    io.submit<int>(
          [](std::stop_token) -> PolledTask<int> {
              co_return 7;
          },
          [&](int value, std::exception_ptr error) {
              EXPECT_EQ(value, 7);
              EXPECT_FALSE(error);
              try {
                  followup = io.submit<int>(
                      [](std::stop_token) -> PolledTask<int> {
                          co_return 42;
                      },
                      terminal::ServiceIo::Lane::application);
              } catch (...) {
                  followup_error = std::current_exception();
              }
          },
          terminal::ServiceIo::Lane::application)
        .get();

    EXPECT_FALSE(followup_error);
    ASSERT_TRUE(followup.valid());
    EXPECT_EQ(followup.get(), 42);

    // Also verify the future-only submit overload frees its slot before resolving.
    auto direct = io.submit<int>(
        [](std::stop_token) -> PolledTask<int> {
            co_return 9;
        },
        terminal::ServiceIo::Lane::application);
    EXPECT_EQ(direct.get(), 9);
    auto immediate = io.submit<int>(
        [](std::stop_token) -> PolledTask<int> {
            co_return 11;
        },
        terminal::ServiceIo::Lane::application);
    EXPECT_EQ(immediate.get(), 11);

    release.store(true, std::memory_order_release);
    for (auto& pending : held)
        pending.get();
}

TEST(TerminalTrading, ARequestWaitingOnOneAccountDoesNotHoldBackAnother)
{
    LiveService slow(true), other(false);
    terminal::ServiceIo io;
    auto pending = terminal::call_trading(io, slow.address(), {{"queryCosts", Json::object()}});
    ASSERT_TRUE(slow.wait());
    const auto started = std::chrono::steady_clock::now();
    const auto reply = terminal::call_trading(
        io,
        other.address(),
        {{"sendCommand",
            {{"requestId", "revoke"},
                {"accountId", "fixture-record"},
                {"policyRevision", "fixture-policy"},
                {"revoke", Json::object()}}}})
                           .get();
    EXPECT_LT(std::chrono::steady_clock::now() - started, testing_support::bound(1s));
    EXPECT_EQ(reply.at("sendCommand").at("id"), "fixture-record");
    EXPECT_EQ(pending.wait_for(0s), std::future_status::timeout);
    slow.release();
    ASSERT_EQ(pending.wait_for(3s), std::future_status::ready);
    EXPECT_NO_THROW((void)pending.get());
}

TEST(TerminalTrading, AServiceOfAnotherProtocolIsRefused)
{
    // The fixture reports no routine protocol, as a Trading build from other business .proto files would differ,
    // while keeping the frozen emergency contract active for stopStrategy, cancelOrder, and revoke.
    LiveService service(false);
    terminal::ServiceIo io;
    try {
        (void)terminal::call_trading(io, service.address(), {{"getHealth", Json::object()}}).get();
        FAIL() << "a Trading service of another protocol was accepted";
    } catch (const Error& error) {
        EXPECT_EQ(error.code(), ErrorCode::conflict);
    }

    const auto initial =
        terminal::call_trading(io, service.address(), {{"getEmergency", Json::object()}})
            .get()
            .at("getEmergency");
    EXPECT_EQ(initial.at("authorized"), true);
    EXPECT_EQ(initial.at("activeStrategyId"), "inst-1");
    ASSERT_EQ(initial.at("workingOrders").size(), 1U);

    const auto after_stop = terminal::call_trading(
        io,
        service.address(),
        {{"emergencyControl", {{"stopStrategy", {{"instanceId", "inst-1"}}}}}})
                                .get()
                                .at("emergencyControl");
    EXPECT_FALSE(after_stop.contains("activeStrategyId"));

    const auto after_cancel = terminal::call_trading(
        io,
        service.address(),
        {{"emergencyControl",
            {{"cancelOrder",
                {{"requestId", "emg-can"},
                    {"accountId", "fixture-record"},
                    {"policyRevision", "fixture-policy"},
                    {"orderId", "ord-1"}}}}}})
                                  .get()
                                  .at("emergencyControl");
    EXPECT_FALSE(after_cancel.contains("workingOrders"));

    const auto after_revoke = terminal::call_trading(
        io,
        service.address(),
        {{"emergencyControl",
            {{"revoke",
                {{"requestId", "emg-rev"},
                    {"accountId", "fixture-record"},
                    {"policyRevision", "fixture-policy"}}}}}})
                                  .get()
                                  .at("emergencyControl");
    EXPECT_FALSE(after_revoke.contains("authorized"));
}

TEST(TerminalTrading, ClosingCancelsAnUnansweredRequest)
{
    LiveService slow(true);
    auto io = std::make_unique<terminal::ServiceIo>();
    auto pending = terminal::call_trading(*io, slow.address(), {{"queryCosts", Json::object()}});
    ASSERT_TRUE(slow.wait());
    const auto started = std::chrono::steady_clock::now();
    io.reset();
    EXPECT_LT(std::chrono::steady_clock::now() - started, testing_support::bound(500ms));
    EXPECT_THROW(pending.get(), Error);
}

TEST(TerminalTrading, AcceptsLargeStrategyPackagePayloadsOver64KiB)
{
    terminal::Application app;
    Payload response;
    std::exception_ptr failure;
    const auto large_archive = std::string(140 * 1024, 'A');
    const auto wire = request(
        "trading.call",
        {{"account", "missing-account"},
            {"request",
                {{"publishStrategy",
                    {{"manifest",
                         {{"name", "ma_cross"},
                             {"version", "1.0.0"},
                             {"entry", "ma_cross:MaCross"}}},
                        {"archive", large_archive}}}}}})
                          .dump();
    ASSERT_GT(wire.size(), 100 * 1024U);
    app.request(
           wire,
           [&](Payload value, std::exception_ptr error) noexcept {
               response = std::move(value);
               failure = error;
           })
        .get();
    ASSERT_FALSE(failure);
    const auto parsed = parse_json(*response);
    ASSERT_TRUE(parsed.contains("error"));
    EXPECT_NE(parsed.at("error").at("message"), "invalid native API request");
}

TEST(TerminalMarket, RequestsAndTheWatchUseSavedTlsWithoutStartingLab)
{
    const auto root =
        std::filesystem::temp_directory_path() / ("asterion-data-ui-" + unique_process_id());

    struct Cleanup
    {
        ~Cleanup()
        {
            std::error_code ignored;
            std::filesystem::remove_all(root, ignored);
        }

        std::filesystem::path root;
    } cleanup{root};

    testing_support::WarehouseHost host(root / "warehouse");
    testing_support::MarketHost market(root / "market");
    terminal::Application app;
    const auto identity = app.dispatch(request("runtime.snapshot"));
    {
        std::ifstream input(host.root / "config/warehouse.json");
        auto config = Json::parse(input);
        config["clients"].push_back({{"fingerprint", identity.at("client_fingerprint")}});
        config["acquisition"]["exchanges"] = {"SHFE", "GFEX"};
        replace_file_durably(host.root / "config/warehouse.json", config.dump());
    }
    {
        std::ifstream input(market.root / "config/market.json");
        auto config = Json::parse(input);
        config["clients"].push_back({{"fingerprint", identity.at("client_fingerprint")}});
        replace_file_durably(market.root / "config/market.json", config.dump());
    }
    host.start();
    market.start();
    {
        auto ready = host.open();
        auto live = market.open();
    }
    app.dispatch(request(
        "warehouse.endpoint.save",
        {{"host", "127.0.0.1"},
            {"port", static_cast<unsigned>(host.port)},
            {"fingerprint", host.server_pin}}));
    app.dispatch(request(
        "market.endpoint.save",
        {{"host", "127.0.0.1"},
            {"port", static_cast<unsigned>(market.port)},
            {"fingerprint", market.server_pin}}));
    const auto call = [](Json operation) {
        return request("warehouse.call", {{"request", std::move(operation)}});
    };
    auto first = terminal::ApplicationTestAccess::submit(
        app,
        call({{"getAcquisitionOptions", Json::object()}}));
    auto second =
        terminal::ApplicationTestAccess::submit(app, call({{"getDatasetVersion", Json::object()}}));
    const auto catalog = first.get();
    const auto& options = catalog.at("warehouse").at("getAcquisitionOptions");
    Json tables = Json::array();
    for (const auto* name :
        {"TABLE_DAILY", "TABLE_MINUTES", "TABLE_SETTLEMENT", "TABLE_PRICE_TICKS"})
        tables.push_back({{"table", name}, {"exchanges", Json::array({"SHFE", "GFEX"})}});
    tables.push_back({{"table", "TABLE_WAREHOUSE_RECEIPTS"}, {"exchanges", Json::array({"SHFE"})}});
    tables.push_back(
        {{"table", "TABLE_MEMBER_POSITIONS"}, {"exchanges", Json::array({"SHFE", "GFEX"})}});
    tables.push_back({{"table", "TABLE_INVENTORY"}, {"exchanges", Json::array({"SHFE"})}});
    EXPECT_EQ(options.at("tables"), tables);
    EXPECT_TRUE(second.get().at("warehouse").contains("getDatasetVersion"));
    EXPECT_THROW(
        app.dispatch(request("market.call", {{"request", {{"streamQuotes", Json::object()}}}})),
        std::invalid_argument);
    EXPECT_TRUE(
        app.dispatch(request("market.watch", {{"restart", false}})).at("market_watch").is_null());
    // An open watch hands the page its frames in order, the first one complete.
    app.dispatch(request("market.open"));
    Json frames = Json::array();
    const auto until = std::chrono::steady_clock::now() + testing_support::bound(5s);
    while (frames.empty() && std::chrono::steady_clock::now() < until) {
        frames = app.dispatch(request("market.watch", {{"restart", false}}))
                     .at("market_watch")
                     .at("frames");
        std::this_thread::sleep_for(50ms);
    }
    ASSERT_FALSE(frames.empty());
    ASSERT_TRUE(frames[0].contains("full"));
    EXPECT_TRUE(frames[0].at("full").contains("catalog"));
    for (std::size_t i = 1; i < frames.size(); ++i)
        EXPECT_TRUE(frames[i].contains("changed"));
    EXPECT_FALSE(app.dispatch(request("runtime.snapshot")).contains("market"));
    const auto read_watch = [&](bool restart) {
        return app.dispatch(request("market.watch", {{"restart", restart}})).at("market_watch");
    };
    // A page that asks for a new stream gets it complete.
    frames = read_watch(true).at("frames");
    const auto resumed = std::chrono::steady_clock::now() + testing_support::bound(5s);
    while (frames.empty() && std::chrono::steady_clock::now() < resumed) {
        std::this_thread::sleep_for(50ms);
        frames = read_watch(false).at("frames");
    }
    ASSERT_FALSE(frames.empty());
    EXPECT_TRUE(frames[0].contains("full"));
    EXPECT_EQ(read_watch(false).at("error"), "");
    // A stream that cannot come back says why.
    market.process.reset();
    const auto gone = std::chrono::steady_clock::now() + testing_support::bound(10s);
    auto failed = read_watch(false);
    while (failed.at("error") == "" && std::chrono::steady_clock::now() < gone) {
        std::this_thread::sleep_for(50ms);
        failed = read_watch(false);
    }
    EXPECT_NE(failed.at("error"), "");
    EXPECT_FALSE(failed.at("online"));
    app.dispatch(request("market.close"));
    EXPECT_FALSE(std::filesystem::exists(host.root / "data/acquisition/forbidden.pb"));
    app.dispatch(request("market.endpoint.clear"));
    app.dispatch(request("warehouse.endpoint.clear"));
    for (const auto& [cleared, expected] : std::vector<std::pair<Json, std::string_view>>{
             {request("market.open"), "no Market is configured"},
             {call({{"getStatus", Json::object()}}), "no Warehouse is configured"}
         }) {
        try {
            app.dispatch(cleared);
            FAIL() << "expected not_found after endpoint clear";
        } catch (const Error& error) {
            EXPECT_EQ(error.code(), ErrorCode::not_found);
            EXPECT_EQ(std::string_view(error.what()), expected);
        }
    }
}

TEST(StrategyDirectory, BuiltInModulesAreReadOnlyCopiesThatFollowTheShippedVersion)
{
    namespace fs = std::filesystem;
    const auto root = fs::temp_directory_path() / ("ast-research-" + unique_process_id());
    const auto builtin = root / "builtin", research = root / "research";
    const auto write = [](const fs::path& path, std::string_view text) {
        fs::create_directories(path.parent_path());
        std::ofstream(path) << text;
    };
    const auto read = [](const fs::path& path) {
        std::ifstream input(path);
        return std::string{std::istreambuf_iterator<char>(input), {}};
    };
    write(builtin / "strategies/ma.py", "v1");
    write(builtin / "factors/old.py", "old");
    write(research / "strategies/mine.py", "mine");
    write(research / "strategies/clash.py", "my clash");
    write(builtin / "strategies/clash.py", "built-in clash");
    terminal::sync_builtin_research(builtin, research);
    EXPECT_EQ(read(research / "strategies/ma.py"), "v1");
    EXPECT_EQ(
        fs::status(research / "strategies/ma.py").permissions() & fs::perms::owner_write,
        fs::perms::none);
    // A new version replaces the copy and drops what it no longer ships.
    write(builtin / "strategies/ma.py", "v2");
    fs::remove(builtin / "factors/old.py");
    terminal::sync_builtin_research(builtin, research);
    EXPECT_EQ(read(research / "strategies/ma.py"), "v2");
    EXPECT_FALSE(fs::exists(research / "factors/old.py"));
    // The user's own modules stay, even one named like a built-in.
    EXPECT_EQ(read(research / "strategies/mine.py"), "mine");
    EXPECT_EQ(read(research / "strategies/clash.py"), "my clash");
    fs::permissions(research / "strategies/ma.py", fs::perms::owner_write, fs::perm_options::add);
    fs::remove_all(root);
}

TEST(TerminalApplication, SnapshotRejectsMalformedQueriesBeforeReadingState)
{
    terminal::Application app;
    for (const auto& params : std::vector<Json>{
             nullptr,
             Json::array(),
             true,
             "invalid",
             {{"extra", true}},
             {{"since", -1}},
             {{"since", 1.5}},
             {{"since", "1"}},
             {{"since", 0}, {"extra", true}}
         }) {
        EXPECT_THROW(app.dispatch(request("runtime.snapshot", params)), std::invalid_argument);
    }
    EXPECT_TRUE(app.dispatch(request("runtime.snapshot")).is_object());
}

TEST(TerminalApplication, StopIsIdempotentAndRejectsSubsequentRequests)
{
    terminal::Application app;
    EXPECT_TRUE(app.dispatch(request("runtime.snapshot")).is_object());
    app.stop();
    app.stop();
    EXPECT_THROW(
        (void)app.request(request("runtime.snapshot").dump(), [](Payload, std::exception_ptr) {}),
        Error);
}

TEST(LabSupervisor, StartupHeartbeatProbesDoNotReportAnError)
{
    namespace fs = std::filesystem;
    const auto logging = terminal::program_directory("lab") / "config" / "logging.json";
    fs::create_directories(logging.parent_path());
    std::ofstream(logging) << "{}\n";
    const auto script = terminal::asterion_root() / ("slow-lab-" + unique_process_id() + ".sh");
    {
        std::ofstream output(script);
        output << "#!/bin/sh\nexec sleep 30\n";
    }
    fs::permissions(script, fs::perms::owner_all, fs::perm_options::replace);

    terminal::LabSupervisor supervisor([&]() -> std::optional<fs::path> {
        return script;
    });
    auto pending = supervisor.serving();
    const auto deadline = std::chrono::steady_clock::now() + testing_support::bound(3s);
    while (std::chrono::steady_clock::now() < deadline) {
        const auto current = supervisor.view();
        if (current.is_object() && current.at("state") == "starting"
            && current.at("pid").get<int>() > 0)
            break;
        std::this_thread::sleep_for(20ms);
    }
    std::this_thread::sleep_for(600ms);
    const auto view = supervisor.view();
    EXPECT_EQ(view.at("state"), "starting");
    EXPECT_EQ(view.at("error"), "");
    EXPECT_EQ(pending.wait_for(0ms), std::future_status::timeout);
    supervisor.stop();
    EXPECT_THROW((void)pending.get(), Error);
    fs::remove(script);
}

TEST(LabSupervisor, ClearCacheAndRestartManageCacheAndChildProcess)
{
    namespace fs = std::filesystem;
    const auto logging = terminal::program_directory("lab") / "config" / "logging.json";
    fs::create_directories(logging.parent_path());
    std::ofstream(logging) << "{}\n";
    const auto cache_file = terminal::LabSupervisor::cache_directory() / "research" / "sample.bin";
    fs::create_directories(cache_file.parent_path());
    {
        std::ofstream output(cache_file, std::ios::binary);
        output << std::string(1024, 'x');
    }
    EXPECT_EQ(terminal::LabSupervisor::cache_bytes(), 1024u);

    const auto script = terminal::asterion_root() / ("restart-lab-" + unique_process_id() + ".sh");
    {
        std::ofstream output(script);
        output << "#!/bin/sh\nexec sleep 30\n";
    }
    fs::permissions(script, fs::perms::owner_all, fs::perm_options::replace);

    terminal::LabSupervisor supervisor([&]() -> std::optional<fs::path> {
        return script;
    });
    // Clearing cache before Lab has started removes cached files without launching Lab.
    EXPECT_EQ(supervisor.clear_cache().get(), 0u);
    EXPECT_FALSE(fs::exists(cache_file));
    EXPECT_TRUE(supervisor.view().is_null());

    // Restarting launches Lab; a second restart replaces the child with a new PID.
    supervisor.restart().get();
    const int first_pid = supervisor.view().at("pid").get<int>();
    EXPECT_GT(first_pid, 0);
    supervisor.restart().get();
    const int second_pid = supervisor.view().at("pid").get<int>();
    EXPECT_GT(second_pid, 0);
    EXPECT_NE(second_pid, first_pid);

    // Clearing cache while Lab is running removes files and restarts Lab cleanly.
    fs::create_directories(cache_file.parent_path());
    std::ofstream(cache_file, std::ios::binary) << "cached";
    EXPECT_GT(terminal::LabSupervisor::cache_bytes(), 0u);
    EXPECT_EQ(supervisor.clear_cache().get(), 0u);
    const int third_pid = supervisor.view().at("pid").get<int>();
    EXPECT_GT(third_pid, 0);
    EXPECT_NE(third_pid, second_pid);

    supervisor.stop();
    fs::remove(script);
}
