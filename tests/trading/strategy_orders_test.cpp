#include "strategy_orders.hpp"
#include "strategy_validation.hpp"
#include <gtest/gtest.h>

using namespace asterion;
using namespace asterion::trading;

namespace {

Decimal lots(int value)
{
    return Decimal::parse(std::to_string(value));
}

FuturesContract contract(const char* venue = "SHFE", const char* product = "rb")
{
    const auto symbol = std::string(product) + (std::string_view(venue) == "CZCE" ? "610" : "2610");
    FuturesContract result{
        {{venue, symbol}, "CNY", lots(1), lots(1), lots(10)},
        product,
        "2026-10"
    };
    result.validate();
    return result;
}

class StrategyOrders : public ::testing::Test
{
protected:
    void SetUp() override
    {
        account.phase = BrokerPhase::ready;
        account.positions_reconciled = true;
    }

    StrategyOrderPlan plan(int quantity, bool unconfirmed = false)
    {
        const PositionTarget target{allowed[0].instrument.id, lots(quantity)};
        return plan_strategy_orders({&target, 1}, allowed, account, unconfirmed);
    }

    void hold(Side side, int today, int yesterday, std::size_t index = 0)
    {
        account.positions.push_back(
            {allowed[index].instrument.id, side, lots(today), lots(yesterday)});
    }

    BrokerSnapshot account;
    std::vector<FuturesContract> allowed{contract(), contract("SHFE", "cu")};
};

} // namespace

TEST_F(StrategyOrders, OpensOnlyTheMissingLongOrShortLots)
{
    for (auto side : {Side::buy, Side::sell}) {
        account.positions.clear();
        hold(side, 1, 2);
        const auto result = plan(side == Side::buy ? 5 : -5);
        ASSERT_EQ(result.state, StrategyPlanState::opening);
        ASSERT_EQ(result.orders.size(), 1);
        EXPECT_EQ(result.orders[0].instrument, allowed[0].instrument.id);
        EXPECT_EQ(result.orders[0].side, side);
        EXPECT_EQ(result.orders[0].offset, Offset::open);
        EXPECT_EQ(result.orders[0].quantity, lots(2));
    }
}

TEST_F(StrategyOrders, SplitsShanghaiAndEnergyClosesByYesterdayThenToday)
{
    for (const auto* venue : {"SHFE", "INE"}) {
        allowed[0] = contract(venue);
        for (auto side : {Side::buy, Side::sell}) {
            account.positions.clear();
            hold(side, 3, 2);
            const auto result = plan(side == Side::buy ? 1 : -1);
            ASSERT_EQ(result.state, StrategyPlanState::reducing);
            ASSERT_EQ(result.orders.size(), 2);
            EXPECT_EQ(result.orders[0].side, side == Side::buy ? Side::sell : Side::buy);
            EXPECT_EQ(result.orders[1].side, result.orders[0].side);
            EXPECT_EQ(result.orders[0].offset, Offset::close_yesterday);
            EXPECT_EQ(result.orders[0].quantity, lots(2));
            EXPECT_EQ(result.orders[1].offset, Offset::close_today);
            EXPECT_EQ(result.orders[1].quantity, lots(2));
        }
    }
}

TEST_F(StrategyOrders, DoesNotCloseTodayWhenYesterdayCoversTheReduction)
{
    hold(Side::buy, 3, 4);
    const auto result = plan(5);
    ASSERT_EQ(result.orders.size(), 1);
    EXPECT_EQ(result.orders[0].offset, Offset::close_yesterday);
    EXPECT_EQ(result.orders[0].quantity, lots(2));
}

TEST_F(StrategyOrders, OtherExchangesUseOneGenericClose)
{
    for (const auto* venue : {"DCE", "CZCE", "CFFEX", "GFEX"}) {
        allowed[0] = contract(venue);
        account.positions.clear();
        hold(Side::sell, 2, 3);
        const auto result = plan(0);
        ASSERT_EQ(result.orders.size(), 1);
        EXPECT_EQ(result.orders[0].side, Side::buy);
        EXPECT_EQ(result.orders[0].offset, Offset::close);
        EXPECT_EQ(result.orders[0].quantity, lots(5));
    }
}

