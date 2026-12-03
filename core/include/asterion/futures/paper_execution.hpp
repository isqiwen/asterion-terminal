#pragma once
#include <asterion/futures/account.hpp>
#include <asterion/futures/order_limits.hpp>
#include <functional>
#include <map>
#include <optional>
#include <span>
#include <stdexcept>
#include <string>
#include <vector>

namespace asterion {

// A typed order decision, distinct from a broken risk dependency or account failure.
class PaperRiskRejected final : public std::invalid_argument
{
public:
    explicit PaperRiskRejected(RiskReason reason)
        : std::invalid_argument(
              "pre-trade risk rejected: " + std::string(risk_reason_name(reason))),
          reason_(reason)
    {}

    RiskReason reason() const noexcept
    {
        return reason_;
    }

private:
    RiskReason reason_;
};

// Fraction of each bar's volume available to all simulated orders together.
inline const Decimal paper_bar_participation = Decimal::parse("0.1");
Decimal
paper_bar_capacity(Decimal volume, Decimal increment, std::uint32_t competing_flow_multiple);

// One contract of a replayed portfolio: its terms and its ascending bars.
struct ContractBars
{
    // Its price increment is that of its first bar's day.
    ContractTerms terms;
    std::vector<MarketBar> bars;
    // Empty only for explicitly fixed-cost in-memory callers. Persisted inputs
    // always carry a validated, nonempty schedule through the protocol.
    std::vector<FuturesCostVersion> cost_schedule;
    // The days after the first bar's on which its price increment changes,
    // ascending: each bar is on the increment of its day.
    std::vector<PriceIncrementChange> price_increment_changes;
    // What every fill of the contract gives up, in price increments of the
    // fill's day.
    unsigned slippage_ticks = 0;
    // Optional daily price limits, strictly ascending by trading_day.
    std::vector<DayPriceLimits> price_limits;
    std::uint32_t competing_flow_multiple = 0;
};

// Historical bar replay of a futures portfolio. The contracts' bars form one
// event stream ordered by bar time (then contract order); advance consumes
// one bar, advance_targets consumes its timestamp's batch. A working order can only fill on a later
// bar of its own contract than the one it was submitted after: a buy fills
// when the bar's low reaches its limit, at min(open, limit); a sell fills
// when the high reaches it, at max(open, limit). Fills share at most
// paper_bar_participation of that bar's volume. When daily price limits are
// given for a bar's trading day, a limit-up locked bar (low >= upper_limit)
// never fills buys, a limit-down locked bar (high <= lower_limit) never fills
// sells, and fills stay within [lower_limit, upper_limit].
//
// A contract's slippage moves every fill against the order by that many price
// increments of the day and leaves whether it fills alone. An order's limit
// is the worst price it accepts, so the price the bar must reach lies the
// slippage inside it: a buy at limit L fills when the low reaches
// L - slippage, at min(open, L - slippage) + slippage. A target decided at a
// price is placed that much beyond it, and so fills when the bar reaches the
// price itself.
//
// Each day's first bar, or its settlement when no contract has a bar that
// day, brings the day's costs and price increments. A price decided before
// an increment changed is moved onto the new one against the order: a buy
// up, a sale down.
class PaperExecution final
{
public:
    struct Event
    {
        std::size_t contract, bar;
    };

    // A strategy target decided from a preceding bar: the position wanted in
    // lots, positive long and negative short. Apply after any new-day cost
    // change and before matching the next bar of this contract.
    struct Target
    {
        std::string order_id;
        Decimal quantity, limit_price;
        std::optional<Decimal> reference_price = {};
    };

    // One price per contract, ordered as account().contracts(); a contract
    // that has no settlement price that day has none and must hold no position.
    // Days are settled in order, each once: after every bar of the day and of
    // the days before it, and before any bar of a later day. A day need have no
    // bars at all: costs that change with it change all the same. No
    // outstanding orders.
    struct MarginRevaluation
    {
        Decimal previous_rate, rate, margin_before, available_before;
    };

    struct Snapshot
    {
        bool operator==(const Snapshot&) const = default;

        AccountSnapshot account;
        std::size_t cursor, total;
        std::optional<std::int64_t> timestamp_ns;
    };

    PaperExecution(Decimal deposit, std::vector<ContractBars> contracts, OrderLimitsConfig limits);

