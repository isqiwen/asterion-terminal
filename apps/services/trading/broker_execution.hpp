#pragma once
#include "broker_send_gate.hpp"
#include <asterion/futures/account.hpp>
#include <algorithm>
#include <chrono>
#include <future>
#include <memory>
#include <map>
#include <optional>
#include <set>
#include <string_view>
#include <tuple>
#include <vector>

namespace asterion {

// Asterion's own outcomes share error_code and dispatch result fields with the
// provider's codes, which never use this range.
namespace broker_code {

inline constexpr int sdk_failure = -1000;
inline constexpr int login_incomplete = -1001;
inline constexpr int query_timeout = -1002;
// The connection that prepared the request has ended or is closing.
inline constexpr int session_changed = -1003;
inline constexpr int exposure_changed = -1004;
inline constexpr int expired = -1005;
inline constexpr int dispatch_busy = -1006;
inline constexpr int permit_refused = -1007;
// Accepted events were kept; the account needs reconciliation.
inline constexpr int callback_overflow = -1008;

} // namespace broker_code
// Live accounts are owned by the broker. These are broker-reported
// observations converted at the provider boundary, not a local ledger; money
// arrives as provider values rounded to 0.01.
enum class BrokerOrderStatus
{
    submitted,
    accepted,
    partially_filled,
    filled,
    cancelled,
    rejected
};

inline bool working(BrokerOrderStatus status)
{
    return status == BrokerOrderStatus::submitted || status == BrokerOrderStatus::accepted
        || status == BrokerOrderStatus::partially_filled;
}

struct BrokerOrder
{
    // Caller identity; empty for an order this process cannot attribute (placed
    // by another client, or a journal that did not record the broker key).
    std::string order_id;
    // Provider identity allocated before sending, e.g. CTP "front:session:ref".
    std::string broker_key;
    // Exchange identity once accepted, e.g. "SHFE:      123456" trimmed.
    std::string exchange_order_id;
    InstrumentId instrument;
    Side side = Side::buy;
    Offset offset = Offset::open;
    Decimal quantity, filled, limit_price;
    BrokerOrderStatus status = BrokerOrderStatus::submitted;
    int error_code = 0;
    std::optional<int> cancel_error = std::nullopt;
};

// What a login needs besides the account's identity. The front and AppID may
// change between logins without making it another account.
struct BrokerLogin
{
    std::string front, app_id, password, auth_code;
};

struct BrokerTrade
{
    std::string trade_id; // "<venue>:<exchange trade id>", unique per trading day and side
    std::string order_id, exchange_order_id;
    InstrumentId instrument;
    Side side = Side::buy;
    Offset offset = Offset::open;
    Decimal quantity, price;
    std::string trading_day, trade_time;
    // When Trading received the report.
    std::int64_t received_ms = 0;
};

struct BrokerPosition
{
    InstrumentId instrument;
    Side side = Side::buy;
    Decimal today, yesterday;
    // The broker's own figures in yuan: what the lots cost at their opening or
    // last settlement prices, their profit since, and the margin they take.
    Decimal cost, profit, margin;
};

struct BrokerFunds
{
    Decimal balance, available, margin, commission, close_profit, position_profit;
    Decimal pre_balance = {}, deposit = {}, withdraw = {}, frozen_margin = {};
};
// Margin and commission rates the broker applies to this account for one
// contract. Margin takes the higher of the long and short rates. "ready"
// once both queries answered with a row; "unavailable" if either returned
// none or failed.
enum class BrokerCostsState
{
    querying,
    ready,
    unavailable
};

constexpr std::string_view broker_costs_state_name(BrokerCostsState state) noexcept
{
    switch (state) {
        case BrokerCostsState::querying:
            return "querying";
        case BrokerCostsState::ready:
            return "ready";
        case BrokerCostsState::unavailable:
            return "unavailable";
    }
    return "unavailable";
}

struct BrokerCosts
{
    InstrumentId instrument;
    BrokerCostsState state = BrokerCostsState::querying;
    int error_code = 0;
    std::int64_t queried_ms = 0;
    std::optional<FuturesCosts> costs;
};

inline constexpr auto quote_validity = std::chrono::seconds{10};

inline std::int64_t quote_expiry_ms(std::int64_t source, std::int64_t received)
{
    if (source <= 0 || received <= 0 || source - received > 2000)
        return 0;
    return std::min(source, received) + std::chrono::milliseconds{quote_validity}.count();
}

// The broker's current market for one contract; prices the exchange has not
// set (no trade yet, no limit) are absent.
struct BrokerQuote
{
    InstrumentId instrument;
    std::optional<Decimal> last, pre_settlement, upper_limit, lower_limit;
    std::string trading_day, update_time;
    std::uint64_t connection_generation = 0;
    std::int64_t source_ms = 0;
    std::chrono::steady_clock::time_point expires_at;
};
enum class BrokerPhase
{
    disconnected,
    connecting,
    authenticating,
    logging_in,
    confirming,
    synchronizing,
    ready,
    error
};

constexpr std::string_view broker_phase_name(BrokerPhase phase) noexcept
{
    switch (phase) {
        case BrokerPhase::disconnected:
            return "disconnected";
        case BrokerPhase::connecting:
            return "connecting";
        case BrokerPhase::authenticating:
            return "authenticating";
        case BrokerPhase::logging_in:
            return "logging_in";
        case BrokerPhase::confirming:
            return "confirming";
        case BrokerPhase::synchronizing:
            return "synchronizing";
        case BrokerPhase::ready:
            return "ready";
        case BrokerPhase::error:
            return "error";
    }
    return "error";
}

struct BrokerSnapshot
{
    struct MarginSnapshot
    {
        Decimal held, frozen;
        std::size_t trade_count;
        std::set<std::string> working_opens;
    };

