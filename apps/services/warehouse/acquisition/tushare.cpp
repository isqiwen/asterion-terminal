#include "tushare.hpp"
#include "contract_dates.hpp"
#include "values.hpp"
#include <asterion/base/decimal.hpp>
#include <httplib.h>
#include <algorithm>
#include <regex>
#include <set>
#include <sstream>

namespace asterion::warehouse::acquisition {
namespace {

using Json = nlohmann::json;
using warehouse::Cell;
using values::response_limit;

using values::numeric;
using values::number;

std::string text(const Json& value)
{
    return value.get<std::string>();
}

std::string dashed(const Json& value)
{
    auto day = text(value);
    if (day.size() != 8)
        throw std::invalid_argument("expected compact date");
    day.insert(6, "-");
    day.insert(4, "-");
    day_of(day);
    return day;
}

Cell optional_date(const Json& value)
{
    return value.is_null() || value == "" ? Cell{} : Cell{dashed(value)};
}

Cell label(const Json& value)
{
    if (value.is_null())
        return {};
    auto out = value.is_binary() ? numeric(value) : text(value);
    for (auto& c : out)
        if (static_cast<unsigned char>(c) < 32 || c == 127)
            c = ' ';
    const auto first = out.find_first_not_of(' '), last = out.find_last_not_of(' ');
    return first == std::string::npos ? Cell{} : Cell{out.substr(first, last - first + 1)};
}

Cell warehouse_type(const Json& value)
{
    if (value.is_null())
        return {};
    const auto name = text(value);
    for (const std::string_view kind : {"仓库", "厂库"})
        if (name.find(kind) != std::string::npos)
            return std::string(kind);
    return {};
}

const std::string& suffix(const std::string& exchange)
{
    static const std::map<std::string, std::string> values{
        {"SHFE", ".SHF"},
        {"DCE", ".DCE"},
        {"CZCE", ".ZCE"},
        {"CFFEX", ".CFX"},
        {"INE", ".INE"},
        {"GFEX", ".GFE"}
    };
    require_exchange(exchange);
    return values.at(exchange);
}

bool dated(const std::string& code, const std::string& exchange)
{
    static const std::regex pattern("[A-Z]{1,3}[0-9]{3,4}");
    const auto& ending = suffix(exchange);
    return code.ends_with(ending)
        && std::regex_match(code.substr(0, code.size() - ending.size()), pattern);
}

std::string czce_code(const std::string& code)
{
    const auto at = code.find_first_of("0123456789");
    return code.substr(0, at) + code.substr(code.size() - 7, 3);
}

std::string upper(std::string value)
{
    std::transform(value.begin(), value.end(), value.begin(), [](unsigned char c) {
        return std::toupper(c);
    });
    return value;
}

Cell reported_number(const Json& value)
{
    if (value == "")
        return {};
    return number(value.is_string() ? values::parse(text(value)) : value);
}

} // namespace

std::string tushare_post(const std::string& body, std::stop_token stop)
{
    check_stop(stop);
    httplib::Client client("https://api.tushare.pro");
    client.enable_server_certificate_verification(true);
    client.set_follow_location(false);
    client.set_connection_timeout(10);
    client.set_read_timeout(30);
    client.set_write_timeout(10);
    client.set_max_timeout(std::chrono::seconds(60));
    client.set_payload_max_length(response_limit);
    std::stop_callback cancel(stop, [&] {
        client.stop();
    });
    auto response = client.Post("/", body, "application/json");
    check_stop(stop);
    if (!response || response->status != 200)
        throw SourceError("unavailable", "Tushare HTTPS request failed");
    return std::move(response->body);
}

Tushare::Tushare(
    std::string token,
    std::shared_ptr<Budget> budget,
    std::stop_token stop,
    Post post,
    DceFeeRules dce_fees,
    std::filesystem::path directory)
    : token_(std::move(token)),
      budget_(std::move(budget)),
      stop_(stop),
      post_(std::move(post)),
      dce_fees_(std::move(dce_fees)),
      directory_(std::move(directory))
{
    if (token_.empty() || token_.size() > 256
        || std::any_of(token_.begin(), token_.end(), [](unsigned char c) {
               return c <= 32 || c == 127;
           }))
        throw SourceError("invalid_request", "Tushare token is required without whitespace");
    if (!budget_ || !post_)
        throw std::invalid_argument("missing Tushare transport or budget");
}

struct Tushare::Table
{
    const Json& at(const Json& row, const std::string& field) const
    {
        return row.at(fields.at(field));
    }