TEST_F(StrategyOrders, ReversalWaitsForTerminalOrdersAndReconciledPositionsBeforeOpening)
{
    hold(Side::buy, 2, 0);
    auto result = plan(-3);
    ASSERT_EQ(result.orders.size(), 1);
    EXPECT_EQ(result.state, StrategyPlanState::reducing);
    EXPECT_EQ(result.orders[0].offset, Offset::close_today);
    EXPECT_EQ(result.orders[0].quantity, lots(2));

    BrokerOrder close;
    close.instrument = allowed[0].instrument.id;
    close.side = Side::sell;
    close.offset = Offset::close_today;
    close.quantity = lots(2);
    close.filled = lots(1);
    close.status = BrokerOrderStatus::partially_filled;
    account.orders.push_back(close);
    account.positions[0].today = lots(1);
    EXPECT_EQ(plan(-3).state, StrategyPlanState::waiting_for_orders);
    EXPECT_TRUE(plan(-3).orders.empty());

    account.orders[0].status = BrokerOrderStatus::filled;
    account.orders[0].filled = lots(2);
    account.positions_reconciled = false;
    EXPECT_EQ(plan(-3).state, StrategyPlanState::waiting_for_account);
    account.positions.clear();
    account.positions_reconciled = true;
    result = plan(-3);
    ASSERT_EQ(result.orders.size(), 1);
    EXPECT_EQ(result.state, StrategyPlanState::opening);
    EXPECT_EQ(result.orders[0].side, Side::sell);
    EXPECT_EQ(result.orders[0].offset, Offset::open);
    EXPECT_EQ(result.orders[0].quantity, lots(3));
}

TEST_F(StrategyOrders, PartiallyFilledCancellationUsesTheRemainingActualHolding)
{
    hold(Side::buy, 1, 0);
    BrokerOrder close;
    close.quantity = lots(2);
    close.filled = lots(1);
    close.status = BrokerOrderStatus::cancelled;
    account.orders.push_back(close);
    const auto result = plan(0);
    ASSERT_EQ(result.orders.size(), 1);
    EXPECT_EQ(result.state, StrategyPlanState::reducing);
    EXPECT_EQ(result.orders[0].quantity, lots(1));
}

TEST_F(StrategyOrders, MatchingNetDoesNotHideHedgedExposure)
{
    hold(Side::buy, 3, 2);
    hold(Side::sell, 0, 3);
    const auto result = plan(2);
    ASSERT_EQ(result.state, StrategyPlanState::reducing);
    Decimal buys, sells;
    for (const auto& order : result.orders) {
        EXPECT_NE(order.offset, Offset::open);
        auto& quantity = order.side == Side::buy ? buys : sells;
        quantity = quantity + order.quantity;
    }
    EXPECT_EQ(buys, lots(3));
    EXPECT_EQ(sells, lots(3));
}

TEST_F(StrategyOrders, AllReductionsPrecedeAnyOpeningAcrossContracts)
{
    hold(Side::buy, 2, 0, 1);
    const std::vector<PositionTarget> targets{
        {allowed[0].instrument.id, lots(4)},
        {allowed[1].instrument.id, lots(0)}
    };
    auto result = plan_strategy_orders(targets, allowed, account, false);
    ASSERT_EQ(result.orders.size(), 1);
    EXPECT_EQ(result.state, StrategyPlanState::reducing);
    EXPECT_EQ(result.orders[0].instrument, allowed[1].instrument.id);
    account.positions.clear();
    result = plan_strategy_orders(targets, allowed, account, false);
    ASSERT_EQ(result.orders.size(), 1);
    EXPECT_EQ(result.state, StrategyPlanState::opening);
    EXPECT_EQ(result.orders[0].instrument, allowed[0].instrument.id);
}

