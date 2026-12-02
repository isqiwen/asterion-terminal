#pragma once
#include <asterion/futures/paper_execution.hpp>
#include <asterion/futures/replay_schedule.hpp>
#include <map>
#include <optional>
#include <stop_token>
#include <string>
#include <vector>

namespace asterion {

// From `trading_day` on, a product's dominant series trades `contract`.
struct DominantRoll
{
    std::string trading_day;
    std::size_t contract;
};

// A product's dominant series: later months of it, each from a later trading
// day. The first roll stands for the days before the series begins.
struct DominantSeries
{
    const DominantRoll& on(const std::string& trading_day) const;

    std::vector<DominantRoll> rolls;
};

// A portfolio's bars replayed one timestamp at a time through a paper account,
// with a strategy's targets between them. Every engine, whatever decides the
// targets, trades by these rules:
//
// - A unit is what a strategy takes a side on: each contract that is no month
//   of a series, in contract order, then each dominant series.
// - A target is decided at a bar and executes at the open of the contract's
//   next bar (plus slippage against the order), splitting into legs of at most
//   the order limit and closing an opposite position before opening within the
//   bar's participation volume; any unfilled remainder is cancelled after the bar.
//   Simultaneous contracts finish all reductions before any opening.
// - A month of a series that is no longer dominant gives up what it holds at
//   the open of each of its bars until it holds nothing. The dominant month
//   takes over what its series wants at the open of its first bar that finds
//   the other months closed, once the account has a price of it.
// - After a trading day's bars every working order is cancelled and the day
//   is settled.
class Replay final
{
public:
    // What happens inside the replay, for its owner to record.
    class Observer
    {
    public:
        virtual ~Observer() = default;

        // Event `index` advanced with `intent` as part of its timestamp's batch.
        virtual void
        advanced(std::size_t, const std::optional<PaperExecution::Target>&, const RiskDecision&)
        {}

        // All bars at the timestamp of this final event have closed.
        virtual void marked(std::size_t) {}

        // A trading day is settled at `timestamp_ns`, its last bar's or, without
        // bars, its session's close.
        virtual void settled(
            const PaperReplaySchedule::Day&,
            std::int64_t,
            const std::optional<PaperExecution::MarginRevaluation>&)
        {}
    };

    // One bar of the last timestamp, at its month's own prices. A month that
    // is not dominant is `leading` false: it only closes what it holds.
    struct Bar
    {
        std::size_t index, contract, unit;
        bool leading;
        MarketBar bar;
    };

    // `days`: each contract's settlements. `margins`: a percentage margin to
    // revalue by after a day's settlement, by trading day.
    Replay(
        Decimal deposit,
        std::vector<ContractBars> contracts,
        const std::vector<std::vector<DaySettlement>>& days,
        std::vector<DominantSeries> series,
        OrderLimitsConfig limits,
        std::map<std::string, Decimal> margins = {});

    std::size_t units() const noexcept
    {
        return units_;
    }

    // The unit a contract belongs to.
    std::size_t unit(std::size_t contract) const
    {
        return unit_.at(contract);
    }

    // For a contract, the series it is a month of, if any.
    std::optional<std::size_t> series(std::size_t contract) const;

    // Whether every trading day is settled.
    bool finished() const noexcept
    {
        return day_ == schedule_.days();
    }

    // The trading day being replayed.
    const PaperReplaySchedule::Day& day() const
    {
        return schedule_.day(day_);
    }

    // Whether every bar of the trading day is replayed.
    bool day_done() const;

    // Timestamp of the next bar in the current trading day.
    std::int64_t next_timestamp_ns() const;

    // Seeds an existing position lot on `contract` before live execution begins.
    void seed_position(
        std::size_t contract,
        Side side,
        Decimal quantity,
        Decimal price,
        bool today = false);

    // Replays the bars of the day's next timestamp. Throws when `stop` is requested.
    const std::vector<Bar>& next(Observer& observer, std::stop_token stop = {});

    // What the account wants of a unit from now on: lots, positive long and
    // negative short; none withdraws its targets and preserves its positions.
    void want(std::size_t unit, std::optional<Decimal> lots);

    void weights(
        const std::map<std::size_t, Decimal>& weights,
        Decimal gross,
        Decimal net,
        Decimal margin_limit,
        Decimal min_rebalance);

    // A closed market receives the latest decision at its next opening.
    void decide();

    // Settles the trading day once its bars are replayed.
    void settle(Observer& observer);

    // A contract's last bar, once it has had one.
    const std::optional<Bar>& last(std::size_t contract) const
    {
        return last_.at(contract);
    }

    const PaperExecution& execution() const noexcept
    {
        return execution_;
    }

private:
    struct WeightBatch
    {
        Decimal equity, gross, scale, margin_left, min_rebalance;
        bool margin_limited;
        std::map<std::size_t, Decimal> pending;
    };

    struct Prepared
    {
        std::vector<ContractBars> contracts;
        std::vector<PaperExecution::Event> events;
    };

    static Prepared prepare(std::vector<ContractBars> contracts);

    Replay(
        Decimal deposit,
        Prepared prepared,
        const std::vector<std::vector<DaySettlement>>& days,
        std::vector<DominantSeries> series,
        OrderLimitsConfig limits,
        std::map<std::string, Decimal> margins);
    void size_weights(
        const std::vector<std::pair<std::size_t, Decimal>>& prices,
        const std::string& trading_day);
    bool leading(std::size_t contract, const std::string& trading_day) const;
    std::optional<Decimal> target(std::size_t contract) const;
    Decimal held(std::size_t contract) const;
    bool holds(std::size_t contract) const;
    std::vector<std::size_t> series_;
    std::vector<std::size_t> unit_;
    std::size_t units_ = 0;
    std::vector<DominantSeries> rolls_;
    PaperReplaySchedule schedule_;
    PaperExecution execution_;
    std::map<std::string, Decimal> margins_;
    std::vector<std::optional<Decimal>> wanted_;
    std::vector<std::optional<PaperExecution::Target>> pending_;
    std::vector<std::optional<Bar>> last_;
    std::vector<bool> took_over_;
    std::optional<WeightBatch> weights_;
    std::vector<Bar> bars_;
    std::size_t day_ = 0, index_ = 0;
    std::int64_t settled_at_ = 0;
};

} // namespace asterion
