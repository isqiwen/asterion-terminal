#pragma once
#include "live_session.hpp"
#include "strategy_bars.hpp"
#include <asterion/base/decimal.hpp>
#include <asterion/futures/futures.hpp>
#include <asterion/strategy.pb.h>
#include <functional>
#include <map>
#include <optional>
#include <set>
#include <string>
#include <vector>

namespace asterion::trading {

struct LiveSeries
{
    struct DayStats
    {
        std::optional<Decimal> prev_open_interest;
        std::optional<Decimal> prev_settlement;
    };

    std::string symbol;
    std::vector<InstrumentId> candidates;
    std::vector<std::string> delivery_months;
    std::vector<std::string> expiry_days;
    std::size_t active_index = 0;
    std::string decided_day;
    std::optional<Decimal> pending_roll_ratio;
    std::vector<std::map<std::string, DayStats>> history;
    std::vector<std::optional<Decimal>> prev_bar_close;
};

LiveSeries make_live_series(
    const ::strategy::DominantSeries& configuration,
    const std::map<InstrumentId, std::string>& expiries);

Decimal series_roll_ratio(const LiveSeries& series, std::size_t next, const std::string& day);

std::optional<std::size_t>
most_held_month(const LiveSeries& series, const std::string& day, std::size_t first);

std::set<std::string> awaited_series_contracts(
    const ::strategy::Instance& instance,
    const std::vector<LiveSeries>& live_series,
    const std::string& day = {});

void observe_series_quote(
    const ::strategy::Instance& instance,
    std::vector<LiveSeries>& live_series,
    StrategyBars* bars,
    std::string& last_awaited_day,
    const MarketQuote& observed);

void record_series_step_bars(std::vector<LiveSeries>& live_series, const ::strategy::Bars& input);

::strategy::Bars filter_and_roll_bars(
    const ::strategy::Instance& instance,
    std::vector<LiveSeries>& live_series,
    const ::strategy::Bars& raw,
    const std::function<void(std::size_t, const std::string&)>& on_roll = {});

std::string roll_decision_for_live_day(
    const std::vector<LiveSeries>& live_series,
    LiveSession* account,
    const StrategyAuthorityPtr& authority,
    ::strategy::Decision& exec_decision);

} // namespace asterion::trading
