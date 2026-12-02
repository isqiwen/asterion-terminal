#pragma once
#include "account_records.hpp"
#include "strategy_execution.hpp"
#include <asterion/futures/live_market.hpp>
#include <asterion/trading.pb.h>
#include <asterion/base/serialization.hpp>
#include <asterion/base/time.hpp>
#include <filesystem>
#include <asterion/system/progress.hpp>
#include <future>
#include <memory>
#include <string>
#include <string_view>

namespace asterion {

class AlertWebhook;

} // namespace asterion

namespace asterion::trading {

// Thread-safe entry point for one account. Accepted operations run in order on
// its account thread; shutdown drains them before destroying account resources.
// Callers authenticate and validate the request envelope before entry. Admission
// fixes each command's control revision; revoke/disconnect close send permission
// before the account processes their state changes.
class LiveSession final
{
public:
    struct Health
    {
        Progress::Observation state, persistence, command;
        bool business_ready;
    };

    LiveSession(
        std::filesystem::path directory,
        const std::filesystem::path& ctp_library,
        const std::filesystem::path& ownership_directory,
        const Json& create_manifest = nullptr,
        std::shared_ptr<AlertWebhook> alerts = nullptr,
        std::shared_ptr<const Clock> clock = default_clock());
    ~LiveSession();
    LiveSession(const LiveSession&) = delete;
    LiveSession& operator=(const LiveSession&) = delete;
    // Initialization runs on the account owner. Await it before submitting operations.
    std::shared_future<void> initialized() const;
    // Quiesce mutation admission and invalidate sends; accepted replies may still read.
    void close_admission();
    // After reply drain, stop all resources on their owners. Completion includes SDK release.
    void stop();
    std::shared_future<void> stopped() const;
    std::future<void> connect(BrokerLogin login);
    std::future<void> disconnect();
    std::future<void> query_costs();
    // Admission is bounded; completion acknowledges the durable command outcome.
    [[nodiscard]] std::future<void>
    execute(std::string_view account_id, std::string_view policy_revision, AccountRequest request);
    // Internal C++ execution boundary. Registration does not authorize trading.
    std::future<StrategyAuthorityPtr> register_strategy(
        std::string instance,
        std::vector<InstrumentId> contracts,
        std::optional<StrategyWeightBudget> budget = std::nullopt,
        std::vector<DominantSeriesSpec> series = {},
        StrategyExecutionOptions execution = {});
    std::future<void> roll_strategy_series(
        StrategyAuthorityPtr authority,
        std::size_t series_index,
        InstrumentId next_contract);
    std::future<void> release_strategy(StrategyAuthorityPtr authority);
    std::future<std::string> strategy_failure(StrategyAuthorityPtr authority) const;
    std::future<void> pause_strategy(StrategyAuthorityPtr authority, bool paused);
    std::future<void>
    flatten_strategy(StrategyAuthorityPtr authority, std::vector<MarketQuote> quotes);
    std::future<std::vector<::trading::InstanceEvent>> take_strategy_events(
        StrategyAuthorityPtr authority);
    std::future<StrategyTargetSnapshot> strategy_target_snapshot(
        StrategyAuthorityPtr authority) const;
    std::future<void> execute_strategy(StrategyOrderBasis basis, SubmitOrder order);
    std::future<void> accept_strategy_target(
        StrategyAuthorityPtr authority,
        ::strategy::Decision decision,
        std::vector<MarketQuote> quotes,
        std::chrono::steady_clock::time_point expires_at);
    // `quotes`: the freshest direct observations; each leg is priced from them.
    std::future<void>
    advance_strategy_target(StrategyAuthorityPtr authority, std::vector<MarketQuote> quotes = {});
    std::future<void> observe_quotes(std::vector<MarketQuote> quotes);
    // Detached transport value constructed on the account owner; JSON belongs to Terminal.
    std::future<::trading::Session> snapshot() const;
    std::future<::trading::Orders> orders(std::uint32_t offset, std::uint32_t limit) const;
    std::future<::trading::OrderReceipts> order_receipts(::trading::GetOrderReceipts) const;
    std::future<::trading::Day> day(
        std::string trading_day,
        std::uint32_t offset,
        std::uint32_t limit,
        bool oldest_first = false,
        bool settled_only = false) const;

    bool recovery_required() const noexcept;
    bool strategy_batch_active() const noexcept;
    bool strategy_events_pending() const noexcept;
    bool strategy_has_failure() const noexcept;

    Health health() const noexcept;

private:
    struct Loop;

    std::unique_ptr<Loop> loop_;
};

} // namespace asterion::trading
