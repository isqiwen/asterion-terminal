#include <asterion/futures/performance.hpp>
#include <cmath>
#include <gtest/gtest.h>
#include <vector>
using namespace asterion;
using namespace std::chrono;

namespace {

Decimal d(const char* value)
{
    return Decimal::parse(value);
}

// Consecutive calendar days from 2026-01-05 with the given settlement equity.
std::vector<EquityDay> record_of(const std::vector<const char*>& equity)
{
    std::vector<EquityDay> result;
    for (std::size_t i = 0; i < equity.size(); ++i)
        result.push_back(
            {sys_days{year{2026} / January / 5} + std::chrono::days{static_cast<int>(i)},
                d(equity[i])});
    return result;
}

} // namespace

TEST(Performance, MissingContextKeepsRawReturnAndDrawdownWithoutInventingAnnualAssumptions)
{
    const auto record = record_of({"101000", "100000", "102000"});
    const std::vector<Decimal>
        marks{d("100500"), d("101000"), d("99000"), d("100000"), d("102000")};
    const auto result = performance(d("100000"), record, marks);
    EXPECT_EQ(result.trading_days, 3U);
    EXPECT_DOUBLE_EQ(result.total_return, 0.02);
    // The fall from 101000 to 99000 inside the second day, not the day-end 100000.
    EXPECT_NEAR(result.max_drawdown, 2000.0 / 101000, 1e-12);
    EXPECT_DOUBLE_EQ(result.winning_days, 2.0 / 3);
    EXPECT_FALSE(
        result.annual_return || result.annual_volatility || result.sharpe || result.calmar);
}

TEST(Performance, AnnualReturnUsesOriginalSecondsWhileVolatilityUsesTheExplicitPeriodCount)
{
    // Up a quarter and back, ten times: daily returns of +25% and -20%.
    std::vector<const char*> equity;
    for (int i = 0; i < 20; ++i)
        equity.push_back(i % 2 ? "100000" : "125000");
    auto record = record_of(equity);
    std::vector<Decimal> marks;
    for (const auto& day : record)
        marks.push_back(day.equity);
    PerformanceContext context;
    context.begin_ns =
        duration_cast<nanoseconds>((record.front().day - days{1}).time_since_epoch()).count();
    context.end_ns = duration_cast<nanoseconds>(record.back().day.time_since_epoch()).count();
    context.annual_periods = 252;
    context.explicitly_zero_risk_free = true;
    context.opening_is_full_period =
        true; // This fixture explicitly supplies a prior settlement boundary.
    auto result = performance(d("100000"), record, marks, context);
    const double periods =
        252; // Explicit method, independent of this sample's covered calendar span.
    const double deviation = 0.225 * std::sqrt(20.0 / 19);
    EXPECT_DOUBLE_EQ(result.total_return, 0);
    // Twenty days are not annualized; volatility and Sharpe use the explicit A.
    EXPECT_FALSE(result.annual_return || result.calmar);
    EXPECT_EQ(result.annual_return_reason, PerformanceUnavailable::shorter_than_one_year);
    EXPECT_EQ(result.calmar_reason, PerformanceUnavailable::shorter_than_one_year);
    EXPECT_NEAR(*result.annual_volatility, deviation * std::sqrt(periods), 1e-9);
    EXPECT_NEAR(*result.sharpe, 0.025 / deviation * std::sqrt(periods), 1e-9);
    EXPECT_DOUBLE_EQ(result.max_drawdown, 0.2);
    EXPECT_DOUBLE_EQ(result.winning_days, 0.5);
    EXPECT_TRUE(result.short_calendar_span);
    // The same quarter gained over two calendar years is annualized.
    record.push_back({record.back().day + std::chrono::days{1}, d("125000")});
    marks.push_back(d("125000"));
    context.end_ns =
        *context.begin_ns + static_cast<std::int64_t>(performance_year_seconds * 2 * 1000000000.0L);
    result = performance(d("100000"), record, marks, context);
    ASSERT_TRUE(result.annual_return);
    EXPECT_NEAR(*result.annual_return, std::sqrt(1.25) - 1, 1e-9);
    EXPECT_FALSE(result.short_calendar_span);
    EXPECT_NEAR(*result.calmar, *result.annual_return / 0.2, 1e-9);
}

TEST(Performance, AFullYearOfDataTrimmedByHolidaysAtItsEndsIsAnnualized)
{
    // A daily backtest over 2025-10-27..2026-10-26 settles from the close of
    // 2025-10-28 to that of 2026-10-26: 363 days, short of 365.2425.
    const auto record = record_of({"100000", "110000"});
    const std::vector<Decimal> marks{d("100000"), d("110000")};
    PerformanceContext context;
    context.begin_ns = 0;
    context.end_ns = 363LL * 86400 * 1000000000;
    auto result = performance(d("100000"), record, marks, context);
    ASSERT_TRUE(result.annual_return);
    EXPECT_NEAR(*result.annual_return, std::pow(1.1, 365.2425 / 363) - 1, 1e-9);
    EXPECT_FALSE(result.short_calendar_span);
    // Two weeks short of a calendar year is still a partial year.
    context.end_ns = performance_annual_span_ns - 1;
    result = performance(d("100000"), record, marks, context);
    EXPECT_FALSE(result.annual_return);
    EXPECT_EQ(result.annual_return_reason, PerformanceUnavailable::shorter_than_one_year);
}