    std::map<std::string, std::size_t> fields;
    Json rows;
};

Tushare::Table Tushare::ask(
    const std::string& api,
    const Json& parameters,
    const std::string& fields,
    std::size_t limit)
{
    budget_->acquire(stop_);
    ++requests_;
    std::string raw;
    try {
        raw = post_(
            Json{{"api_name", api}, {"params", parameters}, {"fields", fields}, {"token", token_}}
                .dump(),
            stop_);
    } catch (const SourceError&) {
        throw;
    } catch (...) {
        throw SourceError("unavailable", "Tushare transport failed");
    }
    check_stop(stop_);
    try {
        auto root = values::parse(raw);
        const auto code = numeric(root.at("code"));
        if (code != "0") {
            const auto message = root.value("msg", Json{});
            const auto reason = message.is_string() ? text(message) : std::string{};
            std::string failure = code == "2002" ? "permission" : "failed";
            if (reason.find("token") != std::string::npos
                && (reason.find("不正确") != std::string::npos
                    || reason.find("无效") != std::string::npos))
                failure = "invalid_credential";
            else
                for (const auto* word : {"每分钟", "频率", "每小时", "每天最多"})
                    if (reason.find(word) != std::string::npos)
                        failure = "rate_limit";
            throw SourceError(failure, "Tushare refused " + api);
        }
        auto& data = root.at("data");
        Table result{{}, data.at("items")};
        const auto& names = data.at("fields");
        if (!names.is_array() || !result.rows.is_array() || result.rows.size() >= limit)
            throw std::invalid_argument("invalid or possibly truncated table");
        for (std::size_t i = 0; i < names.size(); ++i)
            if (!result.fields.emplace(text(names[i]), i).second)
                throw std::invalid_argument("duplicate field");
        std::istringstream requested(fields);
        for (std::string field; std::getline(requested, field, ',');)
            if (!result.fields.contains(field))
                throw std::invalid_argument("missing field");
        for (const auto& row : result.rows) {
            if (!row.is_array() || row.size() != names.size())
                throw std::invalid_argument("invalid row");
            for (const auto& cell : row) {
                if (cell.is_string() && text(cell).find(token_) != std::string::npos)
                    throw std::invalid_argument("private text");
                if (cell.is_object() || cell.is_array())
                    throw std::invalid_argument("invalid cell");
            }
        }
        return result;
    } catch (const SourceError&) {
        throw;
    } catch (...) {
        throw SourceError("failed", "Tushare returned an invalid or truncated " + api + " table");
    }
}

bool Tushare::supports(std::string_view table, std::string_view exchange) const
{
    require_exchange(exchange);
    return table == "calendar" || table == "contracts" || table == "daily" || table == "minutes"
        || (table == "member_positions" && exchange != "SHFE" && exchange != "INE"
            && exchange != "GFEX")
        || (table == "warehouse_receipts" && exchange != "CFFEX")
        || (table == "inventory" && (exchange == "SHFE" || exchange == "INE"))
        || (table == "settlement" && exchange != "GFEX");
}

std::set<std::string> Tushare::products(const std::string& exchange, const std::string& day)
{
    day_of(day);
    std::set<std::string> result;
    for (const auto& contract : listed_contracts(exchange))
        if (contract.list_date <= day && day <= contract.delist_date)
            result.insert(contract.product);
    return result;
}

// https://tushare.pro/document/2?doc_id=140
std::vector<WarehouseReceipt>
Tushare::warehouse_receipts(const std::string& exchange, const std::string& day)
{
    auto compact = day;
    std::erase(compact, '-');
    const auto reporting_exchange = exchange == "INE" ? "SHFE" : exchange;
    std::vector<WarehouseReceipt> rows;
    // One product per request keeps large exchange reports below the API's 1000-row ceiling.
    for (const auto& product : products(exchange, day)) {
        const auto symbol = exchange == "INE" && product == "bc" ? "CU" : upper(product);
        const auto table = ask(
            "fut_wsr",
            {{"exchange", reporting_exchange}, {"trade_date", compact}, {"symbol", symbol}},
            "trade_date,symbol,fut_name,warehouse,wh_id,pre_vol,vol,vol_chg,area,year,grade,brand,place,pd,is_ct,unit,exchange,fore_vol",
            1000);
        const auto observed = observation_time();
        for (const auto& item : table.rows) {
            const auto at = [&](const char* field) -> const Json& {
                return table.at(item, field);
            };
            if (at("trade_date") != compact || upper(text(at("symbol"))) != symbol
                || (at("exchange") != exchange && at("exchange") != reporting_exchange))
                throw SourceError(
                    "invalid_data",
                    "fut_wsr returned a foreign day, product or exchange");
            // Tushare labels both copper reports CU; the name identifies INE bonded copper.
            if (symbol == "CU" && (at("fut_name") == "铜(BC)") != (product == "bc"))
                continue;
            rows.push_back(
                {.exchange = exchange,
                    .product = product,
                    .day = day,
                    .warehouse = label(at("warehouse")),
                    .warehouse_id = label(at("wh_id")),
                    .warehouse_type = warehouse_type(at("fut_name")),
                    .area = label(at("area")),
                    .crop_year = label(at("year")),
                    .grade = label(at("grade")),
                    .brand = label(at("brand")),
                    .origin = label(at("place")),
                    .unit = label(at("unit")),
                    .converted = label(at("is_ct")),
                    .previous_volume = reported_number(at("pre_vol")),
                    .volume = reported_number(at("vol")),
                    .volume_change = reported_number(at("vol_chg")),
                    .forecast_volume = reported_number(at("fore_vol")),
                    .premium = reported_number(at("pd")),
                    .observed_ms = observed});
        }
    }
    return rows;
}

// https://tushare.pro/document/2?doc_id=139
std::vector<MemberPosition>
Tushare::member_positions(const std::string& exchange, const std::string& day)
{
    auto compact = day;
    std::erase(compact, '-');
    std::vector<std::string> symbols;
    for (const auto& product : products(exchange, day))
        symbols.push_back(upper(product));
    for (const auto& contract : listed_contracts(exchange))
        if (contract.list_date <= day && day <= contract.delist_date)
            symbols.push_back(
                upper(contract.product) + contract.delivery_month.substr(2, 2)
                + contract.delivery_month.substr(5, 2));
    std::vector<MemberPosition> rows;
    for (const auto& symbol : symbols) {
        const auto table = ask(
            "fut_holding",
            {{"exchange", exchange},
                {"trade_date", compact},
                {"symbol", exchange == "CZCE" && symbol == "TA" ? "PTA" : symbol}},
            "trade_date,symbol,broker,vol,vol_chg,long_hld,long_chg,short_hld,short_chg,exchange",
            2000);
        const auto observed = observation_time();
        std::set<std::string> seen;
        for (const auto& item : table.rows) {
            const auto at = [&](const char* field) -> const Json& {
                return table.at(item, field);
            };
            auto code = upper(text(at("symbol")));
            if (exchange == "CZCE" && code == "PTA")
                code = "TA";
            const auto contract = contract_of(exchange, code, day);
            auto product = contract ? product_of(*contract) : code;
            std::transform(product.begin(), product.end(), product.begin(), [](unsigned char c) {
                return std::tolower(c);
            });
            const auto member = text(at("broker"));
            if (at("trade_date") != compact || at("exchange") != exchange || code != symbol
                || !seen.insert(member).second)
                throw SourceError(
                    "invalid_data",
                    "fut_holding returned inconsistent member positions");
            rows.push_back(
                {.exchange = exchange,
                    .product = product,
                    .contract = contract ? Cell{*contract} : Cell{},
                    .day = day,
                    .member = member,
                    .volume = reported_number(at("vol")),
                    .volume_change = reported_number(at("vol_chg")),
                    .long_position = reported_number(at("long_hld")),
                    .long_change = reported_number(at("long_chg")),
                    .short_position = reported_number(at("short_hld")),
                    .short_change = reported_number(at("short_chg")),
                    .observed_ms = observed});
        }
    }
    return rows;
}

// https://tushare.pro/document/2?doc_id=495
std::vector<Inventory> Tushare::inventory(const std::string& exchange, const std::string& day)
{
    auto compact = day;
    std::erase(compact, '-');
    std::vector<Inventory> rows;
    for (const auto& product : products(exchange, day)) {
        const auto table = ask(
            "fut_inv_weekly",
            {{"trade_date", compact}, {"ts_code", upper(product)}},
            "ts_code,trade_date,fut_name,exchange,area,warehouse,grade,pre_total,pre_futures,cur_total,cur_futures,chg_total,chg_futures,pre_capacity,cur_capacity,chg_capacity,unit",
            3000);
        const auto observed = observation_time();
        for (const auto& item : table.rows) {
            const auto at = [&](const char* field) -> const Json& {
                return table.at(item, field);
            };
            if (at("trade_date") != compact || upper(text(at("ts_code"))) != upper(product)
                || (at("exchange") != exchange && !(exchange == "INE" && at("exchange") == "SHFE")))
                throw SourceError(
                    "invalid_data",
                    "fut_inv_weekly returned a foreign day, product or exchange");
            rows.push_back(
                {.exchange = exchange,
                    .product = product,
                    .day = day,
                    .area = label(at("area")),
                    .warehouse = label(at("warehouse")),
                    .warehouse_type = warehouse_type(at("fut_name")),
                    .grade = label(at("grade")),
                    .unit = label(at("unit")),
                    .previous_total = reported_number(at("pre_total")),
                    .previous_receipts = reported_number(at("pre_futures")),
                    .total = reported_number(at("cur_total")),
                    .receipts = reported_number(at("cur_futures")),
                    .total_change = reported_number(at("chg_total")),
                    .receipts_change = reported_number(at("chg_futures")),
                    .previous_capacity = reported_number(at("pre_capacity")),
                    .capacity = reported_number(at("cur_capacity")),
                    .capacity_change = reported_number(at("chg_capacity")),
                    .observed_ms = observed});
        }
    }
    return rows;
}

std::vector<Settlement> Tushare::settlement(const std::string& exchange, const std::string& day)
{
    require_exchange(exchange);
    auto compact = day;
    std::erase(compact, '-');
    const auto table = ask(
        "fut_settle",
        {{"exchange", exchange}, {"trade_date", compact}},
        "ts_code,trade_date,trading_fee_rate,trading_fee,offset_today_fee,long_margin_rate,short_margin_rate",
        1600);
    std::vector<Settlement> rows;
    std::set<std::string> seen;
    std::string where = exchange + " " + day;
    try {
        for (const auto& item : table.rows) {
            where = exchange + " " + day;
            const auto at = [&](const char* field) -> const Json& {
                return table.at(item, field);
            };
            const auto code = text(at("ts_code"));
            if (!code.ends_with(suffix(exchange)) || at("trade_date") != compact)
                throw std::invalid_argument("foreign day or exchange");
            if (!dated(code, exchange))
                continue;
            const auto row_where = exchange + " " + day + " " + code;
            where = row_where;
            const auto symbol = exchange == "CZCE"
                ? czce_code(code)
                : code.substr(0, code.size() - suffix(exchange).size());
            const auto contract = *contract_of(exchange, symbol, day);
            if (!seen.insert(contract).second)
                throw std::invalid_argument("duplicate settlement row");
            const auto product = product_of(contract);
            // CFFEX margins are in percent (TS is 0.5 for 0.5%); other exchanges are fractions.
            const int margin_shift = exchange == "CFFEX" ? -2 : 0;
            const auto margin = [&](const char* field) {
                where = row_where + " " + field;
                if (Decimal::parse(numeric(at(field), margin_shift)) >= Decimal::parse("1"))
                    throw std::invalid_argument("margin rate is not a fraction");
                return number(at(field), margin_shift);
            };
            const auto cell = [&](const char* field, int shift = 0) {
                where = row_where + " " + field;
                return number(at(field), shift);
            };
            const Cell zero{std::string("0")};
            Cell fee_rate, fee_per_lot;
            FeeBasis basis = FeeBasis::unknown;
            // SHFE and INE report ratio fees in per-mille (-3); CZCE, CFFEX and DCE in per-myriad (-4).
            int rate_shift = (exchange == "SHFE" || exchange == "INE") ? -3 : -4;
            if (exchange == "CFFEX") {
                const bool bond =
                    product == "ts" || product == "tf" || product == "t" || product == "tl";
                const bool index =
                    product == "if" || product == "ih" || product == "ic" || product == "im";
                const auto raw_rate = cell("trading_fee_rate"), raw_lot = cell("trading_fee");
                if (bond && std::holds_alternative<std::string>(raw_lot)
                    && (at("trading_fee_rate").is_null() || raw_rate == zero
                        || raw_rate == raw_lot)) {
                    basis = FeeBasis::lot;
                    fee_rate = zero;
                    fee_per_lot = raw_lot;
                } else if (index && std::holds_alternative<std::string>(raw_rate)
                    && (at("trading_fee").is_null() || raw_lot == zero || raw_rate == raw_lot)) {
                    basis = FeeBasis::rate;
                    fee_rate = cell("trading_fee_rate", rate_shift);
                    fee_per_lot = zero;
                }
            } else if (exchange == "DCE") {
                const auto raw_rate = cell("trading_fee_rate"), raw_lot = cell("trading_fee");
                const auto known = dce_fees_.basis(product, day);
                if (known != FeeBasis::unknown && std::holds_alternative<std::string>(raw_lot)
                    && (at("trading_fee_rate").is_null() || raw_rate == zero
                        || raw_rate == raw_lot)) {
                    basis = known;
                    fee_rate = basis == FeeBasis::rate ? cell("trading_fee", rate_shift) : zero;
                    fee_per_lot = basis == FeeBasis::lot ? raw_lot : zero;
                }
            } else if (!at("trading_fee_rate").is_null() || !at("trading_fee").is_null()) {
                const auto candidate_rate =
                    at("trading_fee_rate").is_null() ? zero : cell("trading_fee_rate", rate_shift);
                const auto candidate_lot = at("trading_fee").is_null() ? zero : cell("trading_fee");
                if (candidate_rate == zero || candidate_lot == zero) {
                    fee_rate = candidate_rate;
                    fee_per_lot = candidate_lot;
                    if (fee_rate != zero)
                        basis = FeeBasis::rate;
                    else if (fee_per_lot != zero)
                        basis = FeeBasis::lot;
                }
            }
            where = row_where;
            if (std::holds_alternative<std::monostate>(fee_rate)
                || std::holds_alternative<std::monostate>(fee_per_lot))
                throw std::invalid_argument("missing or unverified trading fee");
            Cell close_today_fee_rate, close_today_fee_per_lot;
            if (!at("offset_today_fee").is_null() && basis != FeeBasis::unknown) {
                if (exchange == "CFFEX") {
                    // CFFEX reports close-today fees as a percentage of the trading fee.
                    const auto ratio =
                        Decimal::parse(std::get<std::string>(cell("offset_today_fee", -2)));
                    const auto rate = Decimal::parse(std::get<std::string>(fee_rate));
                    const auto lot = Decimal::parse(std::get<std::string>(fee_per_lot));
                    close_today_fee_rate = multiply(rate, ratio, Rounding::exact).str();
                    close_today_fee_per_lot = multiply(lot, ratio, Rounding::exact).str();
                } else if (basis == FeeBasis::rate) {
                    close_today_fee_rate = cell("offset_today_fee", rate_shift);
                    close_today_fee_per_lot = zero;
                } else {
                    close_today_fee_rate = zero;
                    close_today_fee_per_lot = cell("offset_today_fee");
                }
            }
            rows.push_back(
                {.exchange = exchange,
                    .product = product,
                    .contract = contract,
                    .day = day,
                    .long_margin_rate = margin("long_margin_rate"),
                    .short_margin_rate = margin("short_margin_rate"),
                    .fee_rate = fee_rate,
                    .fee_per_lot = fee_per_lot,
                    .close_today_fee_rate = close_today_fee_rate,
                    .close_today_fee_per_lot = close_today_fee_per_lot});
        }
    } catch (const std::exception& error) {
        throw SourceError(
            "failed",
            "Tushare returned invalid settlement data (" + where + ": " + error.what() + ")");
    }
    return rows;
}

std::vector<Contract> Tushare::contracts(const std::string& exchange)
{
    require_exchange(exchange);
    check_stop(stop_);
    if (contracts_.contains(exchange))
        return contracts_.at(exchange);
    const auto table = ask(
        "fut_basic",
        {{"exchange", exchange}, {"fut_type", "1"}},
        "ts_code,exchange,name,fut_code,multiplier,trade_unit,per_unit,quote_unit,quote_unit_desc,d_mode_desc,list_date,delist_date,d_month,last_ddate,trade_time_desc",
        10000);
    std::vector<Contract> rows;
    std::set<std::string> identities;
    try {
        for (const auto& item : table.rows) {
            const auto at = [&](const char* field) -> const Json& {
                return table.at(item, field);
            };
            const auto code = text(at("ts_code"));
            if (at("exchange") != exchange)
                throw std::invalid_argument("foreign exchange");
            if (!dated(code, exchange))
                continue;
            const auto month = text(at("d_month"));
            if (month.size() != 6)
                throw std::invalid_argument("invalid delivery month");
            const auto delivery = month.substr(0, 4) + "-" + month.substr(4);
            day_of(delivery + "-01");
            auto product = text(at("fut_code"));
            std::transform(product.begin(), product.end(), product.begin(), [](unsigned char c) {
                return std::tolower(c);
            });
            const auto begin = code.find_first_of("0123456789");
            auto prefix = code.substr(0, begin);
            std::transform(prefix.begin(), prefix.end(), prefix.begin(), [](unsigned char c) {
                return std::tolower(c);
            });
            const auto digits = code.substr(begin, code.size() - suffix(exchange).size() - begin);
            if (prefix != product
                || digits != (digits.size() == 3 ? month.substr(3) : month.substr(2)))
                throw std::invalid_argument("inconsistent contract identity");
            const auto identity = exchange + "/" + product + "/" + delivery;
            if (!identities.insert(identity).second)
                throw std::invalid_argument("duplicate contract");
            rows.push_back(
                {.exchange = exchange,
                    .contract = identity,
                    .product = product,
                    .delivery_month = delivery,
                    .source_instrument = code,
                    .name = label(at("name")),
                    .list_date = dashed(at("list_date")),
                    .delist_date = dashed(at("delist_date")),
                    .last_delivery_date = optional_date(at("last_ddate")),
                    .multiplier = number(at("multiplier")),
                    .per_unit = number(at("per_unit")),
                    .trade_unit = label(at("trade_unit")),
                    .quote_unit = label(at("quote_unit")),
                    .tick_description = label(at("quote_unit_desc")),
                    .delivery_description = label(at("d_mode_desc")),
                    .trading_hours = label(at("trade_time_desc"))});
        }
    } catch (...) {
        throw SourceError("failed", "Tushare returned invalid contract data");
    }
    contracts_[exchange] = rows;
    return rows;
}

const std::vector<Contract>& Tushare::listed_contracts(const std::string& exchange)
{
    if (!contracts_.contains(exchange))
        contracts(exchange);
    const auto& catalogue = contracts_.at(exchange);
    if (exchange != "CZCE" || directory_.empty())
        return catalogue;
    if (!czce_listing_) {
        auto listed = catalogue;
        apply_contract_dates(listed, current_czce_dates(directory_));
        czce_listing_ = std::move(listed);
    }
    return *czce_listing_;
}

std::vector<CalendarDay> Tushare::calendar(const std::string& exchange, int year)
{
    require_exchange(exchange);
    if (year < 1990 || year > 9999)
        throw std::invalid_argument("invalid calendar year");
    const auto table =
        ask("fut_trade_cal",
            {{"exchange", exchange},
                {"start_date", std::to_string(year) + "0101"},
                {"end_date", std::to_string(year) + "1231"}},
            "exchange,cal_date,is_open,pretrade_date",
            2000);
    std::vector<CalendarDay> rows;
    std::set<std::string> seen;
    try {
        for (const auto& item : table.rows) {
            const auto day = dashed(table.at(item, "cal_date"));
            const auto open = numeric(table.at(item, "is_open"));
            if (table.at(item, "exchange") != exchange || day.substr(0, 4) != std::to_string(year)
                || !seen.insert(day).second || (open != "0" && open != "1"))
                throw std::invalid_argument("invalid calendar row");
            rows.push_back(
                {.exchange = exchange,
                    .day = day,
                    .open = open == "1",
                    .previous_trading_day = optional_date(table.at(item, "pretrade_date"))});
        }
    } catch (...) {
        throw SourceError("failed", "Tushare returned invalid calendar data");
    }
    auto& dates = calendars_[{exchange, year}];
    dates.clear();
    for (const auto& row : rows)
        dates.emplace(row.day, row);
    return rows;
}

const std::map<std::string, std::pair<Cell, Cell>>& Tushare::daily_limits(const std::string& day)
{
    static const std::map<std::string, std::pair<Cell, Cell>> none;
    if (!limits_permitted_)
        return none;
    if (!limits_.first.empty() && day >= limits_.first && day <= limits_.last) {
        const auto found = limits_.by_day.find(day);
        return found == limits_.by_day.end() ? none : found->second;
    }
    const auto compact = [](std::string value) {
        std::erase(value, '-');
        return value;
    };
    constexpr std::size_t page_cap = 4000;
    std::string first = day;
    std::string last = day_text(day_of(day) + std::chrono::days(6));
    Table table;
    try {
        // Fetch a 7-day window to save API budget; narrow to a single day if capped at 4000 rows.
        table =
            ask("ft_limit",
                {{"start_date", compact(first)}, {"end_date", compact(last)}},
                "ts_code,trade_date,up_limit,down_limit",
                page_cap + 1);
        if (table.rows.size() >= page_cap) {
            last = day;
            table =
                ask("ft_limit",
                    {{"trade_date", compact(day)}},
                    "ts_code,trade_date,up_limit,down_limit",
                    page_cap);
        }
    } catch (const SourceError& error) {
        // ft_limit requires a higher Tushare tier than fut_daily; keep daily bars when unpermitted.
        if (error.code == "permission") {
            limits_permitted_ = false;
            limits_ = {};
            return none;
        }
        throw;
    }
    LimitWindow parsed{first, last, {}};
    try {
        for (const auto& item : table.rows) {
            const auto& code_value = table.at(item, "ts_code");
            if (code_value.is_null())
                continue;
            const auto code = text(code_value);
            const auto row_day = dashed(table.at(item, "trade_date"));
            if (row_day < first || row_day > last)
                throw std::invalid_argument("foreign limit day");
            auto lower = number(table.at(item, "down_limit"));
            auto upper = number(table.at(item, "up_limit"));
            if (lower == Cell{std::string("0")})
                lower = Cell{};
            if (upper == Cell{std::string("0")})
                upper = Cell{};
            if (std::holds_alternative<std::string>(lower)
                != std::holds_alternative<std::string>(upper)) {
                lower = Cell{};
                upper = Cell{};
            } else if (std::holds_alternative<std::string>(lower)) {
                const auto low = Decimal::parse(std::get<std::string>(lower));
                const auto high = Decimal::parse(std::get<std::string>(upper));
                if (low <= Decimal{} || high < low)
                    throw std::invalid_argument("invalid price limits");
            }
            if (!parsed.by_day[row_day]
                    .emplace(code, std::pair{std::move(lower), std::move(upper)})
                    .second)
                throw std::invalid_argument("duplicate price limit row");
        }
    } catch (...) {
        throw SourceError("failed", "Tushare returned invalid daily limit data");
    }
    limits_ = std::move(parsed);
    const auto found = limits_.by_day.find(day);
    return found == limits_.by_day.end() ? none : found->second;
}

std::vector<DailyBar> Tushare::daily(const std::string& exchange, const std::string& day)
{
    require_exchange(exchange);
    day_of(day);
    const auto& catalogue = listed_contracts(exchange);
    auto compact = day;
    std::erase(compact, '-');
    const auto table = ask(
        "fut_daily",
        {{"exchange", exchange}, {"trade_date", compact}},
        "ts_code,trade_date,pre_close,pre_settle,open,high,low,close,settle,vol,amount,oi,oi_chg,delv_settle",
        2000);
    if (table.rows.empty())
        return {};
    const auto& limits = daily_limits(day);
    std::vector<DailyBar> rows;
    std::set<std::string> seen;
    try {
        for (const auto& item : table.rows) {
            const auto at = [&](const char* field) -> const Json& {
                return table.at(item, field);
            };
            const auto code = text(at("ts_code"));
            if (!code.ends_with(suffix(exchange)) || at("trade_date") != compact)
                throw std::invalid_argument("foreign day or exchange");
            if (!dated(code, exchange))
                continue;
            auto found = std::find_if(catalogue.begin(), catalogue.end(), [&](const auto& row) {
                return row.source_instrument == code;
            });
            const auto live = [&](const Contract& row) {
                return row.list_date <= day && day <= row.delist_date;
            };
            if (exchange == "CZCE" && (found == catalogue.end() || !live(*found))) {
                const auto active =
                    std::find_if(catalogue.begin(), catalogue.end(), [&](const auto& row) {
                        return live(row) && czce_code(row.source_instrument) == czce_code(code);
                    });
                if (active != catalogue.end())
                    found = active;
            }
            if (found == catalogue.end())
                throw std::invalid_argument("unlisted contract");
            const auto& identity = found->contract;
            if (!seen.insert(identity).second)
                throw std::invalid_argument("duplicate daily row");
            const auto price = [&](const char* field) {
                auto cell = number(at(field));
                return cell == Cell{std::string("0")} ? Cell{} : cell;
            };
            const auto open = price("open"), high = price("high"), low = price("low");
            const auto close = std::holds_alternative<std::monostate>(open)
                    && std::holds_alternative<std::monostate>(high)
                    && std::holds_alternative<std::monostate>(low)
                ? Cell{}
                : price("close");
            auto limit_it = limits.find(code);
            if (limit_it == limits.end() && found->source_instrument != code)
                limit_it = limits.find(found->source_instrument);
            if (limit_it == limits.end() && exchange == "CZCE") {
                const auto short_code = czce_code(code);
                for (auto it = limits.begin(); it != limits.end(); ++it)
                    if (it->first.ends_with(".ZCE") && dated(it->first, "CZCE")
                        && czce_code(it->first) == short_code) {
                        limit_it = it;
                        break;
                    }
            }
            rows.push_back(
                {.exchange = exchange,
                    .product = found->product,
                    .contract = identity,
                    .day = day,
                    .open = open,
                    .high = high,
                    .low = low,
                    .close = close,
                    .settlement = number(at("settle")),
                    .previous_close = number(at("pre_close")),
                    .previous_settlement = number(at("pre_settle")),
                    .volume = number(at("vol")),
                    .amount = number(at("amount"), 4),
                    .open_interest = number(at("oi")),
                    .open_interest_change = number(at("oi_chg")),
                    .delivery_settlement = number(at("delv_settle")),
                    .lower_limit = limit_it != limits.end() ? limit_it->second.first : Cell{},
                    .upper_limit = limit_it != limits.end() ? limit_it->second.second : Cell{}});
        }
    } catch (...) {
        throw SourceError("failed", "Tushare returned invalid daily data");
    }
    return rows;
}

const CalendarDay& Tushare::calendar_day(const std::string& exchange, const std::string& day)
{
    const auto key = std::pair{exchange, std::stoi(day.substr(0, 4))};
    if (!calendars_.contains(key)) {
        auto& dates = calendars_[key];
        for (auto& row : calendar(exchange, key.second))
            dates.emplace(row.day, std::move(row));
    }
    const auto& dates = calendars_.at(key);
    if (!dates.contains(day))
        throw SourceError("invalid_data", "Tushare calendar does not cover " + day);
    return dates.at(day);
}

std::string Tushare::trading_day(const std::string& exchange, std::chrono::sys_seconds end)
{
    using namespace std::chrono;
    const auto day = floor<days>(end);
    const auto hour = duration_cast<hours>(end - day).count();
    const auto open = [&](sys_days value) {
        return calendar_day(exchange, day_text(value)).open;
    };
    if (hour >= 6 && hour < 18) {
        if (!open(day))
            throw std::invalid_argument("minute on a closed day");
        return day_text(day);
    }
    const auto evening = hour >= 18 ? day : day - days(1);
    if (!open(evening))
        throw std::invalid_argument("night minute after a closed day");
    for (int n = 1; n <= 31; ++n)
        if (open(evening + days(n)))
            return day_text(evening + days(n));
    throw std::invalid_argument("no trading day after night session");
}

std::vector<MinuteBar> Tushare::minutes(const std::string& contract, const std::string& day)
{
    using namespace std::chrono;
    require_contract(contract);
    const auto first = day_of(day);
    check_stop(stop_);
    if (window_.contract == contract && day >= window_.first && day <= window_.last) {
        const auto at = window_.rows.find(day);
        return at == window_.rows.end() ? std::vector<MinuteBar>{} : at->second;
    }
    const auto exchange = contract.substr(0, contract.find('/'));
    const auto entry = calendar_day(exchange, day);
    const auto& catalogue = listed_contracts(exchange);
    const auto listing = std::find_if(catalogue.begin(), catalogue.end(), [&](const auto& row) {
        return row.contract == contract;
    });
    if (listing == catalogue.end())
        throw SourceError("invalid_data", "Tushare does not list the requested contract");
    if (!entry.open || day < listing->list_date || day > listing->delist_date)
        return {};
    const auto last = std::min(first + days(27), day_of(listing->delist_date));
    const auto* previous = std::get_if<std::string>(&entry.previous_trading_day);
    const auto begin = previous ? day_of(*previous) : first - days(1);
    const sys_seconds start = begin + hours(18),
                      finish = last + hours(15) + std::chrono::minutes(30);
    const auto code = listing->source_instrument;
    constexpr std::size_t page_size = 8000;
    Json params{
        {"ts_code", code},
        {"freq", "1min"},
        {"start_date", day_text(begin) + " 18:00:00"},
        {"end_date", day_text(last) + " 15:30:00"},
        {"limit", page_size}
    };
    Window pending{contract, day, day_text(last), {}};
    std::set<sys_seconds> seen;
    for (;;) {
        params["offset"] = seen.size();
        const auto page =
            ask("ft_mins",
                params,
                "ts_code,trade_time,open,high,low,close,vol,amount,oi",
                page_size + 1);
        try {
            for (const auto& item : page.rows) {
                const auto at = [&](const char* field) -> const Json& {
                    return page.at(item, field);
                };
                const auto label = text(at("trade_time"));
                static const std::regex clock("[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:00");
                if (at("ts_code") != code || !std::regex_match(label, clock))
                    throw std::invalid_argument("invalid minute identity or time");
                const auto hour = std::stoi(label.substr(11, 2)),
                           minute = std::stoi(label.substr(14, 2));
                if (hour > 23 || minute > 59)
                    throw std::invalid_argument("invalid minute-end label");
                const sys_seconds end =
                    day_of(label.substr(0, 10)) + hours(hour) + std::chrono::minutes(minute);
                if (end < start || end > finish || !seen.insert(end).second)
                    throw std::invalid_argument("minute outside window or repeated page");
                const auto volume = numeric(at("vol"));
                if (volume.starts_with('-') || volume.find('.') != std::string::npos)
                    throw std::invalid_argument("minute volume must be nonnegative whole lots");
                if (exchange != "CFFEX" && hour == 10 && minute == 30) {
                    if (volume != "0")
                        throw std::invalid_argument("invalid minute-end label");
                    continue;
                }
                const auto traded = trading_day(exchange, end);
                if (traded >= pending.first && traded <= pending.last) {
                    const auto timestamp = duration_cast<milliseconds>(
                        (end - hours(8) - std::chrono::minutes(1)).time_since_epoch())
                                               .count();
                    pending.rows[traded].push_back(
                        {.exchange = exchange,
                            .product = listing->product,
                            .contract = contract,
                            .day = traded,
                            .start_ms = static_cast<std::int64_t>(timestamp),
                            .open = number(at("open")),
                            .high = number(at("high")),
                            .low = number(at("low")),
                            .close = number(at("close")),
                            .volume = volume,
                            .open_interest = number(at("oi"))});
                }
            }
        } catch (const SourceError&) {
            throw;
        } catch (...) {
            throw SourceError("invalid_data", "Tushare returned invalid minute data");
        }
        if (page.rows.size() < page_size)
            break;
    }
    for (auto& [date, rows] : pending.rows)
        std::sort(rows.begin(), rows.end(), [](const auto& left, const auto& right) {
            return left.start_ms < right.start_ms;
        });
    window_ = std::move(pending);
    const auto found = window_.rows.find(day);
    return found == window_.rows.end() ? std::vector<MinuteBar>{} : found->second;
}

} // namespace asterion::warehouse::acquisition
