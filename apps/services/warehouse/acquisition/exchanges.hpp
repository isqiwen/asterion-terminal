#pragma once
#include "source.hpp"

namespace asterion::warehouse::acquisition {

// Public exchange files have no credential. Origins and paths are selected by
// the built-in source, never supplied by a remote acquisition request.
struct HttpRequest
{
    std::string origin, path, body, content_type;
    std::string method = "GET";
};

struct HttpReply
{
    int status;
    std::string body;
    std::string location = {};
};

using Fetch = std::function<HttpReply(const HttpRequest&, std::stop_token)>;
HttpReply exchange_fetch(const HttpRequest&, std::stop_token);
std::string_view cffex_fee_report(std::string_view day);

class Exchange final : public Source
{
public:
    // One file holds one table's rows.
    struct Parsed
    {
        std::vector<DailyBar> daily;
        std::vector<Settlement> settlement;
        std::vector<PriceTick> price_ticks;
        std::vector<ContractDates> contract_dates;
        std::vector<MemberPosition> member_positions;
        std::vector<WarehouseReceipt> warehouse_receipts;
        std::vector<Inventory> inventory;
    };

    Exchange(
        std::string exchange,
        std::shared_ptr<Budget> budget,
        std::stop_token,
        Fetch = exchange_fetch);
    bool supports(std::string_view table, std::string_view exchange) const override;
    std::vector<DailyBar> daily(const std::string&, const std::string&) override;
    std::vector<Settlement> settlement(const std::string&, const std::string&) override;
    std::vector<PriceTick> price_ticks(const std::string&, const std::string&) override;
    std::vector<ContractDates> contract_dates(const std::string& day) override;
    std::vector<MemberPosition> member_positions(const std::string&, const std::string&) override;
    std::vector<WarehouseReceipt>
    warehouse_receipts(const std::string&, const std::string&) override;
    std::vector<Inventory> inventory(const std::string&, const std::string&) override;

private:
    Parsed read(const std::string& table, const std::string& exchange, const std::string& day);
    HttpReply fetch(const HttpRequest&);
    std::vector<MemberPosition> gfex_members(const std::string& day);
    std::string exchange_;
    std::shared_ptr<Budget> budget_;
    std::stop_token stop_;
    Fetch fetch_;
    std::string archive_key_, archive_;
};

} // namespace asterion::warehouse::acquisition
