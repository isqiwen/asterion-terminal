#include "exchange_parsers.hpp"
#include <asterion/base/decimal.hpp>
#include <iconv.h>
#include <tinyxml2.h>
#include <algorithm>
#include <cctype>
#include <chrono>
#include <map>
#include <regex>
#include <set>

namespace asterion::warehouse::acquisition::detail {
namespace {

using values::Json;
using warehouse::Cell;
using Parsed = Exchange::Parsed;

// CSV (CFFEX) and pipe-delimited files (CZCE), including quoted fields.
std::vector<std::vector<std::string>> cells(const std::string& raw, char separator)
{
    std::vector<std::vector<std::string>> rows;
    std::vector<std::string> row;
    std::string cell;
    bool quoted = false;
    for (std::size_t i = 0; i < raw.size(); ++i) {
        const char c = raw[i];
        if (c == '"') {
            if (quoted && i + 1 < raw.size() && raw[i + 1] == '"') {
                cell += '"';
                ++i;
            } else
                quoted = !quoted;
        } else if (!quoted && (c == separator || c == '\n')) {
            row.push_back(trim(std::move(cell)));
            cell.clear();
            if (c == '\n') {
                rows.push_back(std::move(row));
                row.clear();
            }
        } else
            cell += c;
    }
    if (quoted)
        throw std::invalid_argument("unterminated CSV cell");
    if (!cell.empty() || !row.empty()) {
        row.push_back(trim(std::move(cell)));
        rows.push_back(std::move(row));
    }
    return rows;
}

std::vector<MemberPosition>
czce_members(const std::string& day, const std::vector<std::vector<std::string>>& rows)
{
    if (rows.empty() || rows.front().front() != "郑州商品交易所期货持仓排名表(" + day + ")")
        throw std::invalid_argument("wrong CZCE member ranking report");
    static const std::regex section(
        R"((?:品种：[^A-Z]*([A-Z]{1,3})|合约：([A-Z]{1,3}[0-9]{3,4}))\s+日期：\s*([0-9-]+))");
    const auto observed = observation_time();
    std::vector<MemberPosition> result;
    for (std::size_t i = 1; i < rows.size();) {
        const auto& title = rows[i++].front();
        if (title.empty())
            continue;
        std::smatch match;
        if (!std::regex_match(title, match, section) || match[3] != day)
            throw std::invalid_argument("wrong CZCE ranking section or date");
        const auto contract = contract_of("CZCE", match[2].str(), day);
        auto product = contract ? product_of(*contract) : match[1].str();
        if (product == "PTA")
            product = "TA";
        std::transform(product.begin(), product.end(), product.begin(), [](unsigned char c) {
            return std::tolower(c);
        });
        const auto& header = rows.at(i++);
        if (header.size() != 10 || header[0] != "名次"
            || (header[2] != "交易量（手）" && header[2] != "成交量（手）")
            || header[5] != "持买仓量" || header[8] != "持卖仓量")
            throw std::invalid_argument("unexpected CZCE ranking columns");
        std::map<std::string, MemberPosition> members;
        for (unsigned rank = 1; rows.at(i).front() != "合计"; ++rank, ++i) {
            const auto& row = rows[i];
            if (row.size() != 10 || row.front() != std::to_string(rank))
                throw std::invalid_argument("incomplete CZCE member ranking");
            for (std::size_t side = 0; side < 3; ++side) {
                const auto col = 1 + 3 * side;
                const auto& name = row[col];
                if (name.empty() || name == "-")
                    continue;
                auto [at, inserted] = members.try_emplace(
                    name,
                    MemberPosition{
                        .exchange = "CZCE",
                        .product = product,
                        .contract = contract ? Cell{*contract} : Cell{},
                        .day = day,
                        .member = name,
                        .observed_ms = observed
                    });
                set_member_rank(at->second, side, row[col + 1], row[col + 2]);
            }
        }
        ++i;
        for (auto& [name, member] : members)
            result.push_back(std::move(member));
    }
    return result;
}

} // namespace

std::string trim(std::string text)
{
    const auto first = text.find_first_not_of(" \t\r\n");
    return first == std::string::npos
        ? std::string{}
        : text.substr(first, text.find_last_not_of(" \t\r\n") - first + 1);
}

std::string compact(std::string day)
{
    std::erase(day, '-');
    return day;
}

std::string text(const Json& value)
{
    return trim(value.get<std::string>());
}

Cell number(const Json& value, int shift)
{
    if (value.is_null())
        return {};
    if (!value.is_string())
        return values::number(value, shift);
    auto raw = text(value);
    if (raw.empty() || raw == "-" || raw == "--")
        return {};
    std::erase(raw, ',');
    return values::number(values::parse(raw), shift);
}

std::string utf8(const std::string& raw)
{
    struct Converter
    {
        ~Converter()
        {
            if (value != reinterpret_cast<iconv_t>(-1))
                iconv_close(value);
        }

        iconv_t value = iconv_open("UTF-8", "GB18030");
    } converter;

    if (converter.value == reinterpret_cast<iconv_t>(-1))
        throw std::runtime_error("GB18030 converter is unavailable");
    std::string result(raw.size() * 4, '\0');
    char* input = const_cast<char*>(raw.data());
    char* output = result.data();
    std::size_t remaining = raw.size(), space = result.size();
    if (iconv(converter.value, &input, &remaining, &output, &space) == static_cast<std::size_t>(-1)
        || remaining)
        throw std::invalid_argument("invalid exchange file encoding");
    result.resize(result.size() - space);
    return result;
}

DailyBar daily_row(
    const std::string& exchange,
    const std::string& contract,
    const std::string& day,
    Cell open,
    Cell high,
    Cell low,
    Cell close,
    Cell settle,
    Cell previous,
    Cell volume,
    Cell interest)
{
    const auto price = [](Cell value) {
        return value == Cell{std::string("0")} ? Cell{} : value;
    };
    open = price(std::move(open));
    high = price(std::move(high));
    low = price(std::move(low));
    close = open == Cell{} && high == Cell{} && low == Cell{} ? Cell{} : price(std::move(close));
    return {
        .exchange = exchange,
        .product = product_of(contract),
        .contract = contract,
        .day = day,
        .open = open,
        .high = high,
        .low = low,
        .close = close,
        .settlement = settle,
        .previous_settlement = previous,
        .volume = volume,
        .open_interest = interest
    };
}

void unique_contract(std::set<std::string>& seen, const std::string& contract)
{
    if (!seen.insert(contract).second)
        throw std::invalid_argument("duplicate exchange contract");
}

void set_member_rank(
    MemberPosition& member,
    std::size_t side,
    const Json& quantity,
    const Json& change)
{
    static constexpr std::pair<Cell MemberPosition::*, Cell MemberPosition::*> fields[] = {
        {&MemberPosition::volume, &MemberPosition::volume_change},
        {&MemberPosition::long_position, &MemberPosition::long_change},
        {&MemberPosition::short_position, &MemberPosition::short_change}
    };
    const auto [amount, delta] = fields[side];
    if (member.*amount != Cell{})
        throw std::invalid_argument("duplicate member in exchange ranking");
    member.*amount = number(quantity);
    member.*delta = number(change);
}

Parsed parse_czce_reference(
    const std::string& table,
    const std::string& day,
    const std::string& raw,
    const std::string& url)
{
    tinyxml2::XMLDocument document;
    if (document.Parse(raw.data(), raw.size()) != tinyxml2::XML_SUCCESS)
        throw std::invalid_argument("invalid CZCE reference XML");
    const auto* root = document.RootElement();
    if (!root || std::string_view(root->Name()) != "Contracts" || root->NextSiblingElement())
        throw std::invalid_argument("missing CZCE reference contracts");
    const auto observation = day_of(day);
    const auto until = day_text(observation + std::chrono::days(1));
    constexpr std::string_view unit = "元/吨";
    Parsed result;
    std::set<std::string> seen;
    for (const auto* row = root->FirstChildElement(); row; row = row->NextSiblingElement()) {
        if (std::string_view(row->Name()) != "Contract")
            throw std::invalid_argument("unexpected CZCE reference element");
        const auto field = [&](const char* name) {
            const auto* element = row->FirstChildElement(name);
            if (!element || !element->GetText() || element->NextSiblingElement(name)
                || element->FirstChildElement())
                throw std::invalid_argument("invalid CZCE reference field: " + std::string(name));
            return trim(element->GetText());
        };
        if (field("PrdTp") != "期货")
            continue;
        if (field("ExchCd") != "XZCE")
            throw std::invalid_argument("unexpected CZCE reference exchange");
        auto product = field("PrdCd");
        std::transform(product.begin(), product.end(), product.begin(), [](unsigned char c) {
            return std::tolower(c);
        });
        const auto identity = "CZCE/" + product + "/" + field("YrCd") + "-" + field("MnthCd");
        require_contract(identity);
        if (contract_of("CZCE", field("CtrCd"), day) != identity)
            throw std::invalid_argument("inconsistent CZCE reference contract");
        // The XML has no report date; the fixed URL dates this observation only.
        const auto listed = field("FrstTrdDt"), delisted = field("LstTrdDt");
        if (day_of(listed) > observation || day_of(delisted) < observation)
            throw std::invalid_argument("CZCE reference contract not listed on requested day");
        unique_contract(seen, identity);
        if (table == "contract_dates") {
            Cell delivery;
            const auto reported = field("LstDlvryDt");
            if (reported != "n.a.") {
                warehouse::require_day(reported);
                if (reported < delisted)
                    throw std::invalid_argument("CZCE delivery precedes last trading day");
                delivery = reported;
            }
            result.contract_dates.push_back({identity, day, listed, delisted, delivery});
            continue;
        }
        if (field("TrdCcyCd") != "CNY" || field("MsrmntUnt") != "吨")
            throw std::invalid_argument("unexpected CZCE reference price unit");
        const auto quoted = field("TckSz");
        if (!quoted.ends_with(unit))
            throw std::invalid_argument("invalid CZCE reference price tick or unit");
        const auto tick = Decimal::parse(quoted.substr(0, quoted.size() - unit.size()));
        if (tick <= Decimal{})
            throw std::invalid_argument("CZCE reference price tick must be positive");
        result.price_ticks.push_back(
            {.exchange = "CZCE",
                .product = product,
                .contract = identity,
                .effective_from = day,
                .effective_until = until,
                .price_tick = tick,
                .source_url = url});
    }
    if (seen.empty())
        throw std::invalid_argument("CZCE reference contains no futures contracts");
    return result;
}

Parsed parse_text_rows(
    const std::string& exchange,
    const std::string& day,
    const std::string& table,
    const std::string& raw,
    bool archive)
{
    const auto decoded = !archive && (exchange == "CFFEX" || day < "2017-12-28") ? utf8(raw) : raw;
    const bool old_daily = exchange == "CZCE" && table == "daily" && !archive && day < "2015-11-12";
    const auto rows = cells(decoded, exchange == "CFFEX" || old_daily ? ',' : '|');
    if (table == "member_positions")
        return {.member_positions = czce_members(day, rows)};
    // CZCE dates its title. CFFEX's CSV is dated only by its fixed request path.
    if (exchange == "CZCE" && !archive
        && (rows.empty() || rows[0].empty() || rows[0][0].find(day) == std::string::npos))
        throw std::invalid_argument("wrong CZCE report date");
    if (old_daily) {
        Parsed result;
        std::set<std::string> seen;
        for (const auto& row : rows) {
            if (row.empty())
                continue;
            const auto contract = contract_of(exchange, row[0], day);
            if (!contract)
                continue;
            unique_contract(seen, *contract);
            if (row.size() != 14)
                throw std::invalid_argument("invalid historical CZCE daily row");
            const auto n = [&](std::size_t at) {
                return number(Json(row.at(at)));
            };
            result.daily.push_back(daily_row(
                exchange,
                *contract,
                day,
                n(2),
                n(3),
                n(4),
                n(5),
                n(6),
                n(1),
                n(9),
                n(10)));
        }
        return result;
    }
    const auto header = std::find_if(rows.begin(), rows.end(), [](const auto& row) {
        return !row.empty()
            && (row[0] == "合约代码" || row[0] == "品种月份" || row[0] == "品种代码"
                || row[0] == "交易日期");
    });
    if (header == rows.end())
        throw std::invalid_argument("missing exchange table header");
    std::map<std::string, std::size_t> columns;
    for (std::size_t i = 0; i < header->size(); ++i)
        if (!columns.emplace((*header)[i], i).second)
            throw std::invalid_argument("duplicate exchange table header");
    Parsed result;
    std::set<std::string> seen;
    for (auto item = std::next(header); item != rows.end(); ++item) {
        if (item->empty())
            continue;
        if (archive) {
            auto date = (*item)[0];
            std::erase(date, '/');
            std::erase(date, '-');
            if (date != compact(day))
                continue;
        }
        const auto contract = contract_of(exchange, item->at(archive ? 1 : 0), day);
        if (!contract)
            continue;
        unique_contract(seen, *contract);
        const auto value = [&](const char* key) -> const std::string& {
            return item->at(columns.at(key));
        };
        const auto n = [&](const char* key, int shift = 0) {
            return number(Json(value(key)), shift);
        };
        if (table == "daily")
            result.daily.push_back(daily_row(
                exchange,
                *contract,
                day,
                n("今开盘"),
                n("最高价"),
                n("最低价"),
                n("今收盘"),
                n("今结算"),
                n(exchange == "CZCE" ? "昨结算" : "前结算"),
                n(exchange == "CZCE" ? "成交量(手)" : "成交量"),
                n(columns.contains("持仓量") ? "持仓量" : "空盘量")));
        else {
            // CZCE added the fee basis on 2022-11-07, all per lot; its first ratio came on 2023-07-20.
            const std::string basis =
                exchange == "CZCE" && day < "2022-11-07" ? "绝对值" : value("手续费收取方式");
            const bool ratio = basis == "比例值";
            if (!ratio && basis != "绝对值")
                throw std::invalid_argument("unknown fee basis");
            // Until 2019 CZCE gave buy and sell margins apart.
            const bool one_margin = columns.contains("交易保证金率(%)");
            const auto long_margin = n(one_margin ? "交易保证金率(%)" : "买交易保证金率(%)", -2);
            const auto short_margin = n(one_margin ? "交易保证金率(%)" : "卖交易保证金率(%)", -2);
            // Until 2020-07-31 "平今仓手续费"; before that a flag that halves the fee.
            Cell close_today;
            if (columns.contains("平今手续费减半")) {
                const auto& halved = value("平今手续费减半");
                if (halved != "Y" && halved != "N")
                    throw std::invalid_argument("unknown close-today fee flag");
                const auto fee = Decimal::parse(value("交易手续费"));
                close_today =
                    number(Json((halved == "Y" ? fee * Decimal::parse("0.5") : fee).str()));
            } else
                close_today = columns.contains("日内平今仓交易手续费") ? n("日内平今仓交易手续费")
                                                                       : n("平今仓手续费");
            const Cell zero{std::string("0")};
            result.settlement.push_back(
                {.exchange = exchange,
                    .product = product_of(*contract),
                    .contract = *contract,
                    .day = day,
                    .long_margin_rate = long_margin,
                    .short_margin_rate = short_margin,
                    .fee_rate = ratio ? n("交易手续费", -4) : zero,
                    .fee_per_lot = ratio ? zero : n("交易手续费"),
                    .close_today_fee_rate = ratio ? n("日内平今仓交易手续费", -4) : zero,
                    .close_today_fee_per_lot = ratio ? zero : close_today});
        }
    }
    return result;
}

std::vector<Settlement>
cffex_settlement(const std::string& day, std::string_view report, const std::string& raw)
{
    const auto rows = cells(utf8(raw), ',');
    const std::vector<std::string> header{
        "期货合约",
        "合约多头保证金标准",
        "合约空头保证金标准",
        "交易手续费标准",
        "交割手续费标准",
        "平今仓收取率"
    };
    if (rows.size() < 3
        || rows[0]
            != std::vector<std::string>{"期货合约结算业务参数表（" + std::string(report) + "）"}
        || rows[1] != header)
        throw std::invalid_argument("wrong CFFEX futures settlement report");
    const auto percent = [](const std::string& value) {
        if (!value.ends_with('%'))
            throw std::invalid_argument("invalid CFFEX settlement percentage");
        return divide(
            Decimal::parse(std::string_view(value).substr(0, value.size() - 1)),
            Decimal::parse("100"),
            Rounding::exact);
    };
    std::vector<Settlement> result;
    std::set<std::string> seen;
    for (auto it = rows.begin() + 2; it != rows.end(); ++it) {
        const auto& row = *it;
        if (row.front().starts_with("期权合约结算业务参数表"))
            break;
        if (row.size() != header.size())
            throw std::invalid_argument("invalid CFFEX futures settlement row");
        const auto contract = contract_of("CFFEX", row[0], day);
        if (!contract)
            throw std::invalid_argument("invalid CFFEX futures settlement contract");
        unique_contract(seen, *contract);
        Decimal rate, per_lot;
        const std::string_view fee = row[3];
        if (fee.starts_with("万分之"))
            rate = divide(
                Decimal::parse(fee.substr(std::string_view("万分之").size())),
                Decimal::parse("10000"),
                Rounding::exact);
        else if (fee.ends_with("元/手"))
            per_lot = Decimal::parse(fee.substr(0, fee.size() - std::string_view("元/手").size()));
        else
            throw std::invalid_argument("unknown CFFEX trading fee unit");
        const auto multiplier = percent(row[5]);
        result.push_back(
            {.exchange = "CFFEX",
                .product = product_of(*contract),
                .contract = *contract,
                .day = day,
                .long_margin_rate = percent(row[1]).str(),
                .short_margin_rate = percent(row[2]).str(),
                .fee_rate = rate.str(),
                .fee_per_lot = per_lot.str(),
                .close_today_fee_rate = multiply(rate, multiplier, Rounding::exact).str(),
                .close_today_fee_per_lot = multiply(per_lot, multiplier, Rounding::exact).str()});
    }
    if (result.empty())
        throw std::invalid_argument("empty CFFEX futures settlement report");
    return result;
}

Parsed parse_portal(
    const std::string& exchange,
    const std::string& day,
    const std::string& table,
    const std::string& raw)
{
    const auto root = values::parse(raw);
    const auto& code = root.at("code");
    const auto status = code.is_string() ? text(code) : values::numeric(code);
    if (status != "0" && status != "200")
        throw std::invalid_argument("exchange portal refused request");
    if (exchange == "GFEX" && root.at("param").at("trade_date").at(0) != compact(day))
        throw std::invalid_argument("wrong portal date");
    const auto& rows = root.at("data");
    if (!rows.is_array())
        throw std::invalid_argument("expected portal rows");
    Parsed result;
    std::set<std::string> seen;
    for (const auto& row : rows) {
        const auto label = text(row.at("variety"));
        if (label.find("小计") != std::string::npos || label.find("总计") != std::string::npos)
            continue;
        const auto instrument = exchange == "GFEX" && table == "daily"
            ? text(row.at("varietyOrder")) + text(row.at("delivMonth"))
            : text(row.at("contractId"));
        const auto contract = contract_of(exchange, instrument, day);
        if (!contract)
            continue;
        unique_contract(seen, *contract);
        const auto n = [&](const char* field, int shift = 0) {
            return number(row.at(field), shift);
        };
        if (table == "daily")
            result.daily.push_back(daily_row(
                exchange,
                *contract,
                day,
                n("open"),
                n("high"),
                n("low"),
                n("close"),
                n("clearPrice"),
                n("lastClear"),
                n("volumn"),
                n("openInterest")));
        else {
            const auto basis = text(row.at("style"));
            const bool ratio = basis == "比例值";
            if (!ratio && basis != "绝对值")
                throw std::invalid_argument("unknown fee basis");
            const auto open_fee = n("openFee"), today_fee = n("shortOffsetFee");
            if (!std::holds_alternative<std::string>(open_fee)
                || !std::holds_alternative<std::string>(today_fee)
                || !std::holds_alternative<std::string>(n("shortOpenFee"))
                || open_fee != n("offsetFee"))
                throw std::invalid_argument("invalid GFEX settlement fee");
            const Cell zero{std::string("0")};
            result.settlement.push_back(
                {.exchange = exchange,
                    .product = product_of(*contract),
                    .contract = *contract,
                    .day = day,
                    .long_margin_rate = n("specBuyRate"),
                    .short_margin_rate = n("specSellRate"),
                    .fee_rate = ratio ? n("openFee", -4) : zero,
                    .fee_per_lot = ratio ? zero : open_fee,
                    .close_today_fee_rate = ratio ? n("shortOffsetFee", -4) : zero,
                    .close_today_fee_per_lot = ratio ? zero : today_fee});
        }
    }
    return result;
}

} // namespace asterion::warehouse::acquisition::detail
