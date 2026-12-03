#include <gtest/gtest.h>
#include <asterion/futures/order_limits.hpp>
#include <asterion/futures/replay.hpp>
#include <asterion/futures/trading_days.hpp>
#include <array>

using namespace asterion;

namespace {

Decimal d(const char* text)
{
    return Decimal::parse(text);
}

const std::vector<std::string> days{"2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08"};

// A contract whose day i closes at closes[i], trading 10 either side of it.
ContractBars
contract(const std::string& symbol, const std::vector<int>& closes, std::size_t from = 0)
{
    ContractBars item;
    item.terms.instrument = {{"SHFE", symbol}, "CNY", d("1"), d("1"), d("10")};
    item.terms.costs = {d("0"), d("3"), d("3"), d("3"), d("0.1"), d("0"), d("0"), d("0")};
    item.cost_schedule = {{days.front(), "test", item.terms.costs}};
    for (std::size_t i = 0; i < closes.size(); ++i) {
        const auto close = Decimal::parse(std::to_string(closes[i]));
        item.bars.push_back(
            {days[from + i],
                trading_day_close_ns(days[from + i]),
                close,
                close + d("10"),
                close - d("10"),
                close,
                d("1000")});
    }
    return item;
}

std::vector<DaySettlement> settled(const ContractBars& item)
{
    std::vector<DaySettlement> result;
    for (const auto& bar : item.bars)
        result.push_back({bar.trading_day, bar.close});
    return result;
}

OrderLimitsConfig limits(const char* order = "10", const char* gross = "10")
{
    return {d(order), d(gross), 10, d(gross)};
}

// What a replay reported, in order.
struct Seen final : Replay::Observer
{
    void advanced(
        std::size_t index,
        const std::optional<PaperExecution::Target>& intent,
        const RiskDecision& decision) override
    {
        events.push_back(
            "advanced " + std::to_string(index) + (intent ? " " + intent->order_id : ""));
        decisions.push_back(decision);
    }

    void marked(std::size_t index) override
    {
        events.push_back("marked " + std::to_string(index));
    }

    void settled(
        const PaperReplaySchedule::Day& day,
        std::int64_t at,
        const std::optional<PaperExecution::MarginRevaluation>&) override
    {
        events.push_back("settled " + day.trading_day);
        settled_at.push_back(at);
    }

    std::vector<std::string> events;
    std::vector<RiskDecision> decisions;
    std::vector<std::int64_t> settled_at;
};

// Replays every day, wanting `lots` of unit 0 after each timestamp.
void run(Replay& replay, Seen& seen, std::optional<Decimal> lots)
{
    while (!replay.finished()) {
        while (!replay.day_done()) {
            replay.next(seen);
            replay.want(0, lots);
            replay.decide();
        }
        replay.settle(seen);
    }
}

} // namespace

TEST(Replay, ATargetFillsOnTheNextBarAtItsOpenPlusSlippage)
{
    auto item = contract("rb2605", {100, 110, 120, 115});
    item.slippage_ticks = 1;
    Replay replay(d("1000000"), {item}, {settled(item)}, {}, limits());
    Seen seen;
    run(replay, seen, d("1"));
    const auto& account = replay.execution().account();
    ASSERT_EQ(account.fills().size(), 1U);
    // Decided after the first bar (100); executes at the second bar's open (110) + 1 tick slippage.
    EXPECT_EQ(account.fills()[0].execution.order_id, "strategy.0");
    EXPECT_EQ(account.fills()[0].execution.price, d("111"));
    EXPECT_EQ(account.realized(), d("40"));
    EXPECT_EQ(
        seen.events,
        (std::vector<std::string>{
            "advanced 0",
            "marked 0",
            "settled 2026-01-05",
            "advanced 1 strategy.0",
            "marked 1",
            "settled 2026-01-06",
            "advanced 2 strategy.1",
            "marked 2",
            "settled 2026-01-07",
            "advanced 3 strategy.2",
            "marked 3",
            "settled 2026-01-08"
        }));
}

TEST(Replay, SimultaneousOpensTradeBeforeThePortfolioIsMarkedAtTheClose)
{
    auto first = contract("rb2605", {100, 95});
    first.bars[1].open = d("100");
    const auto second = contract("cu2605", {100, 100});
    Replay replay(d("210"), {first, second}, {settled(first), settled(second)}, {}, limits());
    Seen seen;
    replay.next(seen);
    replay.want(0, d("1"));
    replay.want(1, d("1"));
    replay.decide();
    replay.settle(seen);
    seen.events.clear();
    replay.next(seen);
    EXPECT_EQ(replay.execution().account().fills().size(), 2U);
    EXPECT_EQ(
        seen.events,
        (std::vector<std::string>{"advanced 2 strategy.0", "advanced 3 strategy.1", "marked 3"}));
}