TEST_F(StrategyOrders, EqualOrOmittedTargetsLeaveHoldingsUnchanged)
{
    hold(Side::buy, 1, 2);
    hold(Side::sell, 5, 0, 1);
    EXPECT_EQ(plan(3).state, StrategyPlanState::settled);
    EXPECT_TRUE(plan(3).orders.empty());
    EXPECT_TRUE(plan_strategy_orders({}, allowed, account, false).orders.empty());
}

TEST_F(StrategyOrders, WorkingOrdersOnAnyContractAndUnknownOutcomesBlockPlanning)
{
    BrokerOrder order;
    order.instrument = allowed[1].instrument.id;
    account.orders.push_back(order);
    for (auto status :
        {BrokerOrderStatus::submitted,
            BrokerOrderStatus::accepted,
            BrokerOrderStatus::partially_filled}) {
        account.orders[0].status = status;
        EXPECT_EQ(plan(1).state, StrategyPlanState::opening);
        ASSERT_EQ(plan(1).orders.size(), 1U);
    }
    account.orders[0].instrument = allowed[0].instrument.id;
    for (auto status :
        {BrokerOrderStatus::submitted,
            BrokerOrderStatus::accepted,
            BrokerOrderStatus::partially_filled}) {
        account.orders[0].status = status;
        EXPECT_EQ(plan(1).state, StrategyPlanState::waiting_for_orders);
        EXPECT_TRUE(plan(1).orders.empty());
    }
    for (auto status :
        {BrokerOrderStatus::filled, BrokerOrderStatus::cancelled, BrokerOrderStatus::rejected}) {
        account.orders[0].status = status;
        EXPECT_EQ(plan(1).state, StrategyPlanState::opening);
        EXPECT_EQ(plan(1, true).state, StrategyPlanState::waiting_for_orders);
        EXPECT_TRUE(plan(1, true).orders.empty());
    }
    account.positions_reconciled = false;
    account.unreconciled_instruments = {allowed[0].instrument.id};
    const std::vector<PositionTarget> multi{
        {allowed[0].instrument.id, lots(1)},
        {allowed[1].instrument.id, lots(2)}
    };
    const auto next = plan_strategy_orders(multi, allowed, account, false);
    ASSERT_EQ(next.state, StrategyPlanState::opening);
    ASSERT_EQ(next.orders.size(), 1U);
    EXPECT_EQ(next.orders[0].instrument, allowed[1].instrument.id);
    EXPECT_EQ(next.orders[0].quantity, lots(2));
}

TEST_F(StrategyOrders, UnreadyOrUnreconciledAccountsNeverImplyAnEmptyPosition)
{
    hold(Side::sell, 2, 3);
    for (auto phase :
        {BrokerPhase::disconnected,
            BrokerPhase::connecting,
            BrokerPhase::authenticating,
            BrokerPhase::logging_in,
            BrokerPhase::confirming,
            BrokerPhase::synchronizing,
            BrokerPhase::error}) {
        account.phase = phase;
        EXPECT_EQ(plan(0).state, StrategyPlanState::waiting_for_account);
        EXPECT_TRUE(plan(0).orders.empty());
    }
    account.phase = BrokerPhase::ready;
    account.positions_reconciled = false;
    EXPECT_EQ(plan(0).state, StrategyPlanState::waiting_for_account);
}

TEST_F(StrategyOrders, RefusesDuplicateUnknownAndOffGridTargets)
{
    std::vector<PositionTarget> targets{{allowed[0].instrument.id, lots(1)}};
    targets.push_back(targets[0]);
    EXPECT_THROW(plan_strategy_orders(targets, allowed, account, false), std::invalid_argument);
    targets.resize(1);
    targets[0].instrument.symbol = "rb9999";
    EXPECT_THROW(plan_strategy_orders(targets, allowed, account, false), std::invalid_argument);
    targets[0] = {allowed[0].instrument.id, Decimal::parse("0.5")};
    EXPECT_THROW(plan_strategy_orders(targets, allowed, account, false), std::invalid_argument);
    allowed[0].instrument.quantity_increment = lots(2);
    EXPECT_THROW(plan(-3), std::invalid_argument);
    EXPECT_EQ(plan(-4).orders[0].quantity, lots(4));
}

