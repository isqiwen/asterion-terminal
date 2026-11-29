#include "live.hpp"
#include "support/timing.hpp"
#include <asterion/system/process/child.hpp>
#include <gtest/gtest.h>
#include <httplib.h>
#include <fstream>
#include <mutex>
#include <thread>

using namespace asterion;
using namespace std::chrono_literals;
namespace wire = ::market;
using Live = asterion::market::Live;

class MarketRecovery : public ::testing::Test
{
protected:
    void SetUp() override
    {
        settings.directory = std::filesystem::temp_directory_path()
            / ("asterion-market-recovery-" + unique_process_id());
        settings.ctp_library = ASTERION_TEST_CTP;
        settings.ctp_catalog_library = ASTERION_TEST_CTP_TRADER;
        settings.market = {"tcp://127.0.0.1:1", "9999", "steady", "secret"};
        settings.catalog = {"tcp://127.0.0.1:1", "9999", "catalog", "secret", "app", "auth"};
        std::filesystem::create_directories(settings.directory / "ctp-flow");
        std::filesystem::create_directories(settings.directory / "ctp-catalog-flow");
    }

    void TearDown() override
    {
        live.reset();
        std::filesystem::remove_all(settings.directory);
    }

    wire::Status advance(Live::Clock::time_point now = Live::Clock::now())
    {
        live->maintain(now);
        for (const auto& event : live->poll().events)
            live->apply(event, now);
        wire::Status status;
        live->status(status);
        return status;
    }

    bool wait(auto ready)
    {
        const auto until = Live::Clock::now() + testing_support::bound(10s);
        while (Live::Clock::now() < until) {
            if (ready(advance()))
                return true;
            std::this_thread::sleep_for(1ms);
        }
        return false;
    }

    asterion::market::Settings settings;
    std::unique_ptr<Live> live;
};

TEST_F(MarketRecovery, AStalledConnectionReportsItsTimeoutAndReconnects)
{
    const auto hold = settings.directory / "ctp-flow/hold-front";
    std::ofstream(hold).put('1');
    live = std::make_unique<Live>(settings);
    const auto started = Live::Clock::now();
    EXPECT_EQ(advance().feed().state(), wire::FEED_STATE_CONNECTING);
    const auto first = advance(started + 31s);
    EXPECT_EQ(first.feed().state(), wire::FEED_STATE_RECONNECTING);
    EXPECT_EQ(first.feed().error(), "CTP market front connection timed out");
    // Retry attempt stays steadily in reconnecting state without flapping back to connecting.
    const auto retrying = advance(started + 37s);
    EXPECT_EQ(retrying.feed().state(), wire::FEED_STATE_RECONNECTING);
    EXPECT_EQ(retrying.feed().error(), "CTP market front connection timed out");
    // Second timeout backs off to 10 s instead of retrying after 5 s.
    const auto second = advance(started + 68s);
    EXPECT_EQ(second.feed().state(), wire::FEED_STATE_RECONNECTING);
    std::filesystem::remove(hold);
    advance(started + 74s);
    EXPECT_EQ(advance(started + 74s).feed().state(), wire::FEED_STATE_RECONNECTING);
    advance(started + 79s);
    ASSERT_TRUE(wait([](const auto& status) {
        return status.feed().state() == wire::FEED_STATE_CONNECTED;
    }));
    EXPECT_TRUE(advance().feed().error().empty());
    EXPECT_EQ(advance(started + 2min).feed().state(), wire::FEED_STATE_CONNECTED);
}

TEST_F(MarketRecovery, AStalledLoginReportsItsOwnStageAndReconnects)
{
    const auto hold = settings.directory / "ctp-flow/hold-login";
    std::ofstream(hold).put('1');
    live = std::make_unique<Live>(settings);
    ASSERT_TRUE(wait([](const auto& status) {
        return status.feed().state() == wire::FEED_STATE_LOGGING_IN;
    }));
    const auto started = Live::Clock::now();
    const auto timed_out = advance(started + 31s);
    EXPECT_EQ(timed_out.feed().state(), wire::FEED_STATE_RECONNECTING);
    EXPECT_EQ(timed_out.feed().error(), "CTP market login timed out");
    std::filesystem::remove(hold);
    advance(started + 37s);
    ASSERT_TRUE(wait([](const auto& status) {
        return status.feed().state() == wire::FEED_STATE_CONNECTED;
    }));
}

