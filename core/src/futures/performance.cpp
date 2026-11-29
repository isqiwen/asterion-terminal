#include <asterion/futures/performance.hpp>
#include <algorithm>
#include <cmath>
#include <stdexcept>
#include <vector>

namespace asterion {
namespace {

// Subtract before converting, so small changes of large balances survive.
long double change(Decimal from, Decimal to)
{
    const auto a = static_cast<std::uint64_t>(from.raw());
    const auto b = static_cast<std::uint64_t>(to.raw());
    const auto diff =
        to >= from ? static_cast<long double>(b - a) : -static_cast<long double>(a - b);
    return diff / static_cast<long double>(from.raw());
}

} // namespace

std::string_view performance_unavailable_name(PerformanceUnavailable reason)
{
    switch (reason) {
        case PerformanceUnavailable::none:
            return "available";
        case PerformanceUnavailable::missing_time:
            return "source_time_not_recorded";
        case PerformanceUnavailable::non_positive_duration:
            return "non_positive_observation_duration";
        case PerformanceUnavailable::insufficient_periods:
            return "fewer_than_two_complete_returns";
        case PerformanceUnavailable::non_positive_equity:
            return "non_positive_equity_path";
        case PerformanceUnavailable::missing_annual_periods:
            return "annual_periods_not_configured";
        case PerformanceUnavailable::missing_risk_free:
            return "risk_free_not_configured";
        case PerformanceUnavailable::zero_deviation:
            return "constant_returns";
        case PerformanceUnavailable::zero_drawdown:
            return "no_drawdown";
        case PerformanceUnavailable::numerical_overflow:
            return "non_finite_statistic";
        case PerformanceUnavailable::shorter_than_one_year:
            return "observation_shorter_than_one_year";
    }
    throw std::logic_error("unknown performance availability reason");
}

Performance performance(
    Decimal deposit,
    std::span<const EquityDay> days,
    std::span<const Decimal> marks,
    const PerformanceContext& context)
{
    if (deposit <= Decimal{} || days.empty())
        throw std::invalid_argument("performance needs a positive deposit and at least one day");
    if (context.begin_ns.has_value() != context.end_ns.has_value()
        || (context.begin_ns && (*context.begin_ns < 0 || *context.end_ns < *context.begin_ns))
        || (context.annual_periods
            && (!std::isfinite(*context.annual_periods) || *context.annual_periods <= 0)))
        throw std::invalid_argument("invalid explicit performance context");
    for (std::size_t i = 1; i < days.size(); ++i)
        if (days[i].day <= days[i - 1].day)
            throw std::invalid_argument("performance days must ascend");
    Performance result{};
    result.context = context;
    result.trading_days = days.size();
    result.total_return = static_cast<double>(change(deposit, days.back().equity));
    auto peak = deposit;
    long double drawdown = 0;
    for (const auto equity : marks) {
        peak = std::max(peak, equity);
        drawdown = std::max(drawdown, -change(peak, equity));
    }
    result.max_drawdown = static_cast<double>(drawdown);
    std::vector<long double> returns;
    auto previous = deposit;
    bool positive = true;
    std::size_t winning = 0;
    for (std::size_t i = 0; i < days.size(); ++i) {
        const auto& day = days[i];
        winning += day.equity > previous;
        if (positive && (i || context.opening_is_full_period))
            returns.push_back(change(previous, day.equity));
        previous = day.equity;
        positive = positive && previous > Decimal{};
    }
    result.return_periods = returns.size();
    result.winning_days = static_cast<double>(winning) / static_cast<double>(days.size());
    if (!positive) {
        result.annual_return_reason = result.annual_volatility_reason = result.sharpe_reason =
            result.calmar_reason = PerformanceUnavailable::non_positive_equity;
        return result;
    }
    if (context.begin_ns) {
        const auto elapsed = *context.end_ns - *context.begin_ns;
        const long double years =
            static_cast<long double>(elapsed) / 1000000000.0L / performance_year_seconds;
        result.short_calendar_span = elapsed && elapsed < performance_annual_span_ns;
        if (!elapsed)
            result.annual_return_reason = PerformanceUnavailable::non_positive_duration;
        // A return over less than a year is not annualized: compounding a short
        // span to a year turns days of noise into meaningless magnitudes.
        else if (result.short_calendar_span)
            result.annual_return_reason = PerformanceUnavailable::shorter_than_one_year;
        else {
            const auto relative = change(deposit, days.back().equity);
            // Small changes need log1p; a very large loss must not round its positive growth to zero.
            const auto log_growth = std::abs(relative) < 0.5L
                ? std::log1p(relative)
                : std::log(
                      static_cast<long double>(days.back().equity.raw())
                      / static_cast<long double>(deposit.raw()));
            // About a year of Decimal-bounded growth keeps the rate finite.
            result.annual_return = static_cast<double>(std::expm1(log_growth / years));
            result.annual_return_reason = PerformanceUnavailable::none;
        }
    }
    if (returns.size() < 2)
        result.annual_volatility_reason = result.sharpe_reason =
            PerformanceUnavailable::insufficient_periods;
    else if (!context.annual_periods)
        result.annual_volatility_reason = result.sharpe_reason =
            PerformanceUnavailable::missing_annual_periods;
    else {
        long double mean = 0, squares = 0;
        for (const auto value : returns)
            mean += value;
        mean /= static_cast<long double>(returns.size());
        for (const auto value : returns)
            squares += (value - mean) * (value - mean);
        const auto deviation = std::sqrt(squares / static_cast<long double>(returns.size() - 1));
        const auto scaling = std::sqrt(static_cast<long double>(*context.annual_periods));
        const auto volatility = static_cast<double>(deviation * scaling);
        if (std::isfinite(volatility)) {
            result.annual_volatility = volatility;
            result.annual_volatility_reason = PerformanceUnavailable::none;
        } else
            result.annual_volatility_reason = PerformanceUnavailable::numerical_overflow;
        if (!context.explicitly_zero_risk_free)
            result.sharpe_reason = PerformanceUnavailable::missing_risk_free;
        else if (deviation == 0)
            result.sharpe_reason = PerformanceUnavailable::zero_deviation;
        else {
            const auto ratio = static_cast<double>(mean / deviation * scaling);
            if (std::isfinite(ratio)) {
                result.sharpe = ratio;
                result.sharpe_reason = PerformanceUnavailable::none;
            } else
                result.sharpe_reason = PerformanceUnavailable::numerical_overflow;
        }
    }
    if (!result.annual_return)
        result.calmar_reason = result.annual_return_reason;
    else if (drawdown == 0)
        result.calmar_reason = PerformanceUnavailable::zero_drawdown;
    else {
        const auto ratio = *result.annual_return / result.max_drawdown;
        if (std::isfinite(ratio)) {
            result.calmar = ratio;
            result.calmar_reason = PerformanceUnavailable::none;
        } else
            result.calmar_reason = PerformanceUnavailable::numerical_overflow;
    }
    return result;
}

} // namespace asterion