TEST(Replay, SimultaneousTargetsCloseBeforeOpeningRegardlessOfContractOrder)
{
    for (const bool reverse : {false, true}) {
        for (const bool flip : {false, true}) {
            for (const bool limited_funds : {false, true}) {
                SCOPED_TRACE(
                    ::testing::Message() << reverse << ", " << flip << ", " << limited_funds);
                const auto first = contract(reverse ? "cu2605" : "rb2605", {100, 100, 100});
                const auto second = contract(reverse ? "rb2605" : "cu2605", {100, 100, 100});
                Replay replay(
                    d(limited_funds ? "225" : "1000000"),
                    {first, second},
                    {settled(first), settled(second)},
                    {},
                    limits("2", limited_funds ? "10" : "2"));
                Seen seen;
                const std::size_t opening = reverse ? 1 : 0, closing = 1 - opening;
                replay.next(seen);
                replay.want(opening, d(flip ? "1" : "0"));
                replay.want(closing, d(flip ? "1" : "2"));
                replay.decide();
                replay.settle(seen);
                replay.next(seen);
                replay.want(opening, d(flip ? "-2" : "2"));
                replay.want(closing, d("0"));
                replay.decide();
                replay.settle(seen);
                seen.decisions.clear();
                replay.next(seen);
                const auto& account = replay.execution().account();
                ASSERT_EQ(account.positions().size(), 1U);
                EXPECT_EQ(account.positions()[0].instrument.symbol, "rb2605");
                EXPECT_EQ(account.positions()[0].side, flip ? Side::sell : Side::buy);
                EXPECT_EQ(account.positions()[0].quantity, d("2"));
                for (const auto& decision : seen.decisions)
                    EXPECT_TRUE(decision.allowed());
            }
        }
    }
}

TEST(Replay, SimultaneousOpeningsWaitForUnfilledReductions)
{
    const auto first = contract("rb2605", {100, 100, 100, 100});
    auto second = contract("cu2605", {100, 100, 100, 100});
    second.bars[2].volume = d("10");
    Replay replay(
        d("1000000"),
        {first, second},
        {settled(first), settled(second)},
        {},
        limits("1", "3"));
    Seen seen;
    replay.next(seen);
    replay.want(0, d("1"));
    replay.want(1, d("2"));
    replay.decide();
    replay.settle(seen);
    replay.next(seen);
    replay.want(0, d("-1"));
    replay.want(1, d("0"));
    replay.decide();
    replay.settle(seen);
    replay.next(seen);
    const auto& account = replay.execution().account();
    ASSERT_EQ(account.positions().size(), 1U);
    EXPECT_EQ(account.positions()[0].instrument.symbol, "cu2605");
    EXPECT_EQ(account.positions()[0].quantity, d("1"));
    replay.decide();
    replay.settle(seen);
    replay.next(seen);
    ASSERT_EQ(account.positions().size(), 1U);
    EXPECT_EQ(account.positions()[0].instrument.symbol, "rb2605");
    EXPECT_EQ(account.positions()[0].side, Side::sell);
    EXPECT_EQ(account.positions()[0].quantity, d("1"));
}

TEST(Replay, NightTargetsReplaceTheWaitingDayLegAndOpenOnlyAfterItsReduction)
{
    auto night = contract("rb2605", {100, 110, 120});
    auto morning = contract("cu2605", {200, 210});
    for (auto& bar : night.bars)
        bar.trading_day = days[0];
    for (auto& bar : morning.bars)
        bar.trading_day = days[0];
    morning.bars[0].timestamp_ns = night.bars[0].timestamp_ns - 1;
    morning.bars[1].timestamp_ns = night.bars[1].timestamp_ns + 1;
    Replay replay(
        d("100000"),
        {night, morning},
        {{{days[0], d("120")}}, {{days[0], d("210")}}},
        {},
        limits());
    Seen seen;
    replay.seed_position(1, Side::buy, d("2"), d("200"));
    replay.next(seen);
    replay.want(1, d("2"));
    replay.decide();
    replay.next(seen);
    replay.want(0, d("1"));
    replay.want(1, d("-1"));
    replay.decide();
    replay.next(seen);
    const auto& fills = replay.execution().account().fills();
    EXPECT_TRUE(fills.empty());
    replay.want(1, d("0"));
    replay.decide();
    replay.next(seen);
    ASSERT_EQ(fills.size(), 1U);
    EXPECT_EQ(fills[0].execution.quantity, d("2"));
    EXPECT_EQ(fills[0].execution.price, d("210"));
    replay.decide();
    replay.next(seen);
    ASSERT_EQ(fills.size(), 2U);
    EXPECT_EQ(fills[1].execution.price, d("120"));
}

TEST(Replay, AnUnquotedWeightIsReplacedAndSizedAtItsFirstAvailableOpen)
{
    auto night = contract("rb2605", {100, 100});
    auto morning = contract("cu2605", {100});
    night.bars[1].trading_day = days[0];
    morning.bars[0].timestamp_ns = night.bars[1].timestamp_ns + 1;
    morning.bars[0].open = morning.bars[0].high = d("200");
    Replay replay(
        d("10000"),
        {night, morning},
        {{{days[0], d("100")}}, {{days[0], d("100")}}},
        {},
        limits());
    Seen seen;
    replay.next(seen);
    replay.weights({{0, {}}, {1, d("0.8")}}, d("1"), d("1"), {}, {});
    replay.decide();
    replay.next(seen);
    replay.weights({{0, {}}, {1, d("0.4")}}, d("1"), d("1"), {}, {});
    replay.decide();
    replay.next(seen);
    const auto& fills = replay.execution().account().fills();
    ASSERT_EQ(fills.size(), 1U);
    EXPECT_EQ(fills[0].execution.quantity, d("2"));
    EXPECT_EQ(fills[0].execution.price, d("200"));
}