TEST(StrategyValidation, PackageAndStartupEnforceDeclaredRequiredFields)
{
    ::strategy::Package pkg;
    auto* m = pkg.mutable_manifest();
    m->set_name("risk_premia.CarryRank");
    m->set_version("20261129-120000");
    m->set_entry("strategies.risk_premia:CarryRank");
    m->set_runtime("python3.12-numpy2.3.5-scipy1.17.1");
    m->add_files("strategies/risk_premia.py");
    m->add_required_fields("roll_yield");
    auto* f = pkg.add_files();
    f->set_path("strategies/risk_premia.py");
    f->set_content("# carry\n");
    EXPECT_NO_THROW(validate_strategy_package(pkg));

    // Reject duplicate and unknown fields in package manifest.
    auto dup = pkg;
    dup.mutable_manifest()->add_required_fields("roll_yield");
    EXPECT_THROW(validate_strategy_package(dup), std::invalid_argument);
    auto unknown = pkg;
    unknown.mutable_manifest()->add_required_fields("not_a_field");
    EXPECT_THROW(validate_strategy_package(unknown), std::invalid_argument);

    // Term-structure fields pass on dominant-series-only instances, fail on fixed contracts.
    ::strategy::Instance series_only;
    auto* s = series_only.add_series();
    s->set_exchange("SHFE");
    s->set_product("rb");
    auto* c1 = s->add_contracts();
    c1->mutable_instrument()->set_exchange("SHFE");
    c1->mutable_instrument()->set_symbol("rb2610");
    c1->set_delivery_month("2026-10");
    auto* c2 = s->add_contracts();
    c2->mutable_instrument()->set_exchange("SHFE");
    c2->mutable_instrument()->set_symbol("rb2701");
    c2->set_delivery_month("2027-01");
    EXPECT_NO_THROW(validate_strategy_inputs(pkg.manifest(), series_only));

    ::strategy::Instance with_fixed = series_only;
    auto* fixed = with_fixed.add_instruments();
    fixed->set_exchange("SHFE");
    fixed->set_symbol("rb2610");
    EXPECT_THROW(validate_strategy_inputs(pkg.manifest(), with_fixed), std::invalid_argument);

    // Fundamental fields are rejected on minute bars or without warmup, and accepted on daily bars with warmup.
    auto pit_manifest = pkg.manifest();
    pit_manifest.add_required_fields("receipt_volume");
    series_only.set_period(::common::PERIOD_MINUTES_1);
    EXPECT_THROW(validate_strategy_inputs(pit_manifest, series_only), std::invalid_argument);
    series_only.set_period(::common::PERIOD_DAY);
    EXPECT_THROW(validate_strategy_inputs(pit_manifest, series_only), std::invalid_argument);

    auto* wu = series_only.mutable_warmup();
    wu->set_dataset_version("v-20261129");
    auto* batch = wu->add_bars();
    batch->set_sequence(1);
    auto* wb = batch->add_bars();
    wb->mutable_instrument()->set_exchange("SHFE");
    wb->mutable_instrument()->set_symbol("rb2610");
    wb->set_trading_day("2026-10-08");
    wb->set_end_ms(1759910400000LL);
    wb->mutable_open()->set_text("3400");
    wb->mutable_high()->set_text("3410");
    wb->mutable_low()->set_text("3390");
    wb->mutable_close()->set_text("3405");
    wb->set_volume(100);
    wb->mutable_open_interest()->set_text("1000");

    auto* snap = wu->add_pit_snapshots();
    snap->set_exchange("SHFE");
    snap->set_product("rb");
    snap->mutable_receipt_volume()->set_text("1200");
    snap->set_receipt_day("2026-10-08");
    snap->set_receipt_available_ms(1759921200000LL);
    snap->mutable_member_long()->set_text("5000");
    snap->mutable_member_short()->set_text("4200");
    snap->set_member_day("2026-10-08");
    snap->set_member_available_ms(1759921200000LL);
    snap->mutable_inventory_total()->set_text("25000");
    snap->set_inventory_day("2026-10-08");
    snap->set_inventory_available_ms(1759921200000LL);
    wu->set_sha256(warmup_digest(*wu));

    series_only.set_id("pit-daily");
    series_only.set_package_name("risk_premia.CarryRank");
    series_only.set_package_version("v1");
    EXPECT_NO_THROW(validate_strategy_inputs(pit_manifest, series_only));
    EXPECT_NO_THROW(validate_strategy_instance(series_only));

    auto tampered = series_only;
    tampered.mutable_warmup()->mutable_pit_snapshots(0)->mutable_receipt_volume()->set_text("9999");
    EXPECT_THROW(validate_strategy_instance(tampered), std::invalid_argument);

    // Same-day 15:00 bar (< 18:00 available_ms) gets no lookahead; next-day 15:00 bar gets PIT fields;
    // stale bars (>14d for receipts/members, >21d for inventory) expire cleanly.
    ::strategy::Bars same_day;
    *same_day.add_bars() = *wb;
    apply_pit_snapshots(*wu, same_day);
    EXPECT_FALSE(same_day.bars(0).has_receipt_volume());
    EXPECT_FALSE(same_day.bars(0).has_member_long());

    ::strategy::Bars next_day;
    auto* nb = next_day.add_bars();
    *nb = *wb;
    nb->set_trading_day("2026-10-09");
    nb->set_end_ms(1759996800000LL);
    apply_pit_snapshots(*wu, next_day);
    EXPECT_EQ(next_day.bars(0).receipt_volume().text(), "1200");
    EXPECT_EQ(next_day.bars(0).member_long().text(), "5000");
    EXPECT_EQ(next_day.bars(0).member_short().text(), "4200");
    EXPECT_EQ(next_day.bars(0).inventory_total().text(), "25000");

    ::strategy::Bars day_16;
    auto* b16 = day_16.add_bars();
    *b16 = *wb;
    b16->set_trading_day("2026-10-24");
    b16->set_end_ms(1761292800000LL);
    apply_pit_snapshots(*wu, day_16);
    EXPECT_FALSE(day_16.bars(0).has_receipt_volume());
    EXPECT_FALSE(day_16.bars(0).has_member_long());
    EXPECT_EQ(day_16.bars(0).inventory_total().text(), "25000");

    ::strategy::Bars day_25;
    auto* b25 = day_25.add_bars();
    *b25 = *wb;
    b25->set_trading_day("2026-11-02");
    b25->set_end_ms(1762070400000LL);
    apply_pit_snapshots(*wu, day_25);
    EXPECT_FALSE(day_25.bars(0).has_inventory_total());
}

