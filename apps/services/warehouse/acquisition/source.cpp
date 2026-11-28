#include "source.hpp"
#include <array>
#include <algorithm>
#include <cstdio>
#include <regex>

namespace asterion::warehouse::acquisition {

void check_stop(std::stop_token stop)
{
    if (stop.stop_requested())
        throw SourceError("cancelled", "acquisition cancelled");
}

std::int64_t observation_time()
{
    return std::chrono::duration_cast<std::chrono::milliseconds>(
        std::chrono::system_clock::now().time_since_epoch())
        .count();
}

std::chrono::sys_days day_of(std::string_view text)
{
    const std::string value(text);
    static const std::regex syntax("[0-9]{4}-[0-9]{2}-[0-9]{2}");
    if (!std::regex_match(value, syntax))
        throw std::invalid_argument("date must be YYYY-MM-DD");
    const std::chrono::year_month_day day{
        std::chrono::year(std::stoi(value.substr(0, 4))),
        std::chrono::month(std::stoi(value.substr(5, 2))),
        std::chrono::day(std::stoi(value.substr(8, 2)))
    };
    if (!day.ok() || day.year() == std::chrono::year(0))
        throw std::invalid_argument("invalid calendar date");
    return std::chrono::sys_days(day);
}

std::string day_text(std::chrono::sys_days value)
{
    const std::chrono::year_month_day day(value);
    std::array<char, 16> text{};
    std::snprintf(
        text.data(),
        text.size(),
        "%04d-%02u-%02u",
        int(day.year()),
        unsigned(day.month()),
        unsigned(day.day()));
    return text.data();
}

void require_exchange(std::string_view exchange)
{
    constexpr std::array exchanges{"SHFE", "DCE", "CZCE", "CFFEX", "INE", "GFEX"};
    if (std::find(exchanges.begin(), exchanges.end(), exchange) == exchanges.end())
        throw std::invalid_argument("unknown futures exchange");
}

void require_contract(std::string_view contract)
{
    static const std::regex syntax("([A-Z]+)/[a-z]{1,3}/[0-9]{4}-[0-9]{2}");
    const std::string value(contract);
    if (!std::regex_match(value, syntax))
        throw std::invalid_argument("contract must be EXCHANGE/product/YYYY-MM");
    require_exchange(value.substr(0, value.find('/')));
    day_of(value.substr(value.rfind('/') + 1) + "-01");
}

std::string product_of(const std::string& contract)
{
    const auto first = contract.find('/'), last = contract.rfind('/');
    return contract.substr(first + 1, last - first - 1);
}

std::optional<std::string>
contract_of(const std::string& exchange, const std::string& code, const std::string& day)
{
    static const std::regex syntax("([A-Za-z]{1,3})([0-9]{3,4})");
    std::smatch match;
    if (!std::regex_match(code, match, syntax))
        return {};
    auto product = match[1].str(), digits = match[2].str();
    std::transform(product.begin(), product.end(), product.begin(), [](unsigned char c) {
        return std::tolower(c);
    });
    int year;
    if (digits.size() == 4)
        year = 2000 + std::stoi(digits.substr(0, 2));
    else {
        year = std::stoi(day.substr(0, 4)) - 1;
        while (year % 10 != digits[0] - '0')
            ++year;
    }
    const auto identity = exchange + "/" + product + "/" + std::to_string(year) + "-"
        + digits.substr(digits.size() - 2);
    require_contract(identity);
    return identity;
}

Budget::Budget(unsigned capacity, std::chrono::milliseconds window)
    : capacity_(capacity),
      window_(window)
{
    if (!capacity || capacity > 500)
        throw std::invalid_argument("request limit must be 1 to 500");
}

void Budget::acquire(std::stop_token stop)
{
    std::unique_lock lock(mutex_);
    for (;;) {
        check_stop(stop);
        const auto now = std::chrono::steady_clock::now();
        while (!sent_.empty() && now - sent_.front() >= window_)
            sent_.pop_front();
        if (sent_.size() < capacity_) {
            sent_.push_back(now);
            return;
        }
        changed_.wait_until(lock, stop, sent_.front() + window_, [] {
            return false;
        });
    }
}

std::vector<CalendarDay> Source::calendar(const std::string&, int)
{
    throw SourceError("unsupported", "source does not provide calendars");
}

std::vector<Contract> Source::contracts(const std::string&)
{
    throw SourceError("unsupported", "source does not provide contracts");
}

std::vector<ContractDates> Source::contract_dates(const std::string&)
{
    throw SourceError("unsupported", "source does not provide contract dates");
}

std::vector<DailyBar> Source::daily(const std::string&, const std::string&)
{
    throw SourceError("unsupported", "source does not provide daily bars");
}

std::vector<MinuteBar> Source::minutes(const std::string&, const std::string&)
{
    throw SourceError("unsupported", "source does not provide minutes");
}

std::vector<Settlement> Source::settlement(const std::string&, const std::string&)
{
    throw SourceError("unsupported", "source does not provide settlement parameters");
}

std::vector<PriceTick> Source::price_ticks(const std::string&, const std::string&)
{
    throw SourceError("unsupported", "source does not provide historical price ticks");
}

std::vector<WarehouseReceipt> Source::warehouse_receipts(const std::string&, const std::string&)
{
    throw SourceError("unsupported", "source does not provide warehouse receipts");
}

std::vector<MemberPosition> Source::member_positions(const std::string&, const std::string&)
{
    throw SourceError("unsupported", "source does not provide member positions");
}

std::vector<Inventory> Source::inventory(const std::string&, const std::string&)
{
    throw SourceError("unsupported", "source does not provide inventories");
}

} // namespace asterion::warehouse::acquisition