TEST(Replay, WhatABarDoesNotFillExpiresAfterIt)
{
    // The second bar has zero volume: the order placed for it cannot fill and expires.
    auto item = contract("rb2605", {100, 130, 140});
    item.bars[1].volume = d("0");
    Replay replay(d("1000000"), {item}, {settled(item)}, {}, limits());
    Seen seen;
    replay.next(seen);
    replay.want(0, d("1"));
    replay.decide();
    replay.settle(seen);
    replay.next(seen);
    // Nothing is wanted any more: the standing target is not placed again.
    replay.want(0, std::nullopt);
    replay.decide();
    replay.settle(seen);
    replay.next(seen);
    replay.settle(seen);
    const auto& account = replay.execution().account();
    EXPECT_TRUE(account.fills().empty());
    ASSERT_EQ(account.orders().size(), 1U);
    EXPECT_EQ(account.orders()[0].order.state(), OrderState::cancelled);
    EXPECT_TRUE(replay.finished());
}

TEST(Replay, NothingIsPlacedWithoutADecision)
{
    const auto item = contract("rb2605", {100, 110, 120, 115});
    Replay replay(d("1000000"), {item}, {settled(item)}, {}, limits());
    Seen seen;
    while (!replay.finished()) {
        while (!replay.day_done()) {
            replay.next(seen);
            replay.want(0, d("1"));
        }
        replay.settle(seen);
    }
    EXPECT_TRUE(replay.execution().account().orders().empty());
}

TEST(Replay, ATargetAboveTheOrderLimitFillsInLegsAndReversesInOneBar)
{
    const auto item = contract("rb2605", {100, 110, 120, 115});
    Replay replay(d("1000000"), {item}, {settled(item)}, {}, limits("5", "20"));
    Seen seen;
    // Day 0: ask for +20 lots (4 legs of 5).
    replay.next(seen);
    replay.want(0, d("20"));
    replay.decide();
    replay.settle(seen);
    // Day 1: all 4 legs fill in the same bar; then reverse to -5 lots.
    replay.next(seen);
    const auto& account = replay.execution().account();
    ASSERT_EQ(account.fills().size(), 4U);
    for (std::size_t i = 0; i < 4; ++i) {
        EXPECT_EQ(account.fills()[i].execution.quantity, d("5"));
        EXPECT_EQ(account.fills()[i].execution.price, item.bars[1].open);
    }
    replay.want(0, d("-5"));
    replay.decide();
    replay.settle(seen);
    // Day 2: closes +20 in 4 legs of 5 and opens -5 in 1 leg within the same bar.
    replay.next(seen);
    ASSERT_EQ(account.fills().size(), 9U);
    ASSERT_EQ(account.positions().size(), 1U);
    EXPECT_EQ(account.positions()[0].side, Side::sell);
    EXPECT_EQ(account.positions()[0].quantity, d("5"));
}

TEST(Replay, WithdrawingATargetCancelsItsPendingLegAndKeepsItsPosition)
{
    auto item = contract("rb2605", {100, 100, 100, 100});
    item.bars[1].volume = d("10"); // participation cap = 1 lot on bar 1
    Replay replay(d("1000000"), {item}, {settled(item)}, {}, limits("1"));
    Seen seen;
    replay.next(seen);
    replay.want(0, d("3"));
    replay.decide();
    replay.settle(seen);
    replay.next(seen);
    replay.decide();
    replay.want(0, std::nullopt);
    replay.settle(seen);
    replay.next(seen);
    const auto& account = replay.execution().account();
    ASSERT_EQ(account.fills().size(), 1U);
    EXPECT_EQ(account.fills()[0].execution.quantity, d("1"));
    ASSERT_EQ(account.positions().size(), 1U);
    replay.want(0, d("0"));
    replay.decide();
    replay.settle(seen);
    replay.next(seen);
    replay.settle(seen);
    EXPECT_EQ(account.fills().size(), 2U);
    EXPECT_TRUE(account.positions().empty());
}

TEST(Replay, RiskRejectionsAreReportedAndPlaceNothing)
{
    const auto item = contract("rb2605", {100, 110, 120, 115});
    Replay replay(d("1000000"), {item}, {settled(item)}, {}, limits("5", "2"));
    Seen seen;
    run(replay, seen, d("5"));
    EXPECT_TRUE(replay.execution().account().orders().empty());
    ASSERT_EQ(seen.decisions.size(), 4U);
    EXPECT_TRUE(seen.decisions[0].allowed());
    EXPECT_EQ(seen.decisions[1].reason, RiskReason::gross_quantity);
}

