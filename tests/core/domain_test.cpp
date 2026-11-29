#include <gtest/gtest.h>

#include <asterion/futures/futures.hpp>
#include <asterion/futures/history_identity.hpp>
#include <asterion/futures/order.hpp>
#include <asterion/futures/position_target.hpp>

#include <iostream>
#include <limits>
#include <vector>

using namespace asterion;

namespace {

Decimal d(const char* value)
{
    return Decimal::parse(value);
}

Instrument instrument()
{
    return {{"TEST", "TEST-202612"}, "CNY", d("0.2"), d("1"), d("10")};
}

TEST(Domain, decimal_contract)
{
    for (const char* value :
        {"0",
            "0.00000001",
            "-0.00000001",
            "12.3456",
            "-12.3456",
            "92233720368.54775807",
            "-92233720368.54775808"}) {
        EXPECT_TRUE((Decimal::parse(value).str() == value)) << "decimal must roundtrip exactly";
    }
    EXPECT_TRUE((d("1.25000000").str() == "1.25")) << "decimal formatting";
    EXPECT_EQ(Decimal::from_integer(0), d("0"));
    EXPECT_EQ(Decimal::from_integer(42), d("42"));
    EXPECT_EQ(Decimal::from_integer(-42), d("-42"));
    EXPECT_EQ(Decimal::from_integer(92233720368LL), d("92233720368"));
    EXPECT_EQ(Decimal::from_integer(-92233720368LL), d("-92233720368"));
    EXPECT_THROW((void)Decimal::from_integer(92233720369LL), std::overflow_error);
    EXPECT_THROW((void)Decimal::from_integer(-92233720369LL), std::overflow_error);
    EXPECT_THROW(
        (void)Decimal::from_integer(std::numeric_limits<std::int64_t>::min()),
        std::overflow_error);
    for (const char* value :
        {"", "-", "+1", " 1", "1 ", "1e3", "1.", ".1", "01", "1.000000000", "nan", "1.2.3"}) {
        EXPECT_THROW(
            ([&] {
                Decimal::parse(value);
            })(),
            std::invalid_argument);
    }
    for (const char* value :
        {"92233720368.54775808", "-92233720368.54775809", "999999999999999999999999999"}) {
        EXPECT_THROW(
            ([&] {
                Decimal::parse(value);
            })(),
            std::overflow_error);
    }
    EXPECT_TRUE((d("0.1") + d("0.2") == d("0.3"))) << "exact addition";
    EXPECT_TRUE((d("-0.1") - d("0.2") == d("-0.3"))) << "exact subtraction";
    EXPECT_TRUE((d("123.45") * d("10") == d("1234.5"))) << "exact notional";
    EXPECT_TRUE((d("0.0001") * d("0.0001") == d("0.00000001"))) << "small exact product";
    EXPECT_TRUE((d("-1.25") * d("-0.8") == d("1"))) << "signed multiplication";
    const auto maximum = Decimal::from_raw(std::numeric_limits<std::int64_t>::max());
    const auto minimum = Decimal::from_raw(std::numeric_limits<std::int64_t>::min());
    const auto quantum = Decimal::from_raw(1);
    EXPECT_TRUE((maximum * d("1") == maximum))
        << "large multiplication without intermediate overflow";
    EXPECT_TRUE((minimum * d("1") == minimum)) << "minimum multiplication";
    EXPECT_TRUE((minimum - minimum == Decimal{}))
        << "minimum subtraction without negation overflow";
    EXPECT_TRUE((minimum + maximum == Decimal::from_raw(-1))) << "extreme addition";
    EXPECT_THROW(
        ([&] {
            static_cast<void>(maximum + quantum);
        })(),
        std::overflow_error);
    EXPECT_THROW(
        ([&] {
            static_cast<void>(minimum - quantum);
        })(),
        std::overflow_error);
    EXPECT_THROW(
        ([&] {
            static_cast<void>(maximum - minimum);
        })(),
        std::overflow_error);
    EXPECT_THROW(
        ([&] {
            static_cast<void>(minimum * d("-1"));
        })(),
        std::overflow_error);
    EXPECT_THROW(
        ([&] {
            static_cast<void>(maximum * d("2"));
        })(),
        std::overflow_error);
    EXPECT_THROW(
        ([&] {
            static_cast<void>(quantum * quantum);
        })(),
        std::domain_error);
    EXPECT_TRUE((d("1.2").multiple_of(d("0.2")))) << "valid tick grid";
    EXPECT_TRUE((!d("1.3").multiple_of(d("0.2")))) << "invalid tick grid";
    EXPECT_THROW(
        ([&] {
            static_cast<void>(d("1").multiple_of(Decimal{}));
        })(),
        std::invalid_argument);
    // Independent integer oracle: cents times cents yields exactly four places.
    for (std::int64_t a = -100; a <= 100; ++a) {
        for (std::int64_t b = -100; b <= 100; ++b) {
            EXPECT_TRUE(
                (Decimal::from_raw(a * 1000000) * Decimal::from_raw(b * 1000000)
                    == Decimal::from_raw(a * b * 10000)))
                << "decimal product integer oracle";
        }
    }
}

TEST(Domain, market_contract)
{
    auto spec = instrument();
    spec.validate();
    const auto ok = [&](MarketBar bar) {
        bar.validate(spec);
    };
    const auto bad = [&](MarketBar bar) {
        EXPECT_THROW(
            ([&] {
                bar.validate(spec);
            })(),
            std::invalid_argument);
    };
    // Negative prices can be valid in some derivative markets.
    ok({"2026-09-28", 0, d("-0.2"), d("0"), d("-0.4"), d("-0.2"), d("1")});
    bad({"2026-09-28", -1, d("1"), d("1"), d("1"), d("1"), d("1")});
    bad({"2026-09-28", 1, d("1.1"), d("2"), d("1"), d("1"), d("1")});
    bad({"2026-09-28", 1, d("1"), d("1"), d("1"), d("1"), d("0.5")});
    bad({"2026-09-28", 1, d("1"), d("1"), d("2"), d("1"), d("1")}); // low above high
    bad({"2026-09-28", 1, d("3"), d("2"), d("1"), d("1"), d("1")}); // open above high
    bad({"2026-02-30", 1, d("1"), d("1"), d("1"), d("1"), d("1")}); // invalid trading day
    spec.price_increment = Decimal{};
    EXPECT_THROW(
        ([&] {
            spec.validate();
        })(),
        std::invalid_argument);
    EXPECT_EQ((HistoryIdentity{"SHFE", "rb", "2026-10"}.key()), "SHFE/rb/2026-10");
    EXPECT_EQ((HistoryIdentity{"CZCE", "TA", "2026-09"}.key()), "CZCE/ta/2026-09");
    EXPECT_EQ((HistoryIdentity{"CFFEX", "IF", "2026-06"}.key()), "CFFEX/if/2026-06");
}

TEST(Domain, order_contract)
{
    const auto spec = instrument();
    const LimitOrder request{"order-1", spec.id, Side::buy, d("3"), d("10")};
    Order order(request, spec);
    const Fill first{"fill-1", request.id, d("1"), d("9.8")};
    EXPECT_THROW(
        ([&] {
            order.apply(first);
        })(),
        std::logic_error);
    order.accept();
    EXPECT_TRUE((order.apply(first))) << "first fill applied";
    EXPECT_TRUE((!order.apply(first))) << "exact duplicate ignored";
    EXPECT_TRUE(
        (order.state() == OrderState::partially_filled && order.remaining_quantity() == d("2")))
        << "partial fill state";
    EXPECT_THROW(
        ([&] {
            order.apply({"fill-1", request.id, d("2"), d("9.8")});
        })(),
        std::invalid_argument);
    EXPECT_THROW(
        ([&] {
            order.apply({"fill-2", request.id, d("3"), d("9.8")});
        })(),
        std::invalid_argument);
    EXPECT_THROW(
        ([&] {
            order.apply({"fill-2", request.id, d("1"), d("10.2")});
        })(),
        std::invalid_argument);
    EXPECT_TRUE((order.filled_quantity() == d("1"))) << "bad reports cannot mutate state";
    EXPECT_TRUE((order.apply({"fill-2", request.id, d("2"), d("10")}))) << "final fill";
    EXPECT_TRUE((order.state() == OrderState::filled && order.remaining_quantity() == Decimal{}))
        << "fully filled";
    EXPECT_TRUE((!order.apply(first))) << "duplicate still ignored after terminal state";
    EXPECT_THROW(
        ([&] {
            order.cancel();
        })(),
        std::logic_error);
    EXPECT_THROW(
        ([&] {
            order.apply({"fill-3", request.id, d("1"), d("10")});
        })(),
        std::logic_error);
    Order cancelled(request, spec);
    cancelled.accept();
    cancelled.apply(first);
    cancelled.cancel();
    EXPECT_TRUE((cancelled.remaining_quantity() == d("2"))) << "cancel retains executed quantity";
    EXPECT_THROW(
        ([&] {
            cancelled.apply({"fill-3", request.id, d("1"), d("10")});
        })(),
        std::logic_error);
    Order rejected(request, spec);
    rejected.reject();
    EXPECT_THROW(
        ([&] {
            rejected.accept();
        })(),
        std::logic_error);
    auto sell = request;
    sell.side = Side::sell;
    Order sell_order(sell, spec);
    sell_order.accept();
    EXPECT_THROW(
        ([&] {
            sell_order.apply(first);
        })(),
        std::invalid_argument);
}

} // namespace

