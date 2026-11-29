#pragma once
#include <asterion/futures/live_market.hpp>
#include <deque>
#include <map>
#include <optional>
#include <string>
#include <utility>
#include <vector>

namespace asterion {

// Half-open Beijing clock ranges; a close before its open denotes a night crossing midnight.
const std::vector<std::pair<int, int>>& trading_sessions(const InstrumentId& instrument);
std::int64_t minute_bucket_ms(const InstrumentId& instrument, std::int64_t source_ms);

// One-minute bar aggregated from received quote observations. Volume is the
// difference of cumulative provider volume; a trading day's first quote
// counts its whole volume when the day before was observed without a gap,
// and none when observation begins in mid-day or after a gap. Trading's one-minute strategy bars agree.
struct MinuteBar
{
    std::int64_t start_ms = 0;
    Decimal open, high, low, close;
    std::int64_t volume = 0;
    std::optional<Decimal> average_price, open_interest;
    // Observation may have missed part of this minute: it began inside the
    // minute, or observations were lost during or just before it.
    bool partial = false;
};

struct IntradaySeries
{
    InstrumentId instrument;
    std::string trading_day;
    // Where observation of this trading day began; earlier minutes are unknown.
    std::int64_t first_observation_ms = 0;
    // Observations were lost after first_observation_ms.
    bool interrupted = false;
    std::optional<Decimal> previous_settlement;
    std::vector<MinuteBar> bars;
};

// Builds the current trading day's minute bars and one-minute price change per
// instrument from ordered observations. It never invents observations; gaps
// are reported, not filled.
class IntradayBars
{
public:
    void observe(const MarketQuote& quote);
    void mark_unordered(const InstrumentId& instrument);
    // Marks every series as incomplete after a lost observation,
    // and its current and next bar as partial.
    void interrupt();
    std::optional<IntradaySeries> series(const InstrumentId& instrument) const;
    // The series in place, valid until the next observe or interrupt.
    const IntradaySeries* find(const InstrumentId& instrument) const;
    // Percent change of last price versus the latest observation at least 60 s
    // older in the same trading day, rounded half-even to 8 places.
    std::optional<Decimal> change_1m_percent(const InstrumentId& instrument) const;

    // Independent of the provider snapshot cursor: aggregation can finish later.
    std::uint64_t revision() const
    {
        return revision_;
    }

    std::vector<InstrumentId> changed_after(std::uint64_t revision) const;

private:
    struct State
    {
        IntradaySeries series;
        std::int64_t cumulative_volume = 0;
        std::deque<std::pair<std::int64_t, Decimal>> recent;
        std::uint64_t revision = 0;
        // Observations were lost since the last one; the next bar is partial.
        bool lost = false;
        bool continued = false;
        const std::vector<std::pair<int, int>>* sessions = nullptr;
    };

    std::map<InstrumentId, State> states_;
    std::uint64_t revision_ = 0;
};

} // namespace asterion