TEST(Replay, ADayWithoutBarsIsSettledAtItsClose)
{
    // The contract has no bar on the third day but settles on it.
    auto item = contract("rb2605", {100, 110, 120, 115});
    auto days_settled = settled(item);
    item.bars.erase(item.bars.begin() + 2);
    Replay replay(d("1000000"), {item}, {days_settled}, {}, limits());
    Seen seen;
    run(replay, seen, d("1"));
    ASSERT_EQ(seen.settled_at.size(), 4U);
    EXPECT_EQ(seen.settled_at[1], trading_day_close_ns(days[1]));
    EXPECT_EQ(seen.settled_at[2], trading_day_close_ns(days[2]));
}

TEST(Replay, ADominantSeriesRollsAtTheOpenAndShowsEachMonthsOwnPrices)
{
    // 2605 is dominant on the first two days, 2610 from the third; 2610 joins a
    // day early (with its own cost schedule starting on days[1]) and 2605 stays
    // for its bar on the roll day.
    const auto left = contract("rb2605", {100, 110, 120});
    auto right = contract("rb2610", {125, 136, 148}, 1);
    right.cost_schedule = {{days[1], "test", right.terms.costs}};
    DominantSeries series{{{days[0], 0}, {days[2], 1}}};
    Replay replay(d("1000000"), {left, right}, {settled(left), settled(right)}, {series}, limits());
    ASSERT_EQ(replay.units(), 1U);
    EXPECT_EQ(replay.unit(0), 0U);
    EXPECT_EQ(replay.unit(1), 0U);
    EXPECT_EQ(replay.series(1), std::optional<std::size_t>{0});
    Seen seen;
    std::vector<std::pair<std::string, Decimal>> leading;
    bool decided = false;
    while (!replay.finished()) {
        while (!replay.day_done()) {
            for (const auto& bar : replay.next(seen))
                if (bar.leading)
                    leading.emplace_back(bar.bar.trading_day, bar.bar.close);
            if (!decided) {
                replay.want(0, d("1"));
                replay.decide();
                decided = true;
            }
        }
        replay.settle(seen);
    }
    // Adjusting earlier months is the strategy context's, not the replay's.
    EXPECT_EQ(leading.front(), std::make_pair(days[0], d("100")));
    EXPECT_EQ(leading.back(), std::make_pair(days[3], d("148")));
    const auto& account = replay.execution().account();
    std::vector<std::string> fills;
    for (const auto& fill : account.fills())
        fills.push_back(fill.execution.order_id + "@" + fill.execution.price.str());
    // Bought 2605 at 110 (open of days[1]); on the roll day 2605 closes at its
    // open of 120 and 2610 takes the series' lot at its open of 136 even without
    // a new strategy decision on the roll day.
    ASSERT_GE(fills.size(), 2U);
    EXPECT_EQ(fills[0], "strategy.0@110");
    std::vector<std::string> rolls;
    for (const auto& fill : fills)
        if (fill.starts_with("roll."))
            rolls.push_back(fill.substr(fill.find('@')));
    EXPECT_EQ(rolls, (std::vector<std::string>{"@120", "@136"}));
    for (const auto& lot : account.positions())
        EXPECT_EQ(lot.instrument.symbol, "rb2610");
}

TEST(Replay, ADominantSeriesRollsWhenTheNewMonthIsListedFirst)
{
    const auto old_month = contract("rb2605", {100, 100, 100});
    const auto new_month = contract("rb2610", {100, 100, 100});
    DominantSeries series{{{days[0], 1}, {days[2], 0}}};
    Replay replay(
        d("1000000"),
        {new_month, old_month},
        {settled(new_month), settled(old_month)},
        {series},
        limits("1", "1"));
    Seen seen;
    run(replay, seen, d("1"));
    const auto& account = replay.execution().account();
    ASSERT_EQ(account.fills().size(), 3U);
    ASSERT_EQ(account.positions().size(), 1U);
    EXPECT_EQ(account.positions()[0].instrument.symbol, "rb2610");
    EXPECT_EQ(account.positions()[0].quantity, d("1"));
}

TEST(Replay, ADayIsReplayedAndSettledInOrder)
{
    const auto item = contract("rb2605", {100, 110});
    Replay replay(d("1000000"), {item}, {settled(item)}, {}, limits());
    Seen seen;
    EXPECT_THROW(replay.settle(seen), std::logic_error);
    replay.next(seen);
    EXPECT_THROW(replay.next(seen), std::logic_error);
    replay.settle(seen);
    std::stop_source stop;
    stop.request_stop();
    EXPECT_THROW(replay.next(seen, stop.get_token()), std::runtime_error);
}

TEST(Replay, IntradayFloatingGainDoesNotInflateMarginOrCancelOpenOrders)
{
    // Deposit 1,000; 1 lot at 900 with multiplier 10 and 10% margin takes 900 margin,
    // leaving 100 available before settlement. A rally to 1,200 intraday leaves
    // margin at 900 (basis price) until daily settlement credits the +3,000 P&L.
    auto item = contract("rb2605", {900, 900, 1200});
    item.terms.costs = {d("0"), d("0"), d("0"), d("0"), d("0.1"), d("0"), d("0"), d("0")};
    item.cost_schedule = {{days.front(), "test", item.terms.costs}};
    Replay replay(d("1000"), {item}, {settled(item)}, {}, limits());
    Seen seen;
    replay.next(seen);
    replay.want(0, d("1"));
    replay.decide();
    replay.settle(seen);
    replay.next(seen);
    const auto& account = replay.execution().account();
    ASSERT_EQ(account.positions().size(), 1U);
    EXPECT_EQ(account.margin(), d("900"));
    EXPECT_EQ(account.available(), d("100"));
    replay.settle(seen);
    // Day 2: price jumps to 1200 intraday; before settlement, margin stays 900 and available stays 100.
    replay.next(seen);
    EXPECT_EQ(account.margin(), d("900"));
    EXPECT_EQ(account.available(), d("100"));
    replay.settle(seen);
    // After settlement at 1200: balance is 4000, margin revalues to 1200, available is 2800.
    EXPECT_EQ(account.balance(), d("4000"));
    EXPECT_EQ(account.margin(), d("1200"));
    EXPECT_EQ(account.available(), d("2800"));
}