// vn.py hedged-position boundary: locked long+short holdings on SHFE with both yesterday and today
// buckets unwind the unwanted side yesterday-first before adjusting the desired side.
TEST_F(StrategyOrders, LockedShfeYesterdayAndTodayUnwindsOppositeSideBeforeSizingDesiredSide)
{
    account.positions = {
        {allowed[0].instrument.id, Side::buy, lots(1), lots(2)},
        {allowed[0].instrument.id, Side::sell, lots(2), lots(1)},
    };
    const auto step1 = plan(2);
    ASSERT_EQ(step1.state, StrategyPlanState::reducing);
    ASSERT_EQ(step1.orders.size(), 3U);
    // Reduce excess long (1 lot from yesterday) AND unwind short (1 yesterday + 2 today).
    EXPECT_EQ(step1.orders[0].side, Side::sell);
    EXPECT_EQ(step1.orders[0].offset, Offset::close_yesterday);
    EXPECT_EQ(step1.orders[0].quantity, lots(1));
    EXPECT_EQ(step1.orders[1].side, Side::buy);
    EXPECT_EQ(step1.orders[1].offset, Offset::close_yesterday);
    EXPECT_EQ(step1.orders[1].quantity, lots(1));
    EXPECT_EQ(step1.orders[2].side, Side::buy);
    EXPECT_EQ(step1.orders[2].offset, Offset::close_today);
    EXPECT_EQ(step1.orders[2].quantity, lots(2));
}