    using NonSpeculativeLots = std::map<std::pair<InstrumentId, char>, Decimal>;
    using CloseLots = std::map<std::tuple<InstrumentId, Side, Offset>, Decimal>;

    bool reconciled_for(const InstrumentId& id) const
    {
        return positions_reconciled
            || (!unreconciled_instruments.empty() && !unreconciled_instruments.contains(id));
    }

    // Orders are accepted only when ready.
    BrokerPhase phase = BrokerPhase::disconnected;
    int error_code = 0;
    std::string trading_day;
    // Increments on every change; lets callers skip unchanged snapshots.
    std::uint64_t sequence = 0;
    // Changes whenever a connection ends; authorization is scoped to this value.
    std::uint64_t connection_generation = 0;
    // Risk must use this revision when submitting. Opening orders require all
    // observed fills to be included in a completed position query.
    std::uint64_t exposure_revision = 0;
    bool positions_reconciled = false;
    std::set<InstrumentId> unreconciled_instruments;
    Decimal unreconciled_open_lots;

    // Wall-clock ms of the last completed funds/positions/orders/trades query.
    std::int64_t synchronized_ms = 0;
    std::int64_t valuation_basis_ms = 0;
    std::optional<BrokerFunds> funds;
    std::chrono::steady_clock::time_point funds_completed_at;
    std::vector<BrokerPosition> positions;
    NonSpeculativeLots non_speculative;
    std::vector<BrokerOrder> orders;
    std::vector<BrokerTrade> trades;
    std::vector<BrokerCosts> costs;
    CloseLots unreconciled_close_lots;
    std::optional<MarginSnapshot> margin_snapshot;
    bool refreshing_funds = false;
};

// A provider-prepared order owns immutable identity and wire data. Preparation
// has no broker side effects. Destroying it without dispatch sends nothing.
// The originating trader must outlive the preparation.
class PreparedBrokerOrder
{
public:
    virtual ~PreparedBrokerOrder() = default;
    PreparedBrokerOrder(const PreparedBrokerOrder&) = delete;
    PreparedBrokerOrder& operator=(const PreparedBrokerOrder&) = delete;

    const BrokerOrder& order() const noexcept
    {
        return order_;
    }

protected:
    explicit PreparedBrokerOrder(BrokerOrder order)
        : order_(std::move(order))
    {}

private:
    const BrokerOrder order_;
};

struct BrokerDispatchResult
{
    int code = 0;
    // False is positive evidence that the SDK request was never invoked.
    // True does not prove acceptance, execution, rejection or cancellation.
    bool invoked = false;
};

} // namespace asterion