TEST(Domain, position_target_contract)
{
    using asterion::ClosePolicy;
    using asterion::Decimal;
    using asterion::HeldPosition;
    using asterion::Offset;
    using asterion::Side;
    const auto d = [](const char* value) {
        return Decimal::parse(value);
    };
    const auto orders = [&](const char* target,
                            HeldPosition held,
                            ClosePolicy policy = ClosePolicy::yesterday_first) {
        std::vector<std::tuple<Side, Offset, std::string, std::string>> result;
        for (const auto& order : asterion::target_orders(d(target), held, policy))
            result.emplace_back(
                order.side,
                order.offset,
                order.quantity.str(),
                std::string(order.suffix));
        return result;
    };
    using Orders = std::vector<std::tuple<Side, Offset, std::string, std::string>>;
    const HeldPosition flat{}, long3{Side::buy, d("1"), d("2")}, short3{Side::sell, d("1"), d("2")};
    // From flat, a target opens on its own side; at the target nothing is sent.
    EXPECT_EQ(orders("2", flat), (Orders{{Side::buy, Offset::open, "2", ""}}));
    EXPECT_EQ(orders("-2", flat), (Orders{{Side::sell, Offset::open, "2", ""}}));
    EXPECT_TRUE(orders("0", flat).empty());
    EXPECT_TRUE(orders("3", long3).empty());
    EXPECT_TRUE(orders("-3", short3).empty());
    // On the held side the difference is opened or closed.
    EXPECT_EQ(orders("5", long3), (Orders{{Side::buy, Offset::open, "2", ""}}));
    EXPECT_EQ(orders("-5", short3), (Orders{{Side::sell, Offset::open, "2", ""}}));
    EXPECT_EQ(orders("1", long3), (Orders{{Side::sell, Offset::close, "2", ""}}));
    EXPECT_EQ(orders("-1", short3), (Orders{{Side::buy, Offset::close, "2", ""}}));
    // A reversal only closes: the other side opens once this one is gone.
    EXPECT_EQ(orders("-2", long3), (Orders{{Side::sell, Offset::close, "3", ""}}));
    EXPECT_EQ(orders("2", short3), (Orders{{Side::buy, Offset::close, "3", ""}}));
    EXPECT_EQ(orders("0", short3), (Orders{{Side::buy, Offset::close, "3", ""}}));
    // Explicit-bucket venues close yesterday's lots first, one order per bucket.
    EXPECT_EQ(
        orders("2", long3, ClosePolicy::explicit_buckets),
        (Orders{{Side::sell, Offset::close_yesterday, "1", ".yesterday"}}));
    EXPECT_EQ(
        orders("0", long3, ClosePolicy::explicit_buckets),
        (Orders{
            {Side::sell, Offset::close_yesterday, "2", ".yesterday"},
            {Side::sell, Offset::close_today, "1", ".today"}
        }));
    EXPECT_EQ(
        orders("4", short3, ClosePolicy::explicit_buckets),
        (Orders{
            {Side::buy, Offset::close_yesterday, "2", ".yesterday"},
            {Side::buy, Offset::close_today, "1", ".today"}
        }));
    EXPECT_EQ(
        orders("0", HeldPosition{Side::sell, d("2"), d("0")}, ClosePolicy::explicit_buckets),
        (Orders{{Side::buy, Offset::close_today, "2", ".today"}}));
    EXPECT_THROW(orders("1", HeldPosition{Side::buy, d("-1"), d("0")}), std::invalid_argument);
    for (const auto sides :
        {asterion::PositionSides::both,
            asterion::PositionSides::long_only,
            asterion::PositionSides::short_only})
        EXPECT_EQ(asterion::parse_position_sides(asterion::position_sides_name(sides)), sides);
    EXPECT_THROW(asterion::parse_position_sides("flat"), std::invalid_argument);
}