TEST(Replay, AsymmetricMarginsAndLazyCloseTodayFeeValidation)
{
    auto item = contract("rb2605", {100, 100, 100});
    const auto settlements = settled(item);
    item.terms.costs =
        {d("0"), d("3"), d("0"), d("3"), d("0.1"), d("0"), d("0"), d("0"), d("0.15"), false};
    item.cost_schedule = {{days.front(), "test", item.terms.costs}};
    // Add a second intraday bar on Day 1 to test closing today's position when close-today fee is missing.
    item.bars[1].timestamp_ns -= 60'000'000'000LL;
    item.bars.insert(
        item.bars.begin() + 2,
        {days[1],
            item.bars[1].timestamp_ns + 60'000'000'000LL,
            d("100"),
            d("110"),
            d("90"),
            d("100"),
            d("1000")});
    Replay replay(d("10000"), {item}, {settlements}, {}, limits());
    Seen seen;
    replay.next(seen);
    replay.want(0, d("-1"));
    replay.decide();
    replay.settle(seen);
    // Day 1 morning: short 1 lot at 100 (multiplier 10) uses short_margin_rate 0.15 -> margin 150.
    replay.next(seen);
    EXPECT_EQ(replay.execution().account().margin(), d("150"));
    // Attempting to close today's short on Day 1 afternoon fails because close-today fee is missing.
    replay.want(0, d("0"));
    replay.decide();
    EXPECT_THROW(replay.next(seen), std::invalid_argument);
}

TEST(Replay, APlainCloseCoveredByYesterdayLotsNeedsNoCloseTodayFee)
{
    // DCE closes yesterday's lots first: without close-today fees a close they cover still works.
    const Instrument spec{{"DCE", "m2609"}, "CNY", d("1"), d("1"), d("10")};
    const FuturesCosts
        costs{d("0"), d("3"), d("0"), d("3"), d("0.1"), d("0"), d("0"), d("0"), d("0.1"), false};
    FuturesAccount account(d("100000"), {{spec, costs}});
    account.mark(spec.id, d("100"));
    account.submit({"old", spec.id, Side::buy, d("2"), d("100")}, Offset::open);
    account.fill({"fill.old", "old", d("2"), d("100")});
    account.settle({d("100")});
    account.submit({"new", spec.id, Side::buy, d("1"), d("100")}, Offset::open);
    account.fill({"fill.new", "new", d("1"), d("100")});
    EXPECT_NO_THROW(
        account.submit({"close", spec.id, Side::sell, d("2"), d("100")}, Offset::close));
    EXPECT_NO_THROW(account.fill({"fill.close", "close", d("2"), d("100")}));
    // Only today's lot is left: closing it does need the missing fee.
    EXPECT_THROW(
        account.submit({"rest", spec.id, Side::sell, d("1"), d("100")}, Offset::close),
        std::invalid_argument);
}

TEST(Replay, LimitUpLockedBarBlocksBuysWhileAllowingSellsAndClampingSlippage)
{
    auto item = contract("rb2605", {100, 107, 107, 114});
    item.slippage_ticks = 1;
    // Day 1: locked limit-up (open=high=low=close=107).
    item.bars[1].open = item.bars[1].high = item.bars[1].low = item.bars[1].close = d("107");
    // Day 2: opens at upper limit 107 but breaks open intraday down to 105.
    item.bars[2].open = item.bars[2].high = d("107");
    item.bars[2].low = d("105");
    item.bars[2].close = d("106");
    // Day 3: locked limit-up again at 114; selling to close must still fill.
    item.bars[3].open = item.bars[3].high = item.bars[3].low = item.bars[3].close = d("114");
    item.price_limits =
        {{days[1], d("93"), d("107")}, {days[2], d("99"), d("107")}, {days[3], d("100"), d("114")}};

    Replay replay(d("1000000"), {item}, {settled(item)}, {}, limits());
    Seen seen;
    // Day 0: want +1.
    replay.next(seen);
    replay.want(0, d("1"));
    replay.decide();
    replay.settle(seen);
    // Day 1: limit-up locked -> buy order expires cancelled with 0 fills.
    replay.next(seen);
    const auto& account = replay.execution().account();
    EXPECT_TRUE(account.fills().empty());
    ASSERT_EQ(account.orders().size(), 1U);
    EXPECT_EQ(account.orders()[0].order.state(), OrderState::cancelled);
    replay.decide();
    replay.settle(seen);
    // Day 2: board breaks open (low=105 < upper_limit=107) -> buy fills, clamped to upper_limit 107.
    replay.next(seen);
    ASSERT_EQ(account.fills().size(), 1U);
    EXPECT_EQ(account.fills()[0].execution.price, d("107"));
    replay.want(0, d("0"));
    replay.decide();
    replay.settle(seen);
    // Day 3: limit-up locked at 114 -> sell-to-close fills at 114 - 1 tick slippage = 113.
    replay.next(seen);
    replay.settle(seen);
    ASSERT_EQ(account.fills().size(), 2U);
    EXPECT_EQ(account.fills()[1].execution.price, d("113"));
    EXPECT_TRUE(account.positions().empty());
}

