#pragma once
#include <asterion/base/decimal.hpp>
#include <chrono>
#include <cstdint>
#include <optional>
#include <span>
#include <string_view>

namespace asterion {

// Missing assumptions remain missing; source boundaries are original account observations.
struct PerformanceContext
{
    std::optional<std::int64_t> begin_ns, end_ns;
    std::optional<double> annual_periods;
    bool explicitly_zero_risk_free = false;
    bool opening_is_full_period = false;
};

enum class PerformanceUnavailable
{
    none,
    missing_time,
    non_positive_duration,
    insufficient_periods,
    non_positive_equity,
    missing_annual_periods,
    missing_risk_free,
    zero_deviation,
    zero_drawdown,
    numerical_overflow,
    shorter_than_one_year
};
std::string_view performance_unavailable_name(PerformanceUnavailable);
inline constexpr long double performance_year_seconds = 31556952.0L; // 365.2425 days
// A span this long counts as a year. Settlements are timed at the close, and
// exchange holidays at either end of a calendar year can trim up to two weeks
// from a backtest over a full year of data.
inline constexpr std::int64_t performance_annual_span_ns = (365LL - 14) * 86400 * 1000000000;

// What a day-by-day equity record says about a strategy. These are statistics
// for judging a result, not ledger values.
struct Performance
{
    std::size_t trading_days;
    // Final equity over the deposit, less one.
    double total_return;
    // The largest fall from an earlier peak, as a share of that peak.
    double max_drawdown;
    // The share of days that ended above the day before.
    double winning_days;
    std::optional<double> annual_return, annual_volatility, sharpe, calmar;
    PerformanceContext context;
    std::size_t return_periods = 0;
    bool short_calendar_span = false;
    PerformanceUnavailable annual_return_reason = PerformanceUnavailable::missing_time;
    PerformanceUnavailable annual_volatility_reason =
        PerformanceUnavailable::missing_annual_periods;
    PerformanceUnavailable sharpe_reason = PerformanceUnavailable::missing_risk_free;
    PerformanceUnavailable calmar_reason = PerformanceUnavailable::missing_time;
};

struct EquityDay
{
    std::chrono::sys_days day;
    Decimal equity; // at that day's settlement
};

// `days` ascend and follow a positive `deposit`; `marks` is every equity
// observation in order, settlements included, and decides the drawdown.
Performance performance(
    Decimal deposit,
    std::span<const EquityDay> days,
    std::span<const Decimal> marks,
    const PerformanceContext& context = {});

} // namespace asterion
