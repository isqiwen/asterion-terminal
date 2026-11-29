#include <asterion/futures/futures.hpp>
#include <algorithm>
#include <array>
#include <charconv>
#include <chrono>
#include <stdexcept>
#include <string_view>

namespace asterion {
namespace {

std::string ascii_upper(std::string_view text)
{
    std::string out(text);
    for (char& c : out)
        if (c >= 'a' && c <= 'z')
            c = static_cast<char>(c - 'a' + 'A');
    return out;
}

} // namespace

bool is_dated_futures_symbol(
    std::string_view venue,
    std::string_view product,
    std::string_view symbol)
{
    if (product.empty() || !symbol.starts_with(product))
        return false;
    const auto suffix = symbol.substr(product.size());
    const std::size_t expected = venue == "CZCE" ? 3U : 4U;
    if (suffix.size() != expected || !std::ranges::all_of(suffix, [](char c) {
            return c >= '0' && c <= '9';
        }))
        return false;
    const auto month = suffix.substr(expected - 2);
    return month >= "01" && month <= "12";
}

bool prohibits_natural_person_delivery_month(std::string_view venue, std::string_view product)
{
    const auto upper = ascii_upper(product);
    if (venue == "CFFEX")
        return upper == "T" || upper == "TF" || upper == "TS" || upper == "TL";
    if (venue == "INE")
        return upper != "EC";
    return true;
}

bool natural_person_open_prohibited(
    std::string_view venue,
    std::string_view product,
    std::string_view delivery_month,
    std::string_view trading_day)
{
    if (!prohibits_natural_person_delivery_month(venue, product))
        return false;
    std::string compact;
    if (trading_day.size() == 10 && trading_day[4] == '-' && trading_day[7] == '-')
        compact = std::string(trading_day.substr(0, 4)) + std::string(trading_day.substr(5, 2))
            + std::string(trading_day.substr(8, 2));
    else
        compact = std::string(trading_day);
    if (compact.size() != 8 || delivery_month.size() != 7 || delivery_month[4] != '-')
        return false;
    const auto trading_month = compact.substr(0, 4) + "-" + compact.substr(4, 2);
    if (trading_month >= delivery_month)
        return true;
    const auto upper = ascii_upper(product);
    if (venue == "INE" && (upper == "SC" || upper == "LU")) {
        int dy = 0, dm = 0, ty = 0, tm = 0, td = 0;
        std::from_chars(delivery_month.data(), delivery_month.data() + 4, dy);
        std::from_chars(delivery_month.data() + 5, delivery_month.data() + 7, dm);
        std::from_chars(compact.data(), compact.data() + 4, ty);
        std::from_chars(compact.data() + 4, compact.data() + 6, tm);
        std::from_chars(compact.data() + 6, compact.data() + 8, td);
        const int prev_y = dm == 1 ? dy - 1 : dy;
        const int prev_m = dm == 1 ? 12 : dm - 1;
        if (ty == prev_y && tm == prev_m) {
            const std::chrono::year_month_day ymd{
                std::chrono::year{ty},
                std::chrono::month{static_cast<unsigned>(tm)},
                std::chrono::day{static_cast<unsigned>(td)}
            };
            if (!ymd.ok())
                return false;
            const auto month_end =
                std::chrono::sys_days{ymd.year() / ymd.month() / std::chrono::last};
            int remaining_weekdays = 0;
            for (auto cur = std::chrono::sys_days{ymd} + std::chrono::days{1}; cur <= month_end;
                cur += std::chrono::days{1}) {
                if (std::chrono::weekday{cur}.iso_encoding() < 6)
                    ++remaining_weekdays;
            }
            return remaining_weekdays <= 8;
        }
    }
    return false;
}

void FuturesContract::validate() const
{
    instrument.validate();
    constexpr std::array<std::string_view, 6> venues{"SHFE", "DCE", "CZCE", "CFFEX", "INE", "GFEX"};
    if (std::ranges::find(venues, instrument.id.venue) == venues.end()) {
        throw std::invalid_argument(
            "futures contracts currently support SHFE / DCE / CZCE / CFFEX / INE / GFEX only");
    }
    if (product.empty() || product.size() > 8 || !std::ranges::all_of(product, [](char c) {
            return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z');
        }))
        throw std::invalid_argument("product code must consist of Latin letters");
    if (delivery_month.empty()) {
        if (instrument.id.symbol != product)
            throw std::invalid_argument(
                "contract symbol does not match product and delivery month; " "continuous or dominant aliases are not accepted");
    } else {
        if (delivery_month.size() != 7 || delivery_month[4] != '-'
            || !std::ranges::all_of(
                delivery_month.substr(0, 4) + delivery_month.substr(5),
                [](char c) {
                    return c >= '0' && c <= '9';
                })
            || delivery_month.substr(0, 4) < "1970" || delivery_month.substr(5) < "01"
            || delivery_month.substr(5) > "12") {
            throw std::invalid_argument("delivery month must be a valid YYYY-MM");
        }
        const auto suffix = instrument.id.venue == "CZCE"
            ? delivery_month.substr(3, 1) + delivery_month.substr(5)
            : delivery_month.substr(2, 2) + delivery_month.substr(5);
        if (instrument.id.symbol != product + suffix) {
            throw std::invalid_argument(
                "contract symbol does not match product and delivery month; " "continuous or dominant aliases are not accepted");
        }
    }
    if (!instrument.quantity_increment.multiple_of(Decimal::parse("1"))
        || !instrument.multiplier.multiple_of(Decimal::parse("1"))) {
        throw std::invalid_argument(
            "futures quantity increment and multiplier must be positive integers");
    }
}

bool FuturesContract::matches(const InstrumentId& id) const
{
    if (!delivery_month.empty())
        return instrument.id == id;
    return instrument.id.venue == id.venue && is_dated_futures_symbol(id.venue, product, id.symbol);
}

Instrument FuturesContract::terms_for(const InstrumentId& id) const
{
    Instrument resolved = instrument;
    resolved.id = id;
    return resolved;
}

std::string
FuturesContract::delivery_month_for(const InstrumentId& id, std::string_view trading_day) const
{
    if (!delivery_month.empty())
        return delivery_month;
    const auto suffix = id.symbol.substr(product.size());
    if (id.venue == "CZCE") {
        const int ref_year = std::stoi(std::string(trading_day.substr(0, 4)));
        const int decade = (ref_year / 10) * 10;
        int year = decade + (suffix[0] - '0');
        if (year < ref_year - 2)
            year += 10;
        else if (year > ref_year + 7)
            year -= 10;
        return std::to_string(year) + "-" + suffix.substr(1, 2);
    }
    return std::string(trading_day.substr(0, 2)) + suffix.substr(0, 2) + "-" + suffix.substr(2, 2);
}

} // namespace asterion
