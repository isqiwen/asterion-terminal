#include "strategy_validation.hpp"
#include "strategy_execution.hpp"
#include <asterion/futures/futures.hpp>
#include <asterion/futures/history_identity.hpp>
#include <asterion/system/process/artifact.hpp>
#include <google/protobuf/util/json_util.h>
#include <algorithm>
#include <cctype>
#include <chrono>
#include <cmath>
#include <fstream>
#include <iterator>
#include <limits>
#include <regex>
#include <set>

namespace asterion::trading {
namespace fs = std::filesystem;
namespace wire = ::strategy;

namespace {

int delivery_months(const std::string& month)
{
    const auto dash = month.find('-');
    return std::stoi(month.substr(0, dash)) * 12 + std::stoi(month.substr(dash + 1));
}

std::optional<std::chrono::sys_days> parse_iso_day(const std::string& day)
{
    if (day.size() != 10 || day[4] != '-' || day[7] != '-')
        return std::nullopt;
    for (std::size_t i : {0U, 1U, 2U, 3U, 5U, 6U, 8U, 9U})
        if (!std::isdigit(static_cast<unsigned char>(day[i])))
            return std::nullopt;
    const int y = std::stoi(day.substr(0, 4));
    const auto m = static_cast<unsigned>(std::stoi(day.substr(5, 2)));
    const auto d = static_cast<unsigned>(std::stoi(day.substr(8, 2)));
    const std::chrono::year_month_day ymd{
        std::chrono::year{y},
        std::chrono::month{m},
        std::chrono::day{d}
    };
    if (!ymd.ok())
        return std::nullopt;
    return std::chrono::sys_days{ymd};
}

std::string lower_product_prefix(const std::string& symbol)
{
    std::string out;
    for (unsigned char c : symbol) {
        if (!std::isalpha(c))
            break;
        out.push_back(static_cast<char>(std::tolower(c)));
    }
    return out;
}

int instance_slot(const wire::Instance& instance, const ::common::Instrument& id)
{
    for (int i = 0; i < instance.instruments_size(); ++i)
        if (instance.instruments(i).exchange() == id.exchange()
            && instance.instruments(i).symbol() == id.symbol())
            return i;
    for (int s = 0; s < instance.series_size(); ++s)
        for (const auto& candidate : instance.series(s).contracts())
            if (candidate.instrument().exchange() == id.exchange()
                && candidate.instrument().symbol() == id.symbol())
                return instance.instruments_size() + s;
    return -1;
}

} // namespace

std::string read_strategy_file(const fs::path& path, std::size_t limit)
{
    if (!fs::is_regular_file(path) || fs::is_symlink(path) || fs::file_size(path) > limit)
        throw std::invalid_argument("missing or invalid strategy file: " + path.string());
    std::ifstream input(path, std::ios::binary);
    return {std::istreambuf_iterator<char>(input), {}};
}

std::string proto_to_json(const google::protobuf::Message& message)
{
    std::string result;
    if (!google::protobuf::util::MessageToJsonString(message, &result).ok())
        throw std::runtime_error("cannot encode strategy description");
    return result;
}

void validate_package_identity(const std::string& name, const std::string& version)
{
    const std::regex component("[A-Za-z0-9][A-Za-z0-9._-]{0,63}");
    if (!std::regex_match(name, component) || !std::regex_match(version, component))
        throw std::invalid_argument(
            "package name and version must be 1-64 letters, digits, dots, underscores or hyphens, beginning with a letter or digit");
}

void validate_strategy_package(const wire::Package& package)
{
    const auto& m = package.manifest();
    validate_package_identity(m.name(), m.version());
    if (m.runtime() != "python3.12-numpy2.3.5-scipy1.17.1")
        throw std::invalid_argument("unsupported strategy runtime: " + m.runtime());
    const std::regex entry(
        "[A-Za-z_][A-Za-z0-9_]*(\\.[A-Za-z_][A-Za-z0-9_]*)*:[A-Za-z_][A-Za-z0-9_]*");
    if (!std::regex_match(m.entry(), entry))
        throw std::invalid_argument("strategy entry must be module:Class");
    if (m.files_size() < 1 || m.files_size() > 64 || m.files_size() != package.files_size()
        || package.ByteSizeLong() > 600 * 1024)
        throw std::invalid_argument(
            "a strategy package has 1-64 Python files, at most 512 KiB of code");
    const std::regex path("([A-Za-z_][A-Za-z0-9_]*/)*[A-Za-z_][A-Za-z0-9_]*\\.py");
    std::set<std::string> names;
    std::size_t bytes = 0;
    for (int i = 0; i < m.files_size(); ++i) {
        const auto& name = m.files(i);
        if (!std::regex_match(name, path) || name.starts_with("asterion")
            || !names.insert(name).second || package.files(i).path() != name)
            throw std::invalid_argument("invalid or duplicate strategy source path: " + name);
        bytes += package.files(i).content().size();
    }
    if (bytes > 512 * 1024)
        throw std::invalid_argument("strategy source exceeds 512 KiB");
    auto module = m.entry().substr(0, m.entry().find(':'));
    std::replace(module.begin(), module.end(), '.', '/');
    if (!names.contains(module + ".py"))
        throw std::invalid_argument("strategy entry is not included in package files");
    static const std::set<std::string_view> known_fields{
        "open",
        "high",
        "low",
        "close",
        "volume",
        "open_interest",
        "roll_yield",
        "far_close",
        "near_return",
        "far_return",
        "receipt_volume",
        "member_long",
        "member_short",
        "inventory_total"
    };
    std::set<std::string> seen_fields;
    for (const auto& field : m.required_fields()) {
        if (!known_fields.contains(field) || !seen_fields.insert(field).second)
            throw std::invalid_argument("invalid or duplicate required strategy field: " + field);
    }
}

void validate_strategy_inputs(const wire::Manifest& manifest, const wire::Instance& instance)
{
    static const std::set<std::string_view>
        term_fields{"roll_yield", "far_close", "near_return", "far_return"};
    static const std::set<std::string_view>
        fundamental_fields{"receipt_volume", "member_long", "member_short", "inventory_total"};
    const bool has_daily_pit_warmup =
        instance.period() == ::common::PERIOD_DAY && instance.has_warmup();
    std::vector<std::string> missing_fundamentals, missing_term;
    for (const auto& field : manifest.required_fields()) {
        if (fundamental_fields.contains(field) && !has_daily_pit_warmup)
            missing_fundamentals.push_back(field);
        else if (term_fields.contains(field) && instance.instruments_size() > 0)
            missing_term.push_back(field);
    }
    auto join = [](const std::vector<std::string>& items) {
        std::string out;
        for (std::size_t i = 0; i < items.size(); ++i) {
            if (i > 0)
                out += ", ";
            out += items[i];
        }
        return out;
    };
    if (!missing_fundamentals.empty())
        throw std::invalid_argument(
            "strategy requires live fundamental fields not provided by Trading: "
            + join(missing_fundamentals));
    if (!missing_term.empty())
        throw std::invalid_argument(
            "strategy requires dominant-series fields not available on fixed contracts: "
            + join(missing_term));
}

std::optional<Decimal> annualized_roll_yield(
    Decimal near_price,
    Decimal far_price,
    const std::string& near_month,
    const std::string& far_month)
{
    const int gap = delivery_months(far_month) - delivery_months(near_month);
    if (gap <= 0 || near_price <= Decimal{} || far_price <= Decimal{})
        return std::nullopt;
    const double value = 12.0
        * std::log(static_cast<double>(near_price.raw()) / static_cast<double>(far_price.raw()))
        / static_cast<double>(gap);
    if (!std::isfinite(value))
        return std::nullopt;
    const double scaled = value * 1e8;
    if (scaled < static_cast<double>(std::numeric_limits<std::int64_t>::min())
        || scaled > static_cast<double>(std::numeric_limits<std::int64_t>::max()))
        return std::nullopt;
    return Decimal::from_raw(std::llround(scaled));
}

std::optional<Decimal> simple_return(Decimal current, Decimal previous)
{
    if (current <= Decimal{} || previous <= Decimal{})
        return std::nullopt;
    return divide(current - previous, previous, Rounding::half_up);
}

std::string warmup_digest(const wire::Warmup& warmup)
{
    std::string canonical;
    for (const auto& batch : warmup.bars()) {
        canonical += "batch\n";
        for (const auto& bar : batch.bars()) {
            canonical += bar.trading_day() + "|" + std::to_string(bar.end_ms()) + "|"
                + bar.instrument().exchange() + "/" + bar.instrument().symbol() + "|"
                + bar.open().text() + "|" + bar.high().text() + "|" + bar.low().text() + "|"
                + bar.close().text() + "|" + std::to_string(bar.volume()) + "|"
                + bar.open_interest().text()
                + (bar.has_roll_ratio() ? "|" + bar.roll_ratio().text() : "")
                + (bar.has_roll_yield() ? "|ry=" + bar.roll_yield().text() : "")
                + (bar.has_far_close() ? "|fc=" + bar.far_close().text() : "")
                + (bar.has_near_return() ? "|nr=" + bar.near_return().text() : "")
                + (bar.has_far_return() ? "|fr=" + bar.far_return().text() : "")
                + (bar.has_receipt_volume() ? "|rv=" + bar.receipt_volume().text() : "")
                + (bar.has_member_long() ? "|ml=" + bar.member_long().text() : "")
                + (bar.has_member_short() ? "|ms=" + bar.member_short().text() : "")
                + (bar.has_inventory_total() ? "|inv=" + bar.inventory_total().text() : "") + "\n";
        }
    }
    for (const auto& snap : warmup.pit_snapshots()) {
        canonical += "pit|" + snap.exchange() + "/" + snap.product()
            + "|rv=" + (snap.has_receipt_volume() ? snap.receipt_volume().text() : "") + "@"
            + snap.receipt_day() + "@" + std::to_string(snap.receipt_available_ms())
            + "|ml=" + (snap.has_member_long() ? snap.member_long().text() : "")
            + "@ms=" + (snap.has_member_short() ? snap.member_short().text() : "") + "@"
            + snap.member_day() + "@" + std::to_string(snap.member_available_ms())
            + "|inv=" + (snap.has_inventory_total() ? snap.inventory_total().text() : "") + "@"
            + snap.inventory_day() + "@" + std::to_string(snap.inventory_available_ms()) + "\n";
    }
    return sha256_bytes(canonical);
}

void apply_pit_snapshots(const wire::Warmup& warmup, wire::Bars& bars)
{
    if (warmup.pit_snapshots_size() == 0)
        return;
    for (auto& bar : *bars.mutable_bars()) {
        const auto prod = lower_product_prefix(bar.instrument().symbol());
        const wire::PitProductSnapshot* snap = nullptr;
        for (const auto& candidate : warmup.pit_snapshots()) {
            if (candidate.exchange() == bar.instrument().exchange()
                && candidate.product() == prod) {
                snap = &candidate;
                break;
            }
        }
        if (!snap)
            continue;
        const auto bar_day = parse_iso_day(bar.trading_day());
        if (!bar_day)
            continue;
        const auto end_ms = bar.end_ms();
        if (!bar.has_receipt_volume() && snap->has_receipt_volume()
            && end_ms >= snap->receipt_available_ms()) {
            if (const auto r_day = parse_iso_day(snap->receipt_day());
                r_day && (*bar_day - *r_day).count() <= 14)
                *bar.mutable_receipt_volume() = snap->receipt_volume();
        }
        if ((!bar.has_member_long() || !bar.has_member_short()) && !snap->member_day().empty()
            && end_ms >= snap->member_available_ms()) {
            if (const auto m_day = parse_iso_day(snap->member_day());
                m_day && (*bar_day - *m_day).count() <= 14) {
                if (!bar.has_member_long() && snap->has_member_long())
                    *bar.mutable_member_long() = snap->member_long();
                if (!bar.has_member_short() && snap->has_member_short())
                    *bar.mutable_member_short() = snap->member_short();
            }
        }
        if (!bar.has_inventory_total() && snap->has_inventory_total()
            && end_ms >= snap->inventory_available_ms()) {
            if (const auto i_day = parse_iso_day(snap->inventory_day());
                i_day && (*bar_day - *i_day).count() <= 21)
                *bar.mutable_inventory_total() = snap->inventory_total();
        }
    }
}

std::string series_symbol(const wire::DominantSeries& series)
{
    std::string lower = series.product();
    std::ranges::transform(lower, lower.begin(), [](unsigned char c) {
        return static_cast<char>(std::tolower(c));
    });
    return series.exchange() + "/" + lower;
}

bool candidate_expiring(
    const std::vector<std::string>& expiries,
    std::size_t index,
    const std::string& day)
{
    if (index >= expiries.size() || expiries[index].empty() || day < expiries[index])
        return false;
    if (day > expiries[index])
        return true;
    for (std::size_t later = index + 1; later < expiries.size(); ++later)
        if (expiries[later].empty() || expiries[later] > day)
            return true;
    return false;
}

void validate_strategy_instance(const wire::Instance& instance)
{
    validate_package_identity(instance.id(), "instance");
    validate_package_identity(instance.package_name(), instance.package_version());
    const auto total_symbols = instance.instruments_size() + instance.series_size();
    if (total_symbols < 1 || static_cast<std::size_t>(total_symbols) > max_portfolio_contracts)
        throw std::invalid_argument("a strategy instance selects 1-64 native contracts");
    std::set<std::string> contracts, series_keys;
    const std::regex exchange("SHFE|INE|DCE|CZCE|CFFEX|GFEX"), symbol("[A-Za-z]+[0-9]{3,4}");
    for (const auto& value : instance.instruments()) {
        const auto name = value.exchange() + "/" + value.symbol();
        if (!std::regex_match(value.exchange(), exchange)
            || !std::regex_match(value.symbol(), symbol) || !contracts.insert(name).second)
            throw std::invalid_argument("invalid or duplicate native contract: " + name);
    }
    for (const auto& series : instance.series()) {
        if (!std::regex_match(series.exchange(), exchange) || series.product().empty()
            || series.contracts_size() < 2)
            throw std::invalid_argument(
                "dominant series requires an exchange, product and at least 2 contracts");
        const auto key = series_symbol(series);
        if (!series_keys.insert(key).second)
            throw std::invalid_argument("duplicate dominant series: " + key);
        std::string previous_month;
        for (const auto& entry : series.contracts()) {
            const auto& id = entry.instrument();
            const auto name = id.exchange() + "/" + id.symbol();
            if (id.exchange() != series.exchange() || !contracts.insert(name).second)
                throw std::invalid_argument("invalid or duplicate series contract: " + name);
            FuturesContract{
                {{id.exchange(), id.symbol()},
                    "CNY",
                    Decimal::parse("1"),
                    Decimal::parse("1"),
                    Decimal::parse("1")},
                series.product(),
                entry.delivery_month()
            }
                .validate();
            if (!previous_month.empty() && entry.delivery_month() <= previous_month)
                throw std::invalid_argument(
                    "dominant series contracts must be in ascending delivery-month order");
            previous_month = entry.delivery_month();
        }
    }
    if (instance.period() == ::common::PERIOD_UNSPECIFIED
        || instance.period() > ::common::PERIOD_DAY)
        throw std::invalid_argument("strategy bars are daily or of 1 to 60 minutes");
    if (instance.has_weight_limits()
        && (!instance.weight_limits().has_gross() || !instance.weight_limits().has_net()))
        throw std::invalid_argument(
            "strategy weight budget requires explicit gross and net limits");
    if (instance.has_execution()) {
        (void)normalize_execution_options(
            {instance.execution().aggressive_ticks(),
                instance.execution().max_reprices(),
                instance.execution().reprice_interval_ms(),
                instance.execution().twap_slices(),
                instance.execution().twap_interval_ms(),
                instance.execution().max_spread_ticks()});
    }
    auto stripped = instance;
    if (stripped.has_warmup())
        stripped.mutable_warmup()->clear_bars();
    if (stripped.ByteSizeLong() > 65536 || instance.ByteSizeLong() > 2 * 1024 * 1024)
        throw std::invalid_argument("strategy instance configuration exceeds 64 KiB");
    if (!instance.resume_from().empty()) {
        validate_package_identity(instance.resume_from(), "instance");
        if (instance.resume_from() == instance.id())
            throw std::invalid_argument("a strategy instance cannot resume from itself");
        if (instance.local_bars())
            throw std::invalid_argument(
                "a strategy instance resumes from a record or from local bars, not both");
    }
    if (instance.has_warmup()) {
        const auto& warmup = instance.warmup();
        if (warmup.dataset_version().empty() || warmup.bars_size() == 0)
            throw std::invalid_argument("strategy warmup requires dataset_version and bars");
        validate_package_identity(warmup.dataset_version(), "version");
        std::int64_t previous_end_ms = 0;
        for (const auto& batch : warmup.bars()) {
            if (batch.bars_size() == 0)
                throw std::invalid_argument("strategy warmup contains an empty bar batch");
            const auto end_ms = batch.bars(0).end_ms();
            if (end_ms <= previous_end_ms)
                throw std::invalid_argument(
                    "strategy warmup bars must be in strictly ascending time order");
            previous_end_ms = end_ms;
            int previous_index = -1;
            for (const auto& bar : batch.bars()) {
                if (bar.end_ms() != end_ms || bar.trading_day().empty())
                    throw std::invalid_argument(
                        "strategy warmup bar batch has inconsistent timestamps");
                if (bar.has_roll_ratio() && Decimal::parse(bar.roll_ratio().text()) <= Decimal{})
                    throw std::invalid_argument("strategy warmup roll_ratio must be positive");
                if (bar.has_roll_yield())
                    (void)Decimal::parse(bar.roll_yield().text());
                if (bar.has_far_close())
                    (void)Decimal::parse(bar.far_close().text());
                if (bar.has_near_return())
                    (void)Decimal::parse(bar.near_return().text());
                if (bar.has_far_return())
                    (void)Decimal::parse(bar.far_return().text());
                if (bar.has_receipt_volume())
                    (void)Decimal::parse(bar.receipt_volume().text());
                if (bar.has_member_long())
                    (void)Decimal::parse(bar.member_long().text());
                if (bar.has_member_short())
                    (void)Decimal::parse(bar.member_short().text());
                if (bar.has_inventory_total())
                    (void)Decimal::parse(bar.inventory_total().text());
                const int index = instance_slot(instance, bar.instrument());
                if (index <= previous_index)
                    throw std::invalid_argument(
                        "strategy warmup bars must match instance instruments in order");
                previous_index = index;
            }
        }
        const std::regex lower_prod("[a-z]{1,8}");
        std::string prev_pit_key;
        for (const auto& snap : warmup.pit_snapshots()) {
            const auto key = snap.exchange() + "/" + snap.product();
            if (!std::regex_match(snap.exchange(), exchange)
                || !std::regex_match(snap.product(), lower_prod) || key <= prev_pit_key)
                throw std::invalid_argument("invalid or unsorted strategy warmup pit_snapshots");
            prev_pit_key = key;
            if (snap.has_receipt_volume()) {
                (void)Decimal::parse(snap.receipt_volume().text());
                if (!parse_iso_day(snap.receipt_day()) || snap.receipt_available_ms() <= 0)
                    throw std::invalid_argument("invalid receipt snapshot in strategy warmup");
            }
            if (snap.has_member_long() || snap.has_member_short()) {
                if (snap.has_member_long())
                    (void)Decimal::parse(snap.member_long().text());
                if (snap.has_member_short())
                    (void)Decimal::parse(snap.member_short().text());
                if (!parse_iso_day(snap.member_day()) || snap.member_available_ms() <= 0)
                    throw std::invalid_argument("invalid member snapshot in strategy warmup");
            }
            if (snap.has_inventory_total()) {
                (void)Decimal::parse(snap.inventory_total().text());
                if (!parse_iso_day(snap.inventory_day()) || snap.inventory_available_ms() <= 0)
                    throw std::invalid_argument("invalid inventory snapshot in strategy warmup");
            }
        }
        if (warmup.sha256() != warmup_digest(warmup))
            throw std::invalid_argument("strategy warmup sha256 digest does not match bars");
    }
}

} // namespace asterion::trading