    void start()
    {
        running_ = true;
    }

    void stop() noexcept
    {
        running_ = false;
    }

    void submit(LimitOrder order, Offset offset);
    void cancel(const std::string& id);
    void seed_position(
        const InstrumentId& instrument,
        Side side,
        Decimal quantity,
        Decimal price,
        bool today = false);

    // Limit rejection submits no target but still observes this bar. Risk
    // dependency/invalid-context and account failures propagate and roll back.
    RiskDecision advance(const std::optional<Target>& target = {});

    // One target per event at the next timestamp: reductions precede openings
    // and share each bar's volume. can_open receives the event index after reductions.
    std::vector<RiskDecision> advance_targets(
        std::span<const std::optional<Target>> targets,
        const std::function<bool(std::size_t)>& can_open);

    // An explicit single-contract percentage model may revalue margin in the
    // same transaction, after settling P&L. The next day still uses its schedule.
    std::optional<MarginRevaluation> settle_scheduled(
        const std::string& trading_day,
        const std::vector<std::optional<Decimal>>& prices,
        std::optional<Decimal> settlement_margin = {});
    void cancel_open_orders();
    // Working orders of one contract only.
    void cancel_open_orders(const InstrumentId& instrument);
    // Moves one contract toward a signed target with limit orders that fill
    // when a bar reaches `price`: their limits lie the contract's slippage
    // beyond it. Routed through normal account checks. Replaces the contract's working
    // orders. A position on the other side is closed first; the target's own
    // side opens on a later call, once that close has filled. Each order is at
    // most the order limit in whole lots; later calls place the rest, as Trading does.
    void reconcile_target(
        const std::string& order_id,
        const InstrumentId& instrument,
        Decimal target,
        Decimal price);

    Snapshot snapshot() const;

    const FuturesAccount& account() const noexcept
    {
        return account_;
    }

    // Number of consumed events; the next advance consumes event(cursor).
    std::size_t cursor() const noexcept
    {
        return cursor_;
    }

    std::size_t size() const noexcept
    {
        return data_->events.size();
    }

    const Event& event(std::size_t index) const
    {
        return data_->events.at(index);
    }

    const MarketBar& bar(const Event& event) const
    {
        return data_->contracts.at(event.contract).bars.at(event.bar);
    }

    const ContractBars& contract(std::size_t index) const
    {
        return data_->contracts.at(index);
    }

    // Incremented by every successful mutation. Each operation has a strong
    // exception guarantee, so an unchanged revision after a failure proves the
    // engine state is untouched.
    std::uint64_t revision() const noexcept
    {
        return revision_;
    }

    // Timestamp of the last consumed event, if any.
    std::optional<std::int64_t> timestamp_ns() const;

private:
    friend class Replay;

    struct Data
    {
        std::vector<ContractBars> contracts;
        std::vector<Event> events;
    };

    PaperExecution(
        Decimal deposit,
        std::vector<ContractBars> contracts,
        OrderLimitsConfig limits,
        std::vector<Event> events);
    void require_running() const;
    // What every contract costs and trades at on a trading day: its costs by
    // its schedule, its price increment by its changes. Within a transaction.
    void enter_day(const std::string& trading_day);
    // Whether a new day can bring other costs or price increments.
    bool changes_terms() const;
    Decimal held_quantity(const InstrumentId& instrument) const;
    RiskDecision match(
        const Event& event,
        const std::optional<Target>& target,
        Decimal& liquidity,
        std::uint64_t& sequence,
        std::size_t& leg,
        bool reduce_only);

    FuturesAccount account_;
    OrderLimits risk_;
    Decimal max_order_quantity_;
    std::shared_ptr<const Data> data_;
    std::size_t cursor_ = 0;
    std::uint64_t execution_sequence_ = 0;
    std::string last_settled_day_;
    std::uint64_t revision_ = 0;
    bool running_ = false;
    std::string cancel_day_;
    std::map<InstrumentId, std::uint32_t> daily_cancels_;
    std::optional<Decimal> submit_reference_price_;
    std::optional<Decimal> submit_bar_open_;
};

// The single event order of a portfolio replay: bar time, then contract order.
// PaperExecution, its schedule and strategy replays all consume this order.
std::vector<PaperExecution::Event> replay_order(
    const std::vector<const std::vector<MarketBar>*>& contracts);

} // namespace asterion
