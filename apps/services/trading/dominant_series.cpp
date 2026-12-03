#include "dominant_series.hpp"
#include "strategy_validation.hpp"
#include <asterion/protocol/common.hpp>
#include <algorithm>
#include <stdexcept>
#include <tuple>

namespace asterion::trading {
namespace wire = ::strategy;

LiveSeries make_live_series(
    const wire::DominantSeries& configuration,
    const std::map<InstrumentId, std::string>& expiries)
{
    LiveSeries series;
    series.symbol = series_symbol(configuration);
    for (const auto& entry : configuration.contracts()) {
        const InstrumentId id{entry.instrument().exchange(), entry.instrument().symbol()};
        series.candidates.push_back(id);
        series.delivery_months.push_back(entry.delivery_month());
        const auto exp = expiries.find(id);
        series.expiry_days.push_back(exp == expiries.end() ? std::string{} : exp->second);
    }
    series.history.resize(series.candidates.size());
    series.prev_bar_close.resize(series.candidates.size());
    return series;
}

Decimal series_roll_ratio(const LiveSeries& series, std::size_t next, const std::string& day)
{
    const auto settlement = [&](std::size_t index) {
        const auto it = series.history[index].find(day);
        if (it == series.history[index].end() || !it->second.prev_settlement)
            throw std::runtime_error("dominant roll lacks previous settlement price on " + day);
        return *it->second.prev_settlement;
    };
    return divide(settlement(next), settlement(series.active_index), Rounding::half_up);
}

namespace {

bool has_unexpired_candidate(const LiveSeries& series, const std::string& day, std::size_t first)
{
    for (std::size_t m = first; m < series.candidates.size(); ++m)
        if (!candidate_expiring(series.expiry_days, m, day))
            return true;
    return false;
}

} // namespace

std::optional<std::size_t>
most_held_month(const LiveSeries& series, const std::string& day, std::size_t first)
{
    std::optional<std::size_t> chosen;
    Decimal highest;
    for (std::size_t m = first; m < series.candidates.size(); ++m) {
        if (candidate_expiring(series.expiry_days, m, day))
            continue;
        const auto today = series.history[m].find(day);
        if (today == series.history[m].end() || !today->second.prev_open_interest)
            return std::nullopt;
        if (!chosen || *today->second.prev_open_interest > highest) {
            chosen = m;
            highest = *today->second.prev_open_interest;
        }
    }
    return chosen;
}

std::set<std::string> awaited_series_contracts(
    const wire::Instance& instance,
    const std::vector<LiveSeries>& live_series,
    const std::string& day)
{
    std::set<std::string> out;
    for (const auto& id : instance.instruments())
        out.insert(id.exchange() + "/" + id.symbol());
    for (const auto& series : live_series) {
        const auto& active = series.candidates[series.active_index];
        out.insert(active.venue + "/" + active.symbol);
        if (!day.empty()) {
            if (const auto sub = most_held_month(series, day, series.active_index + 1))
                out.insert(series.candidates[*sub].venue + "/" + series.candidates[*sub].symbol);
        }
        if (!day.empty() && day > series.decided_day) {
            for (std::size_t m = series.active_index; m < series.candidates.size(); ++m) {
                const auto today = series.history[m].find(day);
                if (!candidate_expiring(series.expiry_days, m, day)
                    && (today == series.history[m].end() || !today->second.prev_open_interest))
                    out.insert(series.candidates[m].venue + "/" + series.candidates[m].symbol);
            }
            if (const auto chosen = most_held_month(series, day, series.active_index))
                out.insert(
                    series.candidates[*chosen].venue + "/" + series.candidates[*chosen].symbol);
        }
    }
    return out;
}

void observe_series_quote(
    const wire::Instance& instance,
    std::vector<LiveSeries>& live_series,
    StrategyBars* bars,
    std::string& last_awaited_day,
    const MarketQuote& observed)
{
    if (observed.trading_day.size() != 8)
        return;
    const auto day = observed.trading_day.substr(0, 4) + "-" + observed.trading_day.substr(4, 2)
        + "-" + observed.trading_day.substr(6, 2);
    bool matched = false;
    bool awaited_changed = day != last_awaited_day;
    for (auto& series : live_series) {
        const auto found = std::ranges::find(series.candidates, observed.instrument);
        if (found == series.candidates.end())
            continue;
        matched = true;
        auto [it, inserted] =
            series.history[static_cast<std::size_t>(found - series.candidates.begin())].try_emplace(
                day);
        auto& stats = it->second;
        if (inserted)
            awaited_changed = true;
        if (observed.previous_settlement && *observed.previous_settlement > Decimal{})
            stats.prev_settlement = observed.previous_settlement;
        if (observed.open_interest && observed.open_interest_change) {
            const auto prev_oi = *observed.open_interest - *observed.open_interest_change;
            if (stats.prev_open_interest != prev_oi) {
                stats.prev_open_interest = prev_oi;
                awaited_changed = true;
            }
        }
    }
    if (matched && bars && awaited_changed) {
        last_awaited_day = day;
        bars->set_awaited(awaited_series_contracts(instance, live_series, day));
    }
}

void record_series_step_bars(std::vector<LiveSeries>& live_series, const wire::Bars& input)
{
    for (const auto& bar : input.bars()) {
        const InstrumentId id{bar.instrument().exchange(), bar.instrument().symbol()};
        for (auto& series : live_series) {
            const auto found = std::ranges::find(series.candidates, id);
            if (found != series.candidates.end()) {
                series.active_index = static_cast<std::size_t>(found - series.candidates.begin());
                series.decided_day = bar.trading_day();
                if (bar.has_close() && !bar.close().text().empty()) {
                    const auto near_px = Decimal::parse(bar.close().text());
                    series.prev_bar_close[series.active_index] = near_px;
                    if (bar.has_far_close() && !bar.far_close().text().empty()) {
                        const auto far_px = Decimal::parse(bar.far_close().text());
                        if (series.active_index + 2 == series.candidates.size()) {
                            series.prev_bar_close[series.active_index + 1] = far_px;
                        } else if (bar.has_roll_yield() && !bar.roll_yield().text().empty()) {
                            const auto target_ry = Decimal::parse(bar.roll_yield().text());
                            std::optional<std::size_t> matched;
                            for (std::size_t m = series.active_index + 1;
                                m < series.candidates.size();
                                ++m) {
                                if (annualized_roll_yield(
                                        near_px,
                                        far_px,
                                        series.delivery_months[series.active_index],
                                        series.delivery_months[m])
                                    == target_ry) {
                                    matched = matched ? std::nullopt : std::optional{m};
                                    if (!matched)
                                        break;
                                }
                            }
                            if (matched)
                                series.prev_bar_close[*matched] = far_px;
                        }
                    }
                }
            }
        }
    }
}

wire::Bars filter_and_roll_bars(
    const wire::Instance& instance,
    std::vector<LiveSeries>& live_series,
    const wire::Bars& raw,
    const std::function<void(std::size_t, const std::string&)>& on_roll)
{
    std::vector<std::tuple<std::size_t, std::string, std::size_t>> selections;
    std::vector<bool> waiting(live_series.size(), false);
    for (std::size_t s = 0; s < live_series.size(); ++s) {
        auto& series = live_series[s];
        std::string day;
        for (const auto& bar : raw.bars()) {
            const InstrumentId id{bar.instrument().exchange(), bar.instrument().symbol()};
            const auto found = std::ranges::find(series.candidates, id);
            if (found != series.candidates.end()
                && static_cast<std::size_t>(found - series.candidates.begin())
                    >= series.active_index) {
                day = bar.trading_day();
                auto& stats =
                    series
                        .history[static_cast<std::size_t>(found - series.candidates.begin())][day];
                if (bar.has_previous_open_interest())
                    stats.prev_open_interest = Decimal::parse(bar.previous_open_interest().text());
                if (bar.has_previous_settlement())
                    stats.prev_settlement = Decimal::parse(bar.previous_settlement().text());
            }
        }
        if (day.empty() || day <= series.decided_day)
            continue;
        if (!has_unexpired_candidate(series, day, series.active_index))
            throw std::runtime_error(
                "dominant series " + series.symbol + " has no unexpired candidate on " + day);
        const auto chosen = most_held_month(series, day, series.active_index);
        if (!chosen)
            waiting[s] = true;
        else
            selections.emplace_back(s, day, *chosen);
    }
    for (const auto& [s, day, chosen] : selections) {
        auto& series = live_series[s];
        if (chosen > series.active_index && !series.decided_day.empty())
            series.pending_roll_ratio = series_roll_ratio(series, chosen, day);
        series.decided_day = day;
        if (chosen == series.active_index)
            continue;
        const auto old = series.active_index;
        series.active_index = chosen;
        if (on_roll)
            on_roll(s, series.candidates[old].symbol);
    }
    wire::Bars out;
    for (const auto& fixed : instance.instruments()) {
        for (const auto& bar : raw.bars())
            if (bar.instrument().exchange() == fixed.exchange()
                && bar.instrument().symbol() == fixed.symbol())
                *out.add_bars() = bar;
    }
    for (std::size_t s = 0; s < live_series.size(); ++s) {
        auto& series = live_series[s];
        if (!waiting[s]) {
            const auto& active = series.candidates[series.active_index];
            for (const auto& bar : raw.bars()) {
                if (bar.instrument().exchange() == active.venue
                    && bar.instrument().symbol() == active.symbol) {
                    auto* added = out.add_bars();
                    *added = bar;
                    if (series.pending_roll_ratio) {
                        *added->mutable_roll_ratio() =
                            protocol::decimal(*series.pending_roll_ratio);
                        series.pending_roll_ratio.reset();
                    }
                    if (bar.has_close() && !bar.close().text().empty()
                        && series.prev_bar_close[series.active_index]) {
                        if (const auto nr = simple_return(
                                Decimal::parse(bar.close().text()),
                                *series.prev_bar_close[series.active_index]))
                            *added->mutable_near_return() = protocol::decimal(*nr);
                    }
                    if (const auto sub =
                            most_held_month(series, bar.trading_day(), series.active_index + 1)) {
                        const auto& far = series.candidates[*sub];
                        for (const auto& far_bar : raw.bars()) {
                            if (far_bar.instrument().exchange() == far.venue
                                && far_bar.instrument().symbol() == far.symbol
                                && far_bar.has_close() && !far_bar.close().text().empty()
                                && bar.has_close() && !bar.close().text().empty()) {
                                const auto far_px = Decimal::parse(far_bar.close().text());
                                *added->mutable_far_close() = far_bar.close();
                                if (const auto ry = annualized_roll_yield(
                                        Decimal::parse(bar.close().text()),
                                        far_px,
                                        series.delivery_months[series.active_index],
                                        series.delivery_months[*sub])) {
                                    *added->mutable_roll_yield() = protocol::decimal(*ry);
                                }
                                if (series.prev_bar_close[*sub]) {
                                    if (const auto fr =
                                            simple_return(far_px, *series.prev_bar_close[*sub]))
                                        *added->mutable_far_return() = protocol::decimal(*fr);
                                }
                                break;
                            }
                        }
                    }
                }
            }
        }
        for (const auto& bar : raw.bars()) {
            if (!bar.has_close() || bar.close().text().empty())
                continue;
            const InstrumentId id{bar.instrument().exchange(), bar.instrument().symbol()};
            const auto found = std::ranges::find(series.candidates, id);
            if (found != series.candidates.end()) {
                series.prev_bar_close[static_cast<std::size_t>(found - series.candidates.begin())] =
                    Decimal::parse(bar.close().text());
            }
        }
    }
    return out;
}

std::string roll_decision_for_live_day(
    const std::vector<LiveSeries>& live_series,
    LiveSession* account,
    const StrategyAuthorityPtr& authority,
    wire::Decision& exec_decision)
{
    if (!exec_decision.ready())
        return {};
    std::vector<std::pair<std::size_t, std::size_t>> rolls;
    for (std::size_t s = 0; s < live_series.size(); ++s) {
        const auto& series = live_series[s];
        std::string live_day;
        for (std::size_t m = series.active_index; m < series.history.size(); ++m)
            if (!series.history[m].empty() && series.history[m].rbegin()->first > live_day)
                live_day = series.history[m].rbegin()->first;
        if (live_day.empty() || live_day <= series.decided_day)
            continue;
        if (!has_unexpired_candidate(series, live_day, series.active_index))
            throw std::runtime_error(
                "dominant series " + series.symbol + " has no unexpired candidate on " + live_day);
        const auto chosen = most_held_month(series, live_day, series.active_index);
        if (!chosen) {
            exec_decision.clear_targets();
            exec_decision.set_ready(false);
            return "target withheld: missing previous-day open interest for " + series.symbol
                + " on " + live_day;
        }
        if (*chosen > series.active_index) {
            (void)series_roll_ratio(series, *chosen, live_day);
            rolls.emplace_back(s, *chosen);
        }
    }
    for (const auto& [s, chosen] : rolls) {
        const auto& series = live_series[s];
        const auto& from = series.candidates[series.active_index];
        const auto& to = series.candidates[chosen];
        account->roll_strategy_series(authority, s, to).get();
        for (auto& target : *exec_decision.mutable_targets())
            if (target.instrument().exchange() == from.venue
                && target.instrument().symbol() == from.symbol) {
                target.mutable_instrument()->set_exchange(to.venue);
                target.mutable_instrument()->set_symbol(to.symbol);
            }
    }
    return {};
}

} // namespace asterion::trading