TEST(Performance, UndefinedFiguresStayAbsentAndInvalidRecordsAreRefused)
{
    std::vector<const char*> flat(25, "100000");
    auto record = record_of(flat);
    std::vector<Decimal> marks(25, d("100000"));
    const auto unknown = performance(d("100000"), record, marks);
    EXPECT_FALSE(
        unknown.annual_return || unknown.annual_volatility || unknown.sharpe || unknown.calmar);
    EXPECT_EQ(unknown.annual_volatility_reason, PerformanceUnavailable::missing_annual_periods);
    PerformanceContext context;
    context.begin_ns =
        duration_cast<nanoseconds>((record.front().day - days{1}).time_since_epoch()).count();
    context.end_ns = duration_cast<nanoseconds>(record.back().day.time_since_epoch()).count();
    context.annual_periods = 252;
    context.explicitly_zero_risk_free = true;
    context.opening_is_full_period = true;
    auto result = performance(d("100000"), record, marks, context);
    // Nothing varied and nothing fell: a volatility of zero, no ratio to it.
    EXPECT_DOUBLE_EQ(*result.annual_volatility, 0);
    EXPECT_FALSE(result.sharpe || result.calmar);
    EXPECT_EQ(result.sharpe_reason, PerformanceUnavailable::zero_deviation);
    EXPECT_EQ(result.calmar_reason, PerformanceUnavailable::shorter_than_one_year);
    EXPECT_DOUBLE_EQ(result.winning_days, 0);
    // An account that lost everything has no yearly rate.
    record[10].equity = d("0");
    marks[10] = d("0");
    result = performance(d("100000"), record, marks, context);
    EXPECT_EQ(result.annual_return_reason, PerformanceUnavailable::non_positive_equity);
    EXPECT_DOUBLE_EQ(result.max_drawdown, 1);
    EXPECT_FALSE(result.annual_return || result.sharpe);
    EXPECT_THROW(performance(d("0"), record, marks), std::invalid_argument);
    EXPECT_THROW(performance(d("100000"), {}, marks), std::invalid_argument);
    std::swap(record[3].day, record[4].day);
    EXPECT_THROW(performance(d("100000"), record, marks), std::invalid_argument);
}

TEST(Performance, OpeningStubIsExcludedAndAnExplicitZeroRiskFreeIsDistinctFromMissing)
{
    const auto record = record_of({"11000", "12100", "10890"});
    const std::vector<Decimal> marks{d("11000"), d("12100"), d("10890")};
    PerformanceContext context;
    context.begin_ns =
        duration_cast<nanoseconds>(record.front().day.time_since_epoch() + hours{9}).count();
    context.end_ns =
        duration_cast<nanoseconds>(record.back().day.time_since_epoch() + hours{15}).count();
    context.annual_periods = 252;
    const auto missing = performance(d("10000"), record, marks, context);
    ASSERT_TRUE(missing.annual_volatility);
    EXPECT_EQ(missing.return_periods, 2U);
    EXPECT_NEAR(*missing.annual_volatility, std::sqrt(0.02) * std::sqrt(252.0), 1e-12);
    EXPECT_FALSE(missing.sharpe);
    EXPECT_EQ(missing.sharpe_reason, PerformanceUnavailable::missing_risk_free);
    EXPECT_DOUBLE_EQ(missing.total_return, 0.089);
    context.explicitly_zero_risk_free = true;
    const auto zero = performance(d("10000"), record, marks, context);
    ASSERT_TRUE(zero.sharpe);
    EXPECT_NEAR(*zero.sharpe, 0.0, 1e-12);
    EXPECT_EQ(zero.sharpe_reason, PerformanceUnavailable::none);
    context.opening_is_full_period = true;
    context.begin_ns =
        duration_cast<nanoseconds>((record.front().day - days{1}).time_since_epoch() + hours{15})
            .count();
    const auto full = performance(d("10000"), record, marks, context);
    EXPECT_EQ(full.return_periods, 3U);
    ASSERT_TRUE(full.sharpe);
    EXPECT_NEAR(*full.sharpe, (1.0 / 30) / std::sqrt(1.0 / 75) * std::sqrt(252.0), 1e-12);
    context.end_ns = context.begin_ns;
    const auto no_time = performance(d("10000"), record, marks, context);
    EXPECT_FALSE(no_time.annual_return);
    EXPECT_EQ(no_time.annual_return_reason, PerformanceUnavailable::non_positive_duration);
    EXPECT_TRUE(no_time.annual_volatility);
}

TEST(Performance, InadequateCompletePeriodsAndOverflowKeepIndependentUnavailableReasons)
{
    const auto record = record_of({"11000"});
    const std::vector<Decimal> marks{d("11000")};
    PerformanceContext context;
    context.begin_ns = 0;
    context.end_ns = 1;
    context.annual_periods = 252;
    context.explicitly_zero_risk_free = true;
    const auto result = performance(d("10000"), record, marks, context);
    EXPECT_FALSE(result.annual_return || result.annual_volatility || result.sharpe);
    EXPECT_EQ(result.annual_return_reason, PerformanceUnavailable::shorter_than_one_year);
    EXPECT_EQ(result.sharpe_reason, PerformanceUnavailable::insufficient_periods);
    EXPECT_EQ(result.return_periods, 0U);
    const auto small = record_of({"0.00000001"});
    const std::vector<Decimal> small_marks{d("0.00000001")};
    context.end_ns = static_cast<std::int64_t>(performance_year_seconds * 10 * 1000000000.0L);
    const auto large_decline = performance(d("100000000"), small, small_marks, context);
    ASSERT_TRUE(large_decline.annual_return);
    EXPECT_NEAR(*large_decline.annual_return, std::pow(1e-16, 0.1) - 1, 1e-12);
    context.annual_periods = 0;
    EXPECT_THROW(performance(d("10000"), record, marks, context), std::invalid_argument);
}
