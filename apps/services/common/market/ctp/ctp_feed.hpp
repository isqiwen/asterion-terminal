#pragma once
#include <asterion/system/thread_pool.hpp>
#include <asterion/futures/live_market.hpp>
#include <filesystem>
#include <map>
#include <memory>
#include <variant>

namespace asterion::ctp {

struct Configuration
{
    std::string front, broker, user, password;
};

void validate_instruments(const std::vector<InstrumentId>&);
std::optional<Decimal> price(double value);
std::optional<Decimal> traded_price(double value);
// An amount in yuan, to the fen.
Decimal money(double value);
std::optional<Decimal> open_interest_change(double current, double previous);
MarketDepthLevel depth_level(double price, int quantity);
// UpdateTime on the Beijing civil day nearest to receipt.
std::int64_t source_time(const std::string& time, int millisecond, std::int64_t received_ms);
bool valid_trading_day(std::string_view day);
std::string next_weekday_trading_day(std::string_view day);
bool czce_night_of_session(
    std::string_view venue,
    std::string_view day,
    std::string_view time,
    std::int64_t received_ms);
std::string resolve_quote_trading_day(
    std::string_view venue,
    std::string_view tick_day,
    std::string_view update_time,
    std::string_view session_day,
    std::int64_t received_ms);
// CTP reports CZCE AveragePrice per unit and other exchanges as turnover /
// volume, which includes the contract multiplier.
std::optional<Decimal>
average_price(double value, const std::string& venue, std::optional<int> multiplier);

// CTP front/core maintenance & settlement synchronization codes (not credential rejections):
// 6 = not logged in yet, 7 = not initialized, 8 = front inactive, 90 = synchronizing instruments/settlement.
inline constexpr bool is_transient_ctp_error(int code) noexcept
{
    return code == 6 || code == 7 || code == 8 || code == 90;
}

// A change of the connection, in its place among the quotes.
struct FeedStatus
{
    MarketPhase phase = MarketPhase::disconnected;
    int error_code = 0;
};

using FeedEvent = std::variant<FeedStatus, MarketQuoteObservation, MarketSubscription>;

struct FeedEvents
{
    std::vector<FeedEvent> events;
    // SDK callbacks were dropped: the stream is incomplete and never recovers in place.
    bool failed = false;
    // True when poll() hit its per-call batch cap and more callbacks may be queued.
    bool more = false;
};

class Feed final
{
public:
    // The shared SDK executor has exactly one worker and outlives this adapter.
    Feed(
        ThreadPool& sdk_owner,
        const std::filesystem::path& library,
        const std::filesystem::path& flow);
    ~Feed();
    void start();
    void stop() noexcept;
    void connect(Configuration config, const std::vector<InstrumentId>& instruments);
    // All public state operations belong to one owner. SDK callbacks only enqueue;
    // poll applies at most 1,024 of them and returns every change since the last
    // poll, in order.
    FeedEvents poll();
    void subscribe(const std::vector<InstrumentId>& instruments);
    // Contract multipliers from the trading catalog; required to normalize
    // non-CZCE average prices. Unknown contracts report no average price.
    void set_multipliers(std::map<InstrumentId, int> multipliers);
    // Subscribes again only the contracts the provider refused.
    void retry_failed_subscriptions();
    std::uint32_t failed_subscriptions() const;
    LiveMarketSnapshot snapshot(
        std::optional<std::uint64_t> after = {},
        std::span<const InstrumentId> forced = {},
        std::span<const InstrumentId> only = {}) const;
    MarketPhase phase() const;
    void disconnect();

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

} // namespace asterion::ctp