TEST(Domain, delivery_month_resolution_and_natural_person_ban)
{
    EXPECT_TRUE(prohibits_natural_person_delivery_month("SHFE", "rb"));
    EXPECT_TRUE(prohibits_natural_person_delivery_month("INE", "sc"));
    EXPECT_TRUE(prohibits_natural_person_delivery_month("DCE", "m"));
    EXPECT_TRUE(prohibits_natural_person_delivery_month("CZCE", "TA"));
    EXPECT_TRUE(prohibits_natural_person_delivery_month("GFEX", "si"));
    EXPECT_TRUE(prohibits_natural_person_delivery_month("CFFEX", "T"));
    EXPECT_TRUE(prohibits_natural_person_delivery_month("CFFEX", "tf"));
    EXPECT_TRUE(prohibits_natural_person_delivery_month("CFFEX", "TS"));
    EXPECT_TRUE(prohibits_natural_person_delivery_month("CFFEX", "TL"));
    EXPECT_FALSE(prohibits_natural_person_delivery_month("CFFEX", "IF"));
    EXPECT_FALSE(prohibits_natural_person_delivery_month("CFFEX", "IC"));
    EXPECT_FALSE(prohibits_natural_person_delivery_month("CFFEX", "IH"));
    EXPECT_FALSE(prohibits_natural_person_delivery_month("CFFEX", "IM"));
    EXPECT_FALSE(prohibits_natural_person_delivery_month("INE", "ec"));
    EXPECT_FALSE(prohibits_natural_person_delivery_month("INE", "EC"));
    EXPECT_FALSE(natural_person_open_prohibited("INE", "ec", "2026-10", "20261012"));
    EXPECT_FALSE(natural_person_open_prohibited("INE", "sc", "2026-10", "20260916"));
    EXPECT_TRUE(natural_person_open_prohibited("INE", "sc", "2026-10", "20260917"));
    for (const auto* product : {"sc", "lu"}) {
        EXPECT_FALSE(natural_person_open_prohibited("INE", product, "2026-03", "2026-02-06"));
        EXPECT_TRUE(natural_person_open_prohibited("INE", product, "2026-03", "2026-02-09"));
        EXPECT_TRUE(natural_person_open_prohibited("INE", product, "2026-03", "2026-02-10"));
        EXPECT_FALSE(natural_person_open_prohibited("INE", product, "2028-03", "20280127"));
        EXPECT_TRUE(natural_person_open_prohibited("INE", product, "2028-03", "20280201"));
    }
    EXPECT_TRUE(natural_person_open_prohibited("INE", "lu", "2027-01", "20261221"));
    EXPECT_FALSE(natural_person_open_prohibited("SHFE", "rb", "2026-10", "20260930"));
    EXPECT_TRUE(natural_person_open_prohibited("SHFE", "rb", "2026-10", "20261008"));

    const FuturesContract fixed{
        {{"SHFE", "rb2610"}, "CNY", d("1"), d("10"), d("1")},
        "rb",
        "2026-10"
    };
    EXPECT_EQ(fixed.delivery_month_for({"SHFE", "rb2610"}, "20260928"), "2026-10");

    const FuturesContract shfe_product{{{"SHFE", "rb"}, "CNY", d("1"), d("10"), d("1")}, "rb", ""};
    EXPECT_EQ(shfe_product.delivery_month_for({"SHFE", "rb2610"}, "20260928"), "2026-10");

    const FuturesContract czce_product{{{"CZCE", "TA"}, "CNY", d("2"), d("5"), d("1")}, "TA", ""};
    EXPECT_EQ(czce_product.delivery_month_for({"CZCE", "TA610"}, "20260928"), "2026-10");
    EXPECT_EQ(czce_product.delivery_month_for({"CZCE", "TA005"}, "20291228"), "2030-05");
    EXPECT_EQ(czce_product.delivery_month_for({"CZCE", "TA912"}, "20300105"), "2029-12");
}