TEST(Replay, LimitDownLockedBarDefersRollCloseUntilBoardOpensAndClampsSellSlippage)
{
    auto left = contract("rb2605", {100, 100, 93, 90});
    left.slippage_ticks = 1;
    // Day 2 (roll day): old month locked limit-down at 93.
    left.bars[2].open = left.bars[2].high = left.bars[2].low = left.bars[2].close = d("93");
    // Day 3: opens at lower limit 90, trades up to 91 (breaks open); sell fills clamped to 90.
    left.bars[3].open = left.bars[3].low = left.bars[3].close = d("90");
    left.bars[3].high = d("91");
    left.price_limits = {{days[2], d("93"), d("107")}, {days[3], d("90"), d("100")}};

    auto right = contract("rb2610", {120, 125, 130}, 1);
    right.cost_schedule = {{days[1], "test", right.terms.costs}};
    DominantSeries series{{{days[0], 0}, {days[2], 1}}};

    Replay replay(d("1000000"), {left, right}, {settled(left), settled(right)}, {series}, limits());
    Seen seen;
    // Day 0: want +1.
    replay.next(seen);
    replay.want(0, d("1"));
    replay.decide();
    replay.settle(seen);
    // Day 1: opens +1 on rb2605 at 100 + 1 slippage = 101.
    replay.next(seen);
    replay.settle(seen);
    const auto& account = replay.execution().account();
    ASSERT_EQ(account.fills().size(), 1U);
    EXPECT_EQ(account.fills()[0].execution.price, d("101"));
    // Day 2 (roll day): rb2605 locked limit-down -> cannot sell to close; rb2610 waits.
    replay.next(seen);
    replay.settle(seen);
    EXPECT_EQ(account.fills().size(), 1U);
    ASSERT_EQ(account.positions().size(), 1U);
    EXPECT_EQ(account.positions()[0].instrument.symbol, "rb2605");
    // Day 3: rb2605 breaks open -> sells at lower limit 90 (clamped), then rb2610 opens +1 at 130.
    replay.next(seen);
    replay.settle(seen);
    ASSERT_EQ(account.fills().size(), 3U);
    EXPECT_EQ(account.fills()[1].execution.price, d("90"));
    EXPECT_EQ(account.fills()[2].execution.price, d("130"));
    ASSERT_EQ(account.positions().size(), 1U);
    EXPECT_EQ(account.positions()[0].instrument.symbol, "rb2610");
}

