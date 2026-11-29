#pragma once
#include "exchanges.hpp"
#include "values.hpp"
#include <set>
#include <string>
#include <vector>

namespace asterion::warehouse::acquisition::detail {

std::string trim(std::string text);
std::string compact(std::string day);
std::string text(const values::Json& value);
warehouse::Cell number(const values::Json& value, int shift = 0);
std::string utf8(const std::string& raw);
DailyBar daily_row(
    const std::string& exchange,
    const std::string& contract,
    const std::string& day,
    warehouse::Cell open,
    warehouse::Cell high,
    warehouse::Cell low,
    warehouse::Cell close,
    warehouse::Cell settle,
    warehouse::Cell previous,
    warehouse::Cell volume,
    warehouse::Cell interest);
void unique_contract(std::set<std::string>& seen, const std::string& contract);
void set_member_rank(
    MemberPosition& member,
    std::size_t side,
    const values::Json& quantity,
    const values::Json& change);

Exchange::Parsed parse_shanghai(
    const std::string& exchange,
    const std::string& day,
    const std::string& table,
    const std::string& raw);

std::vector<WarehouseReceipt> shfe_html_receipts(const std::string& day, const std::string& raw);
std::vector<Inventory> shfe_html_inventory(const std::string& day, const std::string& raw);

Exchange::Parsed parse_czce_reference(
    const std::string& table,
    const std::string& day,
    const std::string& raw,
    const std::string& url);

Exchange::Parsed parse_text_rows(
    const std::string& exchange,
    const std::string& day,
    const std::string& table,
    const std::string& raw,
    bool archive = false);

std::vector<Settlement>
cffex_settlement(const std::string& day, std::string_view report, const std::string& raw);

Exchange::Parsed parse_portal(
    const std::string& exchange,
    const std::string& day,
    const std::string& table,
    const std::string& raw);

} // namespace asterion::warehouse::acquisition::detail