TEST_F(MarketRecovery, ARejectedPasswordIsNotRetried)
{
    std::filesystem::create_directories(settings.directory / "ctp-flow");
    std::ofstream(settings.directory / "ctp-flow/count-logins").put('1');
    std::ofstream(settings.directory / "ctp-flow/disconnect-after-reject").put('1');
    settings.market.password = "reject-test-only";
    live = std::make_unique<Live>(settings);
    ASSERT_TRUE(wait([](const auto& status) {
        return status.feed().state() == wire::FEED_STATE_FAILED;
    }));
    EXPECT_EQ(advance(Live::Clock::now() + 1h).feed().ctp_error(), 3);
    EXPECT_EQ(advance(Live::Clock::now() + 2h).feed().state(), wire::FEED_STATE_FAILED);
    EXPECT_EQ(advance().feed().ctp_error(), 3);
    EXPECT_EQ(std::filesystem::file_size(settings.directory / "ctp-flow/login-attempts"), 1U);
}

TEST_F(MarketRecovery, AnInactiveMarketFrontRecovers)
{
    const auto inactive = settings.directory / "ctp-flow/front-inactive";
    std::ofstream(inactive).put('1');
    live = std::make_unique<Live>(settings);
    ASSERT_TRUE(wait([](const auto& status) {
        return status.feed().ctp_error() == 8;
    }));
    EXPECT_EQ(advance().feed().state(), wire::FEED_STATE_RECONNECTING);
    std::filesystem::remove(inactive);
    advance(Live::Clock::now() + 11s);
    ASSERT_TRUE(wait([](const auto& status) {
        return status.feed().state() == wire::FEED_STATE_CONNECTED;
    }));
}

TEST_F(MarketRecovery, RejectedCatalogCredentialsAreNotRetried)
{
    settings.catalog.auth_code = "bad-auth";
    live = std::make_unique<Live>(settings);
    ASSERT_TRUE(wait([](const auto& status) {
        return status.catalog().state() == wire::CATALOG_STATE_FAILED;
    }));
    EXPECT_NE(advance().catalog().error().find("63"), std::string::npos);
    EXPECT_EQ(advance(Live::Clock::now() + 1h).catalog().state(), wire::CATALOG_STATE_FAILED);
    EXPECT_EQ(advance(Live::Clock::now() + 2h).catalog().state(), wire::CATALOG_STATE_FAILED);
    EXPECT_EQ(advance().feed().state(), wire::FEED_STATE_CONNECTED);
}

TEST_F(MarketRecovery, AnInactiveCatalogFrontIsRetriedWithoutDisconnectingTheFeed)
{
    const auto hold = settings.directory / "ctp-catalog-flow/not-initialized";
    std::ofstream(hold).put('1');
    live = std::make_unique<Live>(settings);
    ASSERT_TRUE(wait([](const auto& status) {
        return status.catalog().state() == wire::CATALOG_STATE_FAILED;
    }));
    const auto failed = advance();
    EXPECT_EQ(failed.feed().state(), wire::FEED_STATE_CONNECTED);
    EXPECT_NE(failed.catalog().error().find("not initialized"), std::string::npos);
    std::filesystem::remove(hold);
    const auto retry = advance(Live::Clock::now() + 11s);
    EXPECT_EQ(retry.catalog().state(), wire::CATALOG_STATE_LOADING);
    EXPECT_EQ(retry.feed().state(), wire::FEED_STATE_CONNECTED);
    ASSERT_TRUE(wait([](const auto& status) {
        return status.catalog().state() == wire::CATALOG_STATE_READY;
    }));
    EXPECT_EQ(advance().subscribed(), 1U);
    EXPECT_TRUE(advance().catalog().error().empty());
}