TEST(PaperExecution, LimitLockedBarsDeferRestingOrdersAndRejectInvalidPriceLimits)
{
    auto item = contract("rb2605", {100});
    const auto t0 = item.bars[0].timestamp_ns - 240'000'000'000LL;
    item.bars = {
        {days[0], t0, d("100"), d("101"), d("99"), d("100"), d("1000")},
        // Bar 1: locked limit-up (low >= upper_limit 107).
        {days[0], t0 + 60'000'000'000LL, d("107"), d("107"), d("107"), d("107"), d("1000")},
        // Bar 2: locked limit-down (high <= lower_limit 93) — buy fills at 93, sell cannot.
        {days[0], t0 + 120'000'000'000LL, d("93"), d("93"), d("93"), d("93"), d("1000")},
        // Bar 3: still locked limit-down -> resting sell still stays working.
        {days[0], t0 + 180'000'000'000LL, d("93"), d("93"), d("93"), d("93"), d("1000")},
        // Bar 4: breaks open above lower limit (high 94 > 93) -> resting sell fills at 94.
        {days[0], t0 + 240'000'000'000LL, d("94"), d("94"), d("93"), d("94"), d("1000")}
    };
    item.price_limits = {{days[0], d("93"), d("107")}};

    PaperExecution engine(d("1000000"), {item}, limits());
    engine.start();
    engine.advance();
    const InstrumentId id{"SHFE", "rb2605"};
    engine.submit({"buy.resting", id, Side::buy, d("1"), d("107")}, Offset::open);
    // Bar 1 is limit-up locked: resting buy stays working instead of filling.
    engine.advance();
    EXPECT_TRUE(engine.account().fills().empty());
    EXPECT_EQ(engine.account().working_orders().size(), 1U);
    // Bar 2 is limit-down locked at 93: resting buy fills at 93.
    engine.advance();
    ASSERT_EQ(engine.account().fills().size(), 1U);
    EXPECT_EQ(engine.account().fills()[0].execution.price, d("93"));
    // Place a resting sell close at 93; Bar 3 is still limit-down locked so it stays working.
    engine.submit({"sell.resting", id, Side::sell, d("1"), d("93")}, Offset::close_today);
    engine.advance();
    EXPECT_EQ(engine.account().fills().size(), 1U);
    EXPECT_EQ(engine.account().working_orders().size(), 1U);
    // Bar 4 breaks open above lower limit: resting sell fills at 94.
    engine.advance();
    ASSERT_EQ(engine.account().fills().size(), 2U);
    EXPECT_EQ(engine.account().fills()[1].execution.price, d("94"));
    EXPECT_TRUE(engine.account().positions().empty());

    // Invalid daily price limits are rejected on construction.
    auto bad_order = item;
    bad_order.price_limits = {{days[1], d("95"), d("115")}, {days[0], d("93"), d("107")}};
    EXPECT_THROW(PaperExecution(d("1000000"), {bad_order}, limits()), std::invalid_argument);

    auto inverted = item;
    inverted.price_limits = {{days[0], d("108"), d("107")}};
    EXPECT_THROW(PaperExecution(d("1000000"), {inverted}, limits()), std::invalid_argument);

    auto unaligned = item;
    unaligned.price_limits = {{days[0], d("93.5"), d("107")}};
    EXPECT_THROW(PaperExecution(d("1000000"), {unaligned}, limits()), std::invalid_argument);
}

TEST(Replay, ThinTradedBarAllowsSingleLotReductionInsteadOfDeadlockingRollAndPortfolio)
{
    auto old_month = contract("rb2605", {100, 100, 100});
    auto new_month = contract("rb2610", {102, 102, 102});
    auto other = contract("cu2605", {200, 200, 200});
    // Outgoing month trades only 3 lots (< 10) on roll day: 1 lot still closes so the roll
    // and unrelated portfolio openings do not deadlock forever at floor(3 * 0.1) == 0.
    old_month.bars[2].volume = d("3");
    const DominantSeries series{{{days[0], 0}, {days[2], 1}}};

    Replay replay(
        d("1000000"),
        {old_month, new_month, other},
        {settled(old_month), settled(new_month), settled(other)},
        {series},
        limits("5", "10"));
    Seen seen;
    // Unit 0 is standalone `cu2605`; unit 1 is dominant series `{rb2605, rb2610}`.
    replay.next(seen);
    replay.want(1, d("1"));
    replay.decide();
    replay.settle(seen);

    replay.next(seen);
    replay.want(1, d("1"));
    replay.want(0, d("2"));
    replay.decide();
    replay.settle(seen);

    // Day 2: old_month closes 1 lot on its 3-lot bar, new_month takes over +1, and cu2605 opens +2.
    replay.next(seen);
    replay.settle(seen);
    const auto& positions = replay.execution().account().positions();
    ASSERT_EQ(positions.size(), 2U);
    EXPECT_EQ(positions[0].instrument.symbol, "rb2610");
    EXPECT_EQ(positions[0].quantity, d("1"));
    EXPECT_EQ(positions[1].instrument.symbol, "cu2605");
    EXPECT_EQ(positions[1].quantity, d("2"));
}

TEST(Replay, CrudeDeliveryCutoffRejectsAnIncreaseAndAllowsTheHeldLotToClose)
{
    auto crude = contract("INE/sc/2026-03", {100, 100, 100, 100});
    crude.terms.instrument.id.venue = "INE";
    const std::array session_days{"2026-02-05", "2026-02-06", "2026-02-09", "2026-02-10"};
    for (std::size_t i = 0; i < crude.bars.size(); ++i) {
        crude.bars[i].trading_day = session_days[i];
        crude.bars[i].timestamp_ns = trading_day_close_ns(session_days[i]);
    }
    Replay replay(d("1000000"), {crude}, {settled(crude)}, {}, limits());
    Seen seen;
    for (auto target : {"1", "2", "0"}) {
        replay.next(seen);
        replay.want(0, d(target));
        replay.decide();
        replay.settle(seen);
    }
    EXPECT_EQ(seen.decisions.back().reason, RiskReason::delivery_month);
    replay.next(seen);
    EXPECT_TRUE(seen.decisions.back().allowed());
    EXPECT_EQ(replay.execution().account().fills().size(), 2U);
    EXPECT_TRUE(replay.execution().account().positions().empty());
}

TEST(Replay, DeliveryMonthDailyCancelsAndGapPriceDeviationEnforceLiveParity)
{
    // 1) Natural-person delivery-month open ban blocks SHFE/rb2601 on 2026-01-05 while allowing cash-settled INE/ec2601.
    auto physical = contract("rb2601", {100, 102});
    auto cash_settled = contract("ec2601", {100, 102});
    cash_settled.terms.instrument.id.venue = "INE";
    {
        Replay replay(
            d("1000000"),
            {physical, cash_settled},
            {settled(physical), settled(cash_settled)},
            {},
            limits());
        Seen seen;
        replay.next(seen);
        replay.want(0, d("1"));
        replay.want(1, d("1"));
        replay.decide();
        replay.settle(seen);
        seen.decisions.clear();
        replay.next(seen);
        ASSERT_EQ(seen.decisions.size(), 2U);
        EXPECT_EQ(seen.decisions[0].reason, RiskReason::delivery_month);
        EXPECT_TRUE(seen.decisions[1].allowed());
        ASSERT_EQ(replay.execution().account().positions().size(), 1U);
        EXPECT_EQ(replay.execution().account().positions()[0].instrument.symbol, "ec2601");
    }

    // 2) Daily cancel limit blocks repeated intraday openings after an unfilled bar cancel and resets next day.
    {
        auto intraday = contract("rb2605", {100});
        const auto t0 = intraday.bars[0].timestamp_ns - 180'000'000'000LL;
        intraday.bars = {
            {days[0], t0, d("100"), d("101"), d("99"), d("100"), d("1000")},
            {days[0], t0 + 60'000'000'000LL, d("100"), d("100"), d("100"), d("100"), d("0")},
            {days[0], t0 + 120'000'000'000LL, d("100"), d("101"), d("99"), d("100"), d("1000")},
            {days[1],
                trading_day_close_ns(days[1]),
                d("100"),
                d("101"),
                d("99"),
                d("100"),
                d("1000")}
        };
        OrderLimitsConfig cancel_limits{d("10"), d("10"), 10, d("10"), {}, {}, {}, 1U};
        Replay replay(
            d("1000000"),
            {intraday},
            {{{days[0], d("100")}, {days[1], d("100")}}},
            {},
            cancel_limits);
        Seen seen;
        replay.next(seen); // bar 0
        replay.want(0, d("1"));
        replay.decide();
        replay.next(
            seen); // bar 1 (volume 0 -> unfilled working order cancelled at end of bar -> cancels = 1)
        replay.decide();
        seen.decisions.clear();
        replay.next(seen); // bar 2 (same day -> blocked by daily_cancels == 1)
        ASSERT_EQ(seen.decisions.size(), 1U);
        EXPECT_EQ(seen.decisions[0].reason, RiskReason::daily_cancels);
        EXPECT_TRUE(replay.execution().account().positions().empty());
        replay.decide();
        replay.settle(seen);
        seen.decisions.clear();
        replay.next(seen); // next trading_day -> daily_cancels reset -> fills!
        ASSERT_EQ(seen.decisions.size(), 1U);
        EXPECT_TRUE(seen.decisions[0].allowed());
        EXPECT_EQ(replay.execution().account().positions().size(), 1U);
    }

    // 3) Gap max_price_deviation rejects opening into an adverse >5% overnight gap while allowing closing exits.
    {
        auto gapping = contract("rb2605", {100, 108, 108, 95});
        OrderLimitsConfig dev_limits{d("10"), d("10"), 10, d("10"), {}, {}, {}, 0U, d("0.05")};
        Replay replay(d("1000000"), {gapping}, {settled(gapping)}, {}, dev_limits);
        Seen seen;
        replay.next(seen); // close 100
        replay.want(0, d("1"));
        replay.decide();
        replay.settle(seen);
        seen.decisions.clear();
        replay.next(seen); // open 108 (+8% > 5%) -> opening rejected!
        ASSERT_EQ(seen.decisions.size(), 1U);
        EXPECT_EQ(seen.decisions[0].reason, RiskReason::price_deviation);
        EXPECT_TRUE(replay.execution().account().positions().empty());
        // Decide at 108 -> next day opens at 108 (0% gap) -> opens +1; then want 0 -> day 3 gaps -12% to 95 -> close still fills!
        replay.decide();
        replay.settle(seen);
        replay.next(seen);
        ASSERT_EQ(replay.execution().account().positions().size(), 1U);
        replay.want(0, d("0"));
        replay.decide();
        replay.settle(seen);
        seen.decisions.clear();
        replay.next(seen);
        ASSERT_EQ(seen.decisions.size(), 1U);
        EXPECT_TRUE(seen.decisions[0].allowed());
        EXPECT_TRUE(replay.execution().account().positions().empty());
    }
}

TEST(Replay, WeightsRequireObservedBarAndHandleStaggeredListingCostSchedules)
{
    auto early = contract("rb2605", {100, 102});
    early.cost_schedule = {
        {early.bars[0].trading_day, "test", early.terms.costs},
        {early.bars[1].trading_day, "test", early.terms.costs}
    };
    auto late = contract("cu2605", {200}, 1);
    late.cost_schedule = {{late.bars[0].trading_day, "test", late.terms.costs}};
    const std::vector<DominantSeries> series{
        {{{early.bars[0].trading_day, 0}}},
        {{{late.bars[0].trading_day, 1}}}
    };

    Replay replay(d("1000000"), {early, late}, {settled(early), settled(late)}, series, limits());
    EXPECT_THROW(
        replay.weights({{0, d("0.5")}, {1, d("0.5")}}, d("1"), d("1"), d("0.5"), d("0")),
        std::logic_error);
    Seen seen;
    replay.next(seen);
    // On day 0, `late` is not listed yet and its cost_schedule begins on day 1.
    EXPECT_NO_THROW(
        replay.weights({{0, d("0.5")}, {1, d("0.5")}}, d("1"), d("1"), d("0.5"), d("0")));
}