TEST_F(MarketRecovery, SettlementSyncCode90ReconnectsAndSustainedOutageAlertsOnce)
{
    std::mutex mutex;
    std::vector<Json> alerts_received;
    httplib::Server server;
    server.Post("/hook", [&](const httplib::Request& req, httplib::Response& res) {
        std::lock_guard lock(mutex);
        alerts_received.push_back(Json::parse(req.body));
        res.status = 200;
    });
    const int port = server.bind_to_any_port("127.0.0.1");
    ASSERT_GT(port, 0);
    std::jthread listener([&] {
        server.listen_after_bind();
    });

    struct StopServer
    {
        httplib::Server& s;

        ~StopServer()
        {
            s.stop();
        }
    } stop_server{server};

    const auto url = "http://127.0.0.1:" + std::to_string(port) + "/hook";
    auto webhook = std::make_shared<AlertWebhook>("asterion-market", "market", url);

    const auto md_busy = settings.directory / "ctp-flow/settlement-busy";
    const auto td_busy = settings.directory / "ctp-catalog-flow/settlement-busy";
    std::ofstream(md_busy).put('1');
    std::ofstream(td_busy).put('1');
    live = std::make_unique<Live>(settings, webhook);
    const auto started = Live::Clock::now();

    ASSERT_TRUE(wait([](const auto& status) {
        return status.feed().ctp_error() == 90;
    }));
    EXPECT_EQ(advance().feed().state(), wire::FEED_STATE_RECONNECTING);
    {
        std::lock_guard lock(mutex);
        EXPECT_TRUE(alerts_received.empty());
    }

    // Sustained 5-minute outage emits one deduplicated market_disconnected alert.
    advance(started + 6min);
    advance(started + 7min);
    const auto wait_alerts = [&](std::size_t count) {
        const auto until = Live::Clock::now() + testing_support::bound(5s);
        while (Live::Clock::now() < until) {
            {
                std::lock_guard lock(mutex);
                if (alerts_received.size() >= count)
                    return true;
            }
            std::this_thread::sleep_for(5ms);
        }
        return false;
    };
    ASSERT_TRUE(wait_alerts(1));
    std::this_thread::sleep_for(50ms);
    {
        std::lock_guard lock(mutex);
        ASSERT_EQ(alerts_received.size(), 1U);
        EXPECT_EQ(alerts_received[0].at("service"), "asterion-market");
        EXPECT_EQ(alerts_received[0].at("account"), "market");
        EXPECT_EQ(alerts_received[0].at("kind"), "market_disconnected");
        EXPECT_EQ(alerts_received[0].at("details").at("ctp_error"), 90);
    }

    // Clearing settlement-busy recovers both feed and catalog (CTP 90 was retried, not fatal).
    std::filesystem::remove(md_busy);
    std::filesystem::remove(td_busy);
    advance(started + 8min);
    const auto until = Live::Clock::now() + testing_support::bound(10s);
    bool recovered = false;
    while (Live::Clock::now() < until) {
        const auto st = advance(started + 8min + 12s);
        if (st.feed().state() == wire::FEED_STATE_CONNECTED
            && st.catalog().state() == wire::CATALOG_STATE_READY) {
            recovered = true;
            break;
        }
        std::this_thread::sleep_for(2ms);
    }
    ASSERT_TRUE(recovered);

    // A subsequent non-transient login rejection alerts immediately since recovery cleared seen_.
    live.reset();
    settings.market.password = "reject-test-only";
    live = std::make_unique<Live>(settings, webhook);
    ASSERT_TRUE(wait([](const auto& status) {
        return status.feed().state() == wire::FEED_STATE_FAILED;
    }));
    ASSERT_TRUE(wait_alerts(2));
    {
        std::lock_guard lock(mutex);
        ASSERT_EQ(alerts_received.size(), 2U);
        EXPECT_EQ(alerts_received[1].at("kind"), "market_login_failed");
        EXPECT_EQ(alerts_received[1].at("details").at("ctp_error"), 3);
    }
}
