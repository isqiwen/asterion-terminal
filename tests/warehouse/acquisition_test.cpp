#include "acquisition/tushare.hpp"
#include "acquisition/exchanges.hpp"
#include "composition.hpp"
#include "reader.hpp"
#include "acquisition/manager.hpp"
#include "acquisition/update.hpp"
#include "freshness.hpp"
#include "support/warehouse_host.hpp"
#include "support/timing.hpp"
#include <asterion/system/process/artifact.hpp>
#include <asterion/warehouse.pb.h>
#include <gtest/gtest.h>
#include <httplib.h>
#include <atomic>
#include <condition_variable>
#include <fstream>
#include <future>
#include <mutex>
#include <set>

namespace {

using namespace asterion;
using namespace std::chrono_literals;
namespace ac = asterion::warehouse::acquisition;
namespace wh = asterion::warehouse;
namespace fs = std::filesystem;
using Json = nlohmann::json;
const std::string token = "fixture-token-private-0123456789";
const std::string contract_fields =
    "ts_code,exchange,name,fut_code,multiplier,trade_unit,per_unit,quote_unit,quote_unit_desc,d_mode_desc,list_date,delist_date,d_month,last_ddate,trade_time_desc";
const std::string daily_fields =
    "ts_code,trade_date,pre_close,pre_settle,open,high,low,close,settle,vol,amount,oi,oi_chg,delv_settle";

Json names(const std::string& fields)
{
    Json result = Json::array();
    std::istringstream stream(fields);
    for (std::string field; std::getline(stream, field, ',');)
        result.push_back(field);
    return result;
}

std::string table(const std::string& fields, Json rows)
{
    return Json{
        {"code", 0},
        {"data", {{"fields", names(fields)}, {"items", std::move(rows)}}}
    }.dump();
}

Json contract(
    const std::string& code,
    const std::string& exchange,
    const std::string& product,
    const std::string& month,
    const std::string& listed,
    const std::string& delisted)
{
    return Json::array(
        {code,
            exchange,
            " 铜\t合约 ",
            product,
            10,
            "吨",
            10,
            "元/吨",
            "1元/吨",
            "实物交割",
            listed,
            delisted,
            month,
            nullptr,
            "21:00-23:00"});
}

struct Vendor
{
    std::string operator()(const std::string& body, std::stop_token stop)
    {
        const auto request = Json::parse(body);
        if (request.at("token") != token)
            throw std::runtime_error("wrong fixture credential");
        if (before)
            before(request, stop);
        const auto api = request.at("api_name").get<std::string>();
        const auto& p = request.at("params");
        calls.push_back(api);
        if (api == "fut_basic") {
            const auto exchange = p.at("exchange").get<std::string>();
            Json rows = Json::array();
            if (exchange == "SHFE")
                rows = {
                    contract("RB2605.SHF", "SHFE", "RB", "202605", "20250801", "20260515"),
                    contract("RB.SHF", "SHFE", "RB", "", "20000101", "20991231")
                };
            else if (exchange == "CZCE")
                rows = {
                    contract("AP003.ZCE", "CZCE", "AP", "202003", "20190301", "20200316"),
                    contract("AP1003.ZCE", "CZCE", "AP", "201003", "20090301", "20100316")
                };
            else if (exchange == "INE")
                rows = {contract("SC2605.INE", "INE", "SC", "202605", "20250801", "20260515")};
            else if (exchange == "DCE")
                rows = {contract("M2605.DCE", "DCE", "M", "202605", "20250501", "20260515")};
            return table(contract_fields, rows);
        }
        if (api == "fut_trade_cal") {
            const auto exchange = p.at("exchange").get<std::string>();
            const auto year = p.at("start_date").get<std::string>().substr(0, 4);
            if (full_calendar) {
                Json rows = Json::array();
                auto previous = ac::day_of(year + "-01-01") - std::chrono::days(1);
                while (std::chrono::weekday(previous).iso_encoding() >= 6)
                    previous -= std::chrono::days(1);
                for (auto date = ac::day_of(year + "-01-01");
                    ac::day_text(date).substr(0, 4) == year;
                    date += std::chrono::days(1)) {
                    auto compact = ac::day_text(date), prior = ac::day_text(previous);
                    std::erase(compact, '-');
                    std::erase(prior, '-');
                    const bool open = std::chrono::weekday(date).iso_encoding() < 6;
                    rows.push_back({exchange, compact, open ? 1 : 0, prior});
                    if (open)
                        previous = date;
                }
                return table("exchange,cal_date,is_open,pretrade_date", rows);
            }
            return table(
                "exchange,cal_date,is_open,pretrade_date",
                {{exchange, year + "0105", 1, nullptr},
                    {exchange, year + "0106", 1, year + "0105"},
                    {exchange, year + "0107", 0, year + "0106"}});
        }
        if (api == "fut_daily") {
            const auto day = p.at("trade_date").get<std::string>();
            days.push_back(day);
            if (empty.contains(day))
                return table(daily_fields, Json::array());
            const auto code = p.at("exchange") == "CZCE" ? "AP1003.ZCE" : "RB2605.SHF";
            return "{\"code\":0,\"data\":{\"fields\":" + names(daily_fields).dump()
                + ",\"items\":[[\"" + code + "\",\"" + day + "\",3089.0,3090,3091,3100.5,3080,"
                + close + ",3095,100," + amount + ",2000,-1,null]]}}";
        }
        if (api == "ft_limit") {
            if (limit_permission_denied)
                return Json{{"code", 2002}, {"msg", "抱歉，您没有接口访问权限"}}.dump();
            if (limit_rows.has_value())
                return table("ts_code,trade_date,up_limit,down_limit", *limit_rows);
            Json rows = Json::array();
            const auto add_day = [&](const std::string& compact) {
                rows.push_back({"RB2605.SHF", compact, 3300.0, 2900.0});
                rows.push_back({"AP003.ZCE", compact, 3300.0, 2900.0});
            };
            if (p.contains("trade_date")) {
                add_day(p.at("trade_date").get<std::string>());
            } else {
                const auto parse = [](std::string text) {
                    text.insert(6, "-");
                    text.insert(4, "-");
                    return ac::day_of(text);
                };
                for (auto date = parse(p.at("start_date").get<std::string>());
                    date <= parse(p.at("end_date").get<std::string>());
                    date += std::chrono::days(1)) {
                    auto compact = ac::day_text(date);
                    std::erase(compact, '-');
                    add_day(compact);
                }
            }
            return table("ts_code,trade_date,up_limit,down_limit", std::move(rows));
        }
        if (api == "fut_wsr" || api == "fut_holding" || api == "fut_inv_weekly") {
            if (api == "fut_wsr" && p.at("exchange") == "INE")
                return table(request.at("fields"), Json::array());
            const auto product = p.at(api == "fut_inv_weekly" ? "ts_code" : "symbol");
            Json record{
                {"trade_date", p.at("trade_date")},
                {"symbol", product},
                {"fut_name", api == "fut_inv_weekly" ? "螺纹钢(厂库)" : "测试品种"},
                {"ts_code", product},
                {"exchange", api == "fut_holding" ? p.at("exchange") : Json("SHFE")},
                {"warehouse", "中金圣源"},
                {"wh_id", "001"},
                {"pre_vol", 428},
                {"vol", fundamental_value},
                {"vol_chg", -75},
                {"area", "上海"},
                {"year", 0},
                {"grade", nullptr},
                {"brand", nullptr},
                {"place", nullptr},
                {"pd", nullptr},
                {"is_ct", nullptr},
                {"unit", "吨"},
                {"fore_vol", "12.5"},
                {"broker", "测试会员"},
                {"long_hld", 100},
                {"long_chg", 0},
                {"short_hld", nullptr},
                {"short_chg", nullptr},
                {"pre_total", 428},
                {"pre_futures", 300},
                {"cur_total", fundamental_value},
                {"cur_futures", 250},
                {"chg_total", -75},
                {"chg_futures", -50},
                {"pre_capacity", nullptr},
                {"cur_capacity", nullptr},
                {"chg_capacity", nullptr}
            };
            Json rows = Json::array();
            const auto add = [&] {
                Json row = Json::array();
                for (const auto& field : names(request.at("fields")))
                    row.push_back(record.at(field.get<std::string>()));
                rows.push_back(std::move(row));
            };
            add();
            if (api != "fut_holding") {
                record["warehouse"] = "总计";
                record["year"] = "2025/2026";
                add();
            }
            return table(request.at("fields"), rows);
        }
        if (api == "fut_settle") {
            if (p.at("exchange") == "CZCE")
                return table(
                    "ts_code,trade_date,trading_fee_rate,trading_fee,offset_today_fee,long_margin_rate,short_margin_rate",
                    {{"AP1003.ZCE", p.at("trade_date"), 0.0, 5.0, nullptr, 0.10, 0.12},
                        {"MA701.ZCE", p.at("trade_date"), 0.5, nullptr, 1.25, 0.08, 0.08}});
            if (p.at("exchange") == "CFFEX")
                return table(
                    "ts_code,trade_date,trading_fee_rate,trading_fee,offset_today_fee,long_margin_rate,short_margin_rate",
                    {{"T2609.CFX", p.at("trade_date"), 3.0, 3.0, 0.0, 2.0, 2.0},
                        {"TS2609.CFX", p.at("trade_date"), 3.0, 3.0, nullptr, 0.5, 0.5},
                        {"IC2609.CFX", p.at("trade_date"), 0.23, 0.23, 1000.0, 12.0, 12.0}});
            if (p.at("exchange") == "DCE")
                return table(
                    "ts_code,trade_date,trading_fee_rate,trading_fee,offset_today_fee,long_margin_rate,short_margin_rate",
                    {{"I2608.DCE", p.at("trade_date"), nullptr, 1.0, 1.0, 0.2, 0.2},
                        {"M2609.DCE", p.at("trade_date"), nullptr, 1.5, 0.0, 0.08, 0.08},
                        {"PP2105.DCE", p.at("trade_date"), nullptr, 0.6, 0.3, 0.09, 0.09},
                        {"BZ2609.DCE", p.at("trade_date"), nullptr, 3.0, 3.0, 0.12, 0.12}});
            if (p.at("exchange") == "GFEX")
                return table(
                    "ts_code,trade_date,trading_fee_rate,trading_fee,offset_today_fee,long_margin_rate,short_margin_rate",
                    {{"LC2608.GFE", p.at("trade_date"), nullptr, 0.8, 0.0, 0.12, 0.12}});
            // Rows of Tushare's own fut_settle example, plus a continuous code.
            const auto day = p.at("trade_date").get<std::string>();
            return table(
                "ts_code,trade_date,trading_fee_rate,trading_fee,offset_today_fee,long_margin_rate,short_margin_rate",
                {{"CU1811.SHF", day, 0.050, nullptr, 0.0, 0.20, 0.20},
                    {"AL1901.SHF", day, nullptr, 3.0, 6.0, 0.07, settle_margin},
                    {"CU.SHF", day, 0.050, 0.0, 0.0, 0.07, 0.07}});
        }
        if (api == "ft_mins") {
            const auto offset = p.at("offset").get<std::size_t>();
            minute_offsets.push_back(offset);
            Json selected = Json::array(), rows = Json::array();
            for (const auto& row : minutes)
                if (row[1] >= p.at("start_date") && row[1] <= p.at("end_date"))
                    selected.push_back(row);
            for (auto i = offset; i < selected.size() && i < offset + 8000; ++i)
                rows.push_back(selected[i]);
            return table("ts_code,trade_time,open,high,low,close,vol,amount,oi", rows);
        }
        throw std::runtime_error("unexpected fixture API");
    }

    std::vector<std::string> calls, days;
    std::string close = "1.5e3", amount = "1234567890123456.123456";
    std::string fundamental_value = "353.123456";
    double settle_margin = 0.07;
    std::set<std::string> empty;
    Json minutes = Json::array();
    bool full_calendar = false;
    bool limit_permission_denied = false;
    std::optional<Json> limit_rows;
    std::vector<std::size_t> minute_offsets;
    std::function<void(const Json&, std::stop_token)> before;
};

ac::Factory factory(const std::shared_ptr<Vendor>& vendor)
{
    auto budget = std::make_shared<ac::Budget>(500);
    auto dce_fees = wh::load_exchange_rules(ASTERION_WAREHOUSE_RULES_PATH).dce_settlement_fees;
    return [vendor, budget, dce_fees = std::move(dce_fees)](std::stop_token stop) {
        return std::make_unique<ac::Tushare>(
            token,
            budget,
            stop,
            [vendor](const auto& body, auto token) {
                return (*vendor)(body, token);
            },
            dce_fees);
    };
}

ac::wire::StartAcquisition request(const std::string& id)
{
    ac::wire::StartAcquisition result;
    result.set_id(id);
    result.set_table(::warehouse::TABLE_DAILY);
    result.set_first_day("2026-01-01");
    result.set_last_day("2026-01-31");
    result.add_exchanges("SHFE");
    return result;
}

ac::wire::AcquisitionTask finished(ac::Manager& manager, const std::string& id)
{
    auto progressed = std::chrono::steady_clock::now();
    std::uint64_t completed = 0;
    for (;;) {
        auto task = manager.get(id);
        if (task.state() != ac::wire::TASK_STATE_RUNNING
            && task.state() != ac::wire::TASK_STATE_QUEUED)
            return task;
        if (task.items_done() > completed) {
            completed = task.items_done();
            progressed = std::chrono::steady_clock::now();
        }
        if (std::chrono::steady_clock::now() - progressed > testing_support::bound(40s))
            throw std::runtime_error(
                "acquisition " + id + " stalled after " + std::to_string(completed) + " items");
        std::this_thread::sleep_for(5ms);
    }
}

class Acquisition : public testing::Test
{
protected:
    void TearDown() override
    {
        fail_next_directory_syncs_for_testing(0);
        std::error_code error;
        fs::remove_all(root, error);
    }

    fs::path root = fs::temp_directory_path() / ("asterion-acquisition-" + unique_process_id());
};

TEST_F(Acquisition, CzceContractRefreshKeepsHistoryAndTheMostRecentPublishedDates)
{
    auto apple = contract("AP201.ZCE", "CZCE", "AP", "202201", "20210118", "20220121");
    apple[13] = "20220125";
    auto cotton = contract("CF201.ZCE", "CZCE", "CF", "202201", "20210118", "20220117");
    cotton[13] = "20220124";
    const auto history = contract("AP003.ZCE", "CZCE", "AP", "202003", "20190301", "20200316");
    const auto post = [&](const std::string&, auto) {
        return table(contract_fields, {apple, cotton, history});
    };
    std::ifstream file(fs::path(ASTERION_EXCHANGE_FIXTURES) / "czce_reference_20220104.xml");
    std::string report{std::istreambuf_iterator<char>(file), {}};
    const std::string delivery = "<LstDlvryDt>2022-01-20</LstDlvryDt>";
    report.replace(
        report.find(delivery, report.find("<CtrCd>CF201")),
        delivery.size(),
        "<LstDlvryDt>n.a.</LstDlvryDt>");
    const auto fetch = [&](const ac::HttpRequest& request, auto) {
        if (request.path.find("20220107") != std::string::npos)
            return ac::HttpReply{200, report};
        if (request.path.find("20220104") != std::string::npos) {
            auto earlier = report;
            earlier.replace(
                earlier.find(delivery),
                delivery.size(),
                "<LstDlvryDt>2022-01-19</LstDlvryDt>");
            return ac::HttpReply{200, earlier};
        }
        return ac::HttpReply{404, {}};
    };
    auto budget = std::make_shared<ac::Budget>(50);
    ac::Manager manager(
        root,
        {{"tushare",
             [&](auto stop) {
                 return std::make_unique<ac::Tushare>(token, budget, stop, post);
             }},
            {"czce", [&](auto stop) {
                 return std::make_unique<ac::Exchange>("CZCE", budget, stop, fetch);
             }}});
    wh::Store research(wh::source_directory(root, "research"), "research");
    wh::Store base(root, "tushare");
    {
        auto writer = base.writer();
        writer.put(
            "calendar/CZCE/2022",
            wh::rows(
                std::vector<wh::CalendarDay>{
                    {"CZCE", "2022-01-04", true, {}},
                    {"CZCE", "2022-01-07", true, {}},
                    {"CZCE", "2022-01-08", false, {}},
                    {"CZCE", "2022-01-10", true, {}}
                }));
        writer.commit();
    }
    auto refresh = [&](const std::string& day) {
        ac::wire::StartAcquisition request;
        request.set_table(::warehouse::TABLE_CONTRACTS);
        request.set_id("contracts-" + day);
        request.add_exchanges("CZCE");
        request.set_first_day(day);
        request.set_last_day(day);
        manager.submit(request);
        const auto done = finished(manager, request.id());
        EXPECT_EQ(done.state(), ac::wire::TASK_STATE_SUCCEEDED) << done.error().message();
        return wh::compose(root, research, wh::source_versions(root));
    };
    const auto fixed = refresh("2022-01-03");
    const auto updated = refresh("2022-01-08");
    EXPECT_EQ(updated.partitions.at("contracts/CZCE").source, "tushare+czce");
    auto rows = research.read(updated, "contracts/CZCE");
    ASSERT_EQ(rows.size(), 3);
    EXPECT_EQ(wh::read_contract(rows[0]).delist_date, "2022-01-17");
    EXPECT_EQ(wh::read_contract(rows[0]).last_delivery_date, wh::Cell{"2022-01-20"});
    EXPECT_EQ(wh::read_contract(rows[1]).last_delivery_date, wh::Cell{"2022-01-24"});
    EXPECT_EQ(rows[2], research.read(fixed, "contracts/CZCE")[2]);
    EXPECT_EQ(refresh("2022-01-04").identity, updated.identity);
    EXPECT_EQ(refresh("2022-01-10").identity, updated.identity);
    EXPECT_EQ(
        wh::read_contract(research.read(fixed, "contracts/CZCE")[0]).delist_date,
        "2022-01-21");
}

TEST_F(Acquisition, ExactProviderNumbersAndDeliveryIdentitiesReachParquet)
{
    auto vendor = std::make_shared<Vendor>();
    auto source = factory(vendor)({});
    const auto listing = source->contracts("SHFE");
    ASSERT_EQ(listing.size(), 1);
    EXPECT_EQ(listing[0].contract, "SHFE/rb/2026-05");
    EXPECT_EQ(std::get<std::string>(listing[0].name), "铜 合约");
    auto rows = source->daily("SHFE", "2026-01-05");
    ASSERT_EQ(rows.size(), 1);
    EXPECT_EQ(std::get<std::string>(rows[0].close), "1500");
    EXPECT_EQ(std::get<std::string>(rows[0].amount), "12345678901234561234.56");
    EXPECT_TRUE(std::holds_alternative<std::monostate>(rows[0].delivery_settlement));
    wh::Store store(root, "tushare");
    auto writer = store.writer();
    writer.put("daily/SHFE/2026-01-05", wh::rows(rows), {"2026-01-05"});
    const auto version = writer.commit();
    EXPECT_EQ(
        std::get<std::string>(store.read(version, "daily/SHFE/2026-01-05")[0][12]),
        "12345678901234561234.560000");
    EXPECT_EQ(
        std::get<std::string>(store.read(version, "daily/SHFE/2026-01-05")[0][16]),
        "2900.000000");
    EXPECT_EQ(
        std::get<std::string>(store.read(version, "daily/SHFE/2026-01-05")[0][17]),
        "3300.000000");
    const auto czce = source->daily("CZCE", "2020-01-05");
    ASSERT_EQ(czce.size(), 1);
    EXPECT_EQ(czce[0].contract, "CZCE/ap/2020-03");
    EXPECT_EQ(std::get<std::string>(czce[0].lower_limit), "2900");
    EXPECT_EQ(std::get<std::string>(czce[0].upper_limit), "3300");
    const auto limit_calls_before =
        std::count(vendor->calls.begin(), vendor->calls.end(), "ft_limit");
    EXPECT_EQ(source->daily("SHFE", "2020-01-05").size(), 1);
    EXPECT_EQ(
        std::count(vendor->calls.begin(), vendor->calls.end(), "ft_limit"),
        limit_calls_before);
    const auto calendar = source->calendar("SHFE", 2026);
    ASSERT_EQ(calendar.size(), 3);
    EXPECT_FALSE(calendar[2].open);
    vendor->amount = "0e2147483647";
    EXPECT_THROW(source->daily("SHFE", "2026-01-05"), ac::SourceError);

    auto lower_tier = std::make_shared<Vendor>();
    lower_tier->limit_permission_denied = true;
    auto basic = factory(lower_tier)({});
    const auto no_limits = basic->daily("SHFE", "2026-01-05");
    ASSERT_EQ(no_limits.size(), 1);
    EXPECT_EQ(no_limits[0].lower_limit, wh::Cell{});
    EXPECT_EQ(no_limits[0].upper_limit, wh::Cell{});
    EXPECT_EQ(basic->daily("SHFE", "2026-01-06").size(), 1);
    EXPECT_EQ(std::count(lower_tier->calls.begin(), lower_tier->calls.end(), "ft_limit"), 1);

    auto bad_limits = std::make_shared<Vendor>();
    bad_limits->limit_rows = Json::array({{"RB2605.SHF", "20260105", 2800.0, 2900.0}});
    EXPECT_THROW(factory(bad_limits)({})->daily("SHFE", "2026-01-05"), ac::SourceError);
}

TEST_F(Acquisition, FundamentalReportsAreAcquiredAndBrowsedInFixedVersions)
{
    auto vendor = std::make_shared<Vendor>();
    ac::Manager manager(root, {{"tushare", factory(vendor)}});
    wh::Reader reader(root);
    wh::Store research(wh::source_directory(root, "research"), "research");
    for (const auto& [table, name, value] :
        {std::tuple{::warehouse::TABLE_WAREHOUSE_RECEIPTS, "warehouse_receipts", "volume"},
            std::tuple{::warehouse::TABLE_MEMBER_POSITIONS, "member_positions", "volume"},
            std::tuple{::warehouse::TABLE_INVENTORY, "inventory", "total"}}) {
        SCOPED_TRACE(name);
        vendor->fundamental_value = "353.123456";
        const auto exchange = table == ::warehouse::TABLE_MEMBER_POSITIONS ? "DCE" : "SHFE";
        auto query = request(name);
        query.set_table(table);
        query.set_exchanges(0, exchange);
        query.set_first_day("2026-01-05");
        query.set_last_day("2026-01-05");
        const auto before = ac::observation_time();
        manager.submit(query);
        const auto task = finished(manager, name);
        ASSERT_EQ(task.state(), ac::wire::TASK_STATE_SUCCEEDED) << task.error().message();
        const auto version = wh::compose(root, research, wh::source_versions(root)).identity;
        const auto observed = ac::observation_time();
        ::warehouse::GetTableRows browse;
        browse.mutable_dataset()->set_version(version);
        browse.set_table(table);
        browse.set_exchange(exchange);
        const auto rows = reader.rows(browse);
        ASSERT_EQ(rows.total(), 2);
        const auto cell = [&](int row, const std::string& field) {
            const auto at = std::find(rows.columns().begin(), rows.columns().end(), field);
            return rows.rows(row).values(static_cast<int>(at - rows.columns().begin()));
        };
        EXPECT_EQ(cell(0, "product"), table == ::warehouse::TABLE_MEMBER_POSITIONS ? "m" : "rb");
        EXPECT_EQ(cell(0, value), "353.123456");
        EXPECT_TRUE(cell(0, "published_ms").empty());
        EXPECT_GE(std::stoll(cell(0, "observed_ms")), before);
        EXPECT_LE(std::stoll(cell(0, "observed_ms")), observed);
        if (table == ::warehouse::TABLE_MEMBER_POSITIONS) {
            EXPECT_EQ(cell(0, "contract"), "DCE/m/2026-05");
            EXPECT_TRUE(cell(1, "contract").empty());
            EXPECT_TRUE(cell(0, "short_position").empty());
        } else {
            EXPECT_EQ(cell(0, "unit"), "吨");
            EXPECT_EQ(cell(1, "warehouse"), "总计");
            if (table == ::warehouse::TABLE_WAREHOUSE_RECEIPTS) {
                EXPECT_EQ(cell(0, "forecast_volume"), "12.500000");
                EXPECT_EQ(cell(0, "warehouse_id"), "001");
                EXPECT_EQ(cell(0, "crop_year"), "0");
                EXPECT_EQ(cell(1, "crop_year"), "2025/2026");
            }
            if (table == ::warehouse::TABLE_INVENTORY)
                EXPECT_EQ(cell(0, "warehouse_type"), "厂库");
        }
        vendor->fundamental_value = "400";
        query.set_id(std::string(name) + "-revised");
        query.set_refetch(true);
        manager.submit(query);
        const auto revised = finished(manager, query.id());
        ASSERT_EQ(revised.state(), ac::wire::TASK_STATE_SUCCEEDED) << revised.error().message();
        const auto changed = wh::compose(root, research, wh::source_versions(root)).identity;
        EXPECT_NE(changed, version);
        EXPECT_EQ(reader.rows(browse).SerializeAsString(), rows.SerializeAsString());
        browse.mutable_dataset()->set_version(changed);
        EXPECT_NE(reader.rows(browse).SerializeAsString(), rows.SerializeAsString());
    }
    const auto summary = reader.summary({});
    for (const auto& table : summary.tables())
        if (table.table() == ::warehouse::TABLE_INVENTORY) {
            EXPECT_EQ(table.last_day(), "2026-01-05");
            EXPECT_TRUE(table.expected_last_day().empty());
            EXPECT_EQ(table.missing(), 0);
        }
}

TEST_F(Acquisition, FundamentalCapabilitiesAndIneReceiptsKeepTheirExchangeScope)
{
    auto vendor = std::make_shared<Vendor>();
    ac::Manager manager(root, {{"tushare", factory(vendor)}});
    const auto options = manager.options();
    for (const auto& item : options.tables()) {
        const std::set<std::string> exchanges(item.exchanges().begin(), item.exchanges().end());
        if (item.table() == ::warehouse::TABLE_INVENTORY)
            EXPECT_EQ(exchanges, (std::set<std::string>{"SHFE", "INE"}));
        if (item.table() == ::warehouse::TABLE_WAREHOUSE_RECEIPTS)
            EXPECT_FALSE(exchanges.contains("CFFEX"));
        if (item.table() == ::warehouse::TABLE_MEMBER_POSITIONS) {
            EXPECT_FALSE(exchanges.contains("SHFE"));
            EXPECT_FALSE(exchanges.contains("INE"));
        }
    }
    auto source = factory(vendor)({});
    const auto receipts = source->warehouse_receipts("INE", "2026-01-05");
    ASSERT_EQ(receipts.size(), 2);
    EXPECT_EQ(receipts[0].exchange, "INE");
    EXPECT_EQ(receipts[0].product, "sc");
}

TEST_F(Acquisition, CopperReceiptsKeepShfeAndIneWarehousesSeparate)
{
    Vendor vendor;
    ac::Tushare source(
        token,
        std::make_shared<ac::Budget>(500),
        {},
        [&](const auto& body, auto stop) {
            const auto query = Json::parse(body);
            const auto& params = query.at("params");
            if (query.at("api_name") == "fut_basic") {
                const bool ine = params.at("exchange") == "INE";
                return table(
                    contract_fields,
                    {contract(
                        ine ? "BC2701.INE" : "CU2701.SHF",
                        ine ? "INE" : "SHFE",
                        ine ? "BC" : "CU",
                        "202701",
                        "20260101",
                        "20270115")});
            }
            EXPECT_EQ(params.at("exchange"), "SHFE");
            EXPECT_EQ(params.at("symbol"), "CU");
            auto reply = Json::parse(vendor(body, stop));
            auto& data = reply.at("data");
            const auto& fields = data.at("fields");
            const auto set = [&](int row, const std::string& name, const Json& value) {
                const auto column = std::find(fields.begin(), fields.end(), name) - fields.begin();
                data.at("items").at(row).at(column) = value;
            };
            for (int row = 0; row != 2; ++row) {
                set(row, "warehouse", "世天威外高桥");
                set(row, "fut_name", row == 0 ? "铜" : "铜(BC)");
                set(row, "vol", row == 0 ? 523 : 50);
            }
            return reply.dump();
        });
    const auto shfe = source.warehouse_receipts("SHFE", "2026-11-20");
    const auto ine = source.warehouse_receipts("INE", "2026-11-20");
    ASSERT_EQ(shfe.size(), 1);
    ASSERT_EQ(ine.size(), 1);
    EXPECT_EQ(shfe[0].exchange, "SHFE");
    EXPECT_EQ(shfe[0].product, "cu");
    EXPECT_EQ(shfe[0].volume, wh::Cell{std::string("523")});
    EXPECT_EQ(ine[0].exchange, "INE");
    EXPECT_EQ(ine[0].product, "bc");
    EXPECT_EQ(ine[0].volume, wh::Cell{std::string("50")});
}

TEST_F(Acquisition, TushareReceiptsKeepReportedWarehouseTypes)
{
    ac::Tushare source(token, std::make_shared<ac::Budget>(500), {}, [&](const auto& body, auto) {
        const auto query = Json::parse(body);
        if (query.at("api_name") == "fut_basic")
            return table(
                contract_fields,
                {contract("BU1606.SHF", "SHFE", "BU", "201606", "20150101", "20160615")});
        return table(
            "trade_date,symbol,fut_name,warehouse,wh_id,pre_vol,vol,vol_chg,area,year,grade,brand,place,pd,is_ct,unit,exchange,fore_vol",
            {{"20160104",
                 "BU",
                 "沥青仓库",
                 "金海宏业",
                 nullptr,
                 20000,
                 20000,
                 0,
                 "江苏",
                 nullptr,
                 nullptr,
                 nullptr,
                 nullptr,
                 nullptr,
                 nullptr,
                 "吨",
                 "SHFE",
                 nullptr},
                {"20160104",
                    "BU",
                    "沥青(厂库)",
                    "金海宏业",
                    nullptr,
                    5740,
                    5440,
                    -300,
                    "江苏",
                    nullptr,
                    nullptr,
                    nullptr,
                    nullptr,
                    nullptr,
                    nullptr,
                    "吨",
                    "SHFE",
                    nullptr},
                {"20160104",
                    "BU",
                    "沥青",
                    "小计",
                    nullptr,
                    nullptr,
                    25440,
                    -300,
                    nullptr,
                    nullptr,
                    nullptr,
                    nullptr,
                    nullptr,
                    nullptr,
                    nullptr,
                    "吨",
                    "SHFE",
                    nullptr},
                {"20160104",
                    "BU",
                    nullptr,
                    "总计",
                    nullptr,
                    nullptr,
                    25440,
                    -300,
                    nullptr,
                    nullptr,
                    nullptr,
                    nullptr,
                    nullptr,
                    nullptr,
                    nullptr,
                    "吨",
                    "SHFE",
                    nullptr}});
    });
    const auto rows = source.warehouse_receipts("SHFE", "2016-01-04");
    ASSERT_EQ(rows.size(), 4);
    EXPECT_EQ(rows[0].warehouse_type, wh::Cell{std::string("仓库")});
    EXPECT_EQ(rows[1].warehouse_type, wh::Cell{std::string("厂库")});
    EXPECT_EQ(rows[2].warehouse_type, wh::Cell{});
    EXPECT_EQ(rows[3].warehouse_type, wh::Cell{});
}

TEST_F(Acquisition, CzceMemberPositionsKeepContractRanksAndProductSummaries)
{
    ac::Tushare source(token, std::make_shared<ac::Budget>(500), {}, [&](const auto& body, auto) {
        const auto query = Json::parse(body);
        if (query.at("api_name") == "fut_basic")
            return table(
                contract_fields,
                {contract("TA701.ZCE", "CZCE", "TA", "202701", "20260101", "20270115")});
        const auto symbol = query.at("params").at("symbol").template get<std::string>();
        EXPECT_TRUE(symbol == "PTA" || symbol == "TA2701");
        return table(
            query.at("fields"),
            {{"20261120", symbol, "会员", "123.25", 1, 100, 2, nullptr, nullptr, "CZCE"}});
    });
    const auto rows = source.member_positions("CZCE", "2026-11-20");
    ASSERT_EQ(rows.size(), 2);
    EXPECT_EQ(rows.front().product, "ta");
    EXPECT_EQ(rows.front().contract, wh::Cell{});
    EXPECT_EQ(rows.front().volume, wh::Cell{std::string("123.25")});
    EXPECT_EQ(rows.front().short_position, wh::Cell{});
    EXPECT_EQ(rows.back().contract, wh::Cell{std::string("CZCE/ta/2027-01")});
}

TEST_F(Acquisition, DceMemberPositionsIncludeEveryListedContractWithoutExchangePagination)
{
    ac::Tushare source(token, std::make_shared<ac::Budget>(500), {}, [&](const auto& body, auto) {
        const auto query = Json::parse(body);
        if (query.at("api_name") == "fut_basic")
            return table(
                contract_fields,
                {contract("M2701.DCE", "DCE", "M", "202701", "20260101", "20270115"),
                    contract("M2705.DCE", "DCE", "M", "202705", "20260501", "20270515"),
                    contract("M2609.DCE", "DCE", "M", "202609", "20250901", "20260915")});
        const auto symbol = query.at("params").at("symbol").template get<std::string>();
        if (symbol == "M")
            return table(query.at("fields"), Json::array());
        return table(
            query.at("fields"),
            {{"20261120", symbol, "同一会员", 100, 1, 200, 2, 300, 3, "DCE"}});
    });
    const auto rows = source.member_positions("DCE", "2026-11-20");
    ASSERT_EQ(rows.size(), 2);
    EXPECT_EQ(rows[0].contract, wh::Cell{std::string("DCE/m/2027-01")});
    EXPECT_EQ(rows[1].contract, wh::Cell{std::string("DCE/m/2027-05")});
    EXPECT_EQ(rows[0].long_position, wh::Cell{std::string("200")});
    EXPECT_EQ(rows[1].short_position, wh::Cell{std::string("300")});
}

TEST_F(Acquisition, FundamentalProviderRepliesCannotMixReportDatesOrTruncateAProduct)
{
    Vendor vendor;
    for (const auto& api : {"fut_wsr", "fut_holding", "fut_inv_weekly"})
        for (bool truncated : {false, true}) {
            SCOPED_TRACE(std::string(api) + (truncated ? " truncated" : " foreign date"));
            ac::Tushare source(
                token,
                std::make_shared<ac::Budget>(500),
                {},
                [&](const auto& body, auto stop) {
                    auto reply = Json::parse(vendor(body, stop));
                    if (Json::parse(body).at("api_name") == api) {
                        auto& data = reply.at("data");
                        if (truncated) {
                            const int count = std::string(api) == "fut_wsr" ? 1000
                                : std::string(api) == "fut_holding"         ? 2000
                                                                            : 3000;
                            const auto row = data.at("items").at(0);
                            data["items"] = std::vector<Json>(count, row);
                        } else {
                            const auto& fields = data.at("fields");
                            const auto at = std::find(fields.begin(), fields.end(), "trade_date");
                            data.at("items").at(0).at(at - fields.begin()) = "20260106";
                        }
                    }
                    return reply.dump();
                });
            if (std::string(api) == "fut_wsr")
                EXPECT_THROW(source.warehouse_receipts("SHFE", "2026-01-05"), ac::SourceError);
            else if (std::string(api) == "fut_holding")
                EXPECT_THROW(source.member_positions("SHFE", "2026-01-05"), ac::SourceError);
            else
                EXPECT_THROW(source.inventory("SHFE", "2026-01-05"), ac::SourceError);
        }
}

TEST_F(Acquisition, SettlementFeesKeepTheirUnitsAndCloseTodayFeesStayMissing)
{
    auto vendor = std::make_shared<Vendor>();
    auto source = factory(vendor)({});
    const auto rows = source->settlement("SHFE", "2018-11-14");
    ASSERT_EQ(rows.size(), 2);
    EXPECT_EQ(rows[0].contract, "SHFE/cu/2018-11");
    EXPECT_EQ(std::get<std::string>(rows[0].long_margin_rate), "0.2");
    EXPECT_EQ(std::get<std::string>(rows[0].fee_rate), "0.00005");
    EXPECT_EQ(std::get<std::string>(rows[0].close_today_fee_rate), "0");
    EXPECT_EQ(std::get<std::string>(rows[0].close_today_fee_per_lot), "0");
    EXPECT_EQ(rows[1].product, "al");
    EXPECT_EQ(std::get<std::string>(rows[1].fee_per_lot), "3");
    EXPECT_EQ(std::get<std::string>(rows[1].close_today_fee_rate), "0");
    EXPECT_EQ(std::get<std::string>(rows[1].close_today_fee_per_lot), "6");
    const auto czce = source->settlement("CZCE", "2020-01-05");
    ASSERT_EQ(czce.size(), 2);
    EXPECT_EQ(czce[0].contract, "CZCE/ap/2020-03");
    EXPECT_EQ(czce[0].close_today_fee_rate, wh::Cell{});
    EXPECT_EQ(czce[0].close_today_fee_per_lot, wh::Cell{});
    EXPECT_EQ(czce[1].contract, "CZCE/ma/2027-01");
    EXPECT_EQ(std::get<std::string>(czce[1].fee_rate), "0.00005");
    EXPECT_EQ(std::get<std::string>(czce[1].fee_per_lot), "0");
    EXPECT_EQ(std::get<std::string>(czce[1].close_today_fee_rate), "0.000125");
    EXPECT_EQ(std::get<std::string>(czce[1].close_today_fee_per_lot), "0");
    const auto cffex = source->settlement("CFFEX", "2026-08-03");
    ASSERT_EQ(cffex.size(), 3);
    EXPECT_EQ(cffex[0].contract, "CFFEX/t/2026-09");
    EXPECT_EQ(std::get<std::string>(cffex[0].long_margin_rate), "0.02");
    EXPECT_EQ(std::get<std::string>(cffex[0].fee_rate), "0");
    EXPECT_EQ(std::get<std::string>(cffex[0].fee_per_lot), "3");
    EXPECT_EQ(std::get<std::string>(cffex[0].close_today_fee_rate), "0");
    EXPECT_EQ(std::get<std::string>(cffex[0].close_today_fee_per_lot), "0");
    EXPECT_EQ(cffex[1].contract, "CFFEX/ts/2026-09");
    EXPECT_EQ(std::get<std::string>(cffex[1].long_margin_rate), "0.005");
    EXPECT_EQ(cffex[1].close_today_fee_rate, wh::Cell{});
    EXPECT_EQ(cffex[1].close_today_fee_per_lot, wh::Cell{});
    EXPECT_EQ(cffex[2].contract, "CFFEX/ic/2026-09");
    EXPECT_EQ(std::get<std::string>(cffex[2].long_margin_rate), "0.12");
    EXPECT_EQ(std::get<std::string>(cffex[2].fee_rate), "0.000023");
    EXPECT_EQ(std::get<std::string>(cffex[2].fee_per_lot), "0");
    EXPECT_EQ(std::get<std::string>(cffex[2].close_today_fee_rate), "0.00023");
    EXPECT_EQ(std::get<std::string>(cffex[2].close_today_fee_per_lot), "0");
    const auto dce_early = source->settlement("DCE", "2020-12-31");
    ASSERT_EQ(dce_early.size(), 4);
    EXPECT_EQ(std::get<std::string>(dce_early[2].fee_rate), "0.00006");
    EXPECT_EQ(std::get<std::string>(dce_early[2].fee_per_lot), "0");
    EXPECT_EQ(std::get<std::string>(dce_early[2].close_today_fee_rate), "0.00003");
    EXPECT_EQ(std::get<std::string>(dce_early[3].fee_rate), "0.0003");
    const auto dce = source->settlement("DCE", "2026-11-17");
    ASSERT_EQ(dce.size(), 4);
    EXPECT_EQ(std::get<std::string>(dce[0].long_margin_rate), "0.2");
    EXPECT_EQ(std::get<std::string>(dce[0].fee_rate), "0.0001");
    EXPECT_EQ(std::get<std::string>(dce[0].fee_per_lot), "0");
    EXPECT_EQ(std::get<std::string>(dce[0].close_today_fee_rate), "0.0001");
    EXPECT_EQ(std::get<std::string>(dce[0].close_today_fee_per_lot), "0");
    EXPECT_EQ(std::get<std::string>(dce[1].fee_rate), "0");
    EXPECT_EQ(std::get<std::string>(dce[1].fee_per_lot), "1.5");
    EXPECT_EQ(std::get<std::string>(dce[1].close_today_fee_rate), "0");
    EXPECT_EQ(std::get<std::string>(dce[1].close_today_fee_per_lot), "0");
    EXPECT_EQ(std::get<std::string>(dce[2].fee_per_lot), "0.6");
    EXPECT_EQ(std::get<std::string>(dce[3].fee_rate), "0");
    EXPECT_EQ(std::get<std::string>(dce[3].fee_per_lot), "3");
    // Open-ended DCE fee intervals remain valid past verified_through; unlisted products still fail.
    const auto dce_after = source->settlement("DCE", "2026-11-20");
    ASSERT_EQ(dce_after.size(), 4);
    EXPECT_EQ(std::get<std::string>(dce_after[0].fee_rate), "0.0001");
    EXPECT_EQ(std::get<std::string>(dce_after[3].fee_per_lot), "3");
    EXPECT_FALSE(source->supports("settlement", "GFEX"));
    {
        wh::SourceVersions committed;
        auto incomplete_fees =
            wh::load_exchange_rules(ASTERION_WAREHOUSE_RULES_PATH).dce_settlement_fees;
        incomplete_fees.products.erase("bz");
        auto budget = std::make_shared<ac::Budget>(500);
        ac::Manager manager(
            root / "dce-guard",
            {{"tushare",
                [vendor, budget, incomplete_fees](std::stop_token stop) {
                    return std::make_unique<ac::Tushare>(
                        token,
                        budget,
                        stop,
                        [vendor](const auto& body, auto stop_token) {
                            return (*vendor)(body, stop_token);
                        },
                        incomplete_fees);
                }}},
            [&](const auto& v) {
                committed = v;
            });
        ac::wire::StartAcquisition unverified;
        unverified.set_id("dce-unverified");
        unverified.set_table(::warehouse::TABLE_SETTLEMENT);
        unverified.add_exchanges("DCE");
        unverified.set_first_day("2026-11-13");
        unverified.set_last_day("2026-11-13");
        manager.submit(unverified);
        const auto guard = finished(manager, "dce-unverified");
        EXPECT_EQ(guard.state(), ac::wire::TASK_STATE_FAILED);
        EXPECT_NE(
            guard.error().message().find("missing or unverified trading fee"),
            std::string::npos);
        EXPECT_TRUE(committed.empty());
        wh::Store tushare_store(wh::source_directory(root / "dce-guard", "tushare"), "tushare");
        EXPECT_TRUE(tushare_store.current_identity().empty());
    }
    vendor->settle_margin = 7;
    try {
        source->settlement("SHFE", "2018-11-14");
        FAIL();
    } catch (const ac::SourceError& error) {
        EXPECT_EQ(
            std::string(error.what()),
            "Tushare returned invalid settlement data " "(SHFE 2018-11-14 AL1901.SHF short_margin_rate: margin rate is not a fraction)");
    }
}

TEST_F(Acquisition, UntradedPricesAreMissingAndRepliesNeverExposeCredentials)
{
    Vendor vendor;
    const auto post = [&](const std::string& body, std::stop_token stop) {
        auto reply = vendor(body, stop);
        if (Json::parse(body).at("api_name") == "fut_daily") {
            auto parsed = Json::parse(reply);
            auto& row = parsed["data"]["items"][0];
            row[4] = 0;
            row[5] = 0;
            row[6] = 0;
            row[7] = 8000;
            reply = parsed.dump();
        }
        return reply;
    };
    ac::Tushare source(token, std::make_shared<ac::Budget>(500), {}, post);
    const auto rows = source.daily("SHFE", "2026-01-05");
    for (const auto& price : {rows[0].open, rows[0].high, rows[0].low, rows[0].close})
        EXPECT_EQ(price, wh::Cell{});
    for (const auto& [reply, code] : std::vector<std::pair<std::string, std::string>>{
             {Json{{"code", 40001}, {"msg", "token " + token + " 不正确"}}.dump(),
                 "invalid_credential"},
             {Json{{"code", 2002}, {"msg", token}}.dump(), "permission"},
             {Json{{"code", 40001}, {"msg", "每分钟 " + token}}.dump(), "rate_limit"},
             {"broken " + token, "failed"}
         }) {
        ac::Tushare rejected(token, std::make_shared<ac::Budget>(500), {}, [&](const auto&, auto) {
            return reply;
        });
        try {
            rejected.calendar("SHFE", 2026);
            FAIL();
        } catch (const ac::SourceError& error) {
            EXPECT_EQ(error.code, code);
            EXPECT_EQ(std::string(error.what()).find(token), std::string::npos);
        }
    }
}

TEST_F(Acquisition, TruncationForeignRowsAndInvalidFieldsAreRejected)
{
    for (int failure = 0; failure < 5; ++failure) {
        Vendor vendor;
        ac::Tushare source(
            token,
            std::make_shared<ac::Budget>(500),
            {},
            [&](const auto& body, auto stop) {
                auto response = Json::parse(vendor(body, stop));
                if (Json::parse(body).at("api_name") == "fut_daily") {
                    auto& rows = response["data"]["items"];
                    if (failure == 0) {
                        const auto row = rows[0];
                        for (int n = 1; n < 2000; ++n)
                            rows.push_back(row);
                    }
                    if (failure == 1)
                        rows[0][1] = "20260106";
                    if (failure == 2)
                        rows[0][0] = "RB2605.DCE";
                    if (failure == 3)
                        rows[0][4] = "1.25";
                    if (failure == 4)
                        response["data"]["fields"][1] = "ts_code";
                }
                return response.dump();
            });
        EXPECT_THROW(source.daily("SHFE", "2026-01-05"), ac::SourceError);
    }
}

TEST_F(Acquisition, BudgetCancellationDoesNotWaitForTheMinuteOrSendAgain)
{
    auto budget = std::make_shared<ac::Budget>(1);
    budget->acquire({});
    std::stop_source stop;
    auto waiting = std::async(std::launch::async, [&] {
        EXPECT_THROW(budget->acquire(stop.get_token()), ac::SourceError);
    });
    stop.request_stop();
    ASSERT_EQ(waiting.wait_for(1s), std::future_status::ready);
    waiting.get();
    std::atomic<int> sent = 0;
    ac::Tushare source(token, budget, stop.get_token(), [&](const auto&, auto) {
        ++sent;
        return std::string{};
    });
    EXPECT_THROW(source.calendar("SHFE", 2026), ac::SourceError);
    EXPECT_EQ(sent, 0);
}

TEST_F(Acquisition, SkipsStoredDaysAndDaysEverySourceFoundEmptyUntilRefetched)
{
    auto vendor = std::make_shared<Vendor>();
    vendor->full_calendar = true;
    vendor->empty.insert("20260106");
    // Monday to Thursday, all open.
    const auto week = [](const std::string& id) {
        auto result = request(id);
        result.set_first_day("2026-01-05");
        result.set_last_day("2026-01-08");
        return result;
    };
    ac::Manager manager(root, {{"tushare", factory(vendor)}});
    manager.submit(week("first"));
    const auto first = finished(manager, "first");
    ASSERT_EQ(first.state(), ac::wire::TASK_STATE_SUCCEEDED) << first.error().message();
    EXPECT_EQ(first.items(), 8);
    EXPECT_EQ(first.items_done(), 8);
    EXPECT_EQ(first.items_empty(), 1);
    wh::Store store(root, "tushare");
    const auto original = store.current();
    EXPECT_TRUE(original.partitions.contains("daily/SHFE/2026-01-05"));
    EXPECT_FALSE(original.partitions.contains("daily/SHFE/2026-01-06"));
    // Two trading days after it the empty answer is recorded beside the tasks,
    // not in the dataset, and the day is not asked for again.
    EXPECT_EQ(wh::empty_keys(root, "daily"), std::set<std::string>{"daily/SHFE/2026-01-06"});
    vendor->empty.clear();
    const auto asked = vendor->days.size();
    manager.submit(week("again"));
    const auto again = finished(manager, "again");
    EXPECT_EQ(again.state(), ac::wire::TASK_STATE_SUCCEEDED);
    EXPECT_EQ(vendor->days.size(), asked);
    EXPECT_FALSE(store.current().partitions.contains("daily/SHFE/2026-01-06"));
    // Refetching asks again; a day that now has bars is no longer recorded.
    auto fill = week("fill");
    fill.set_refetch(true);
    manager.submit(fill);
    const auto filled = finished(manager, "fill");
    EXPECT_EQ(filled.state(), ac::wire::TASK_STATE_SUCCEEDED);
    EXPECT_EQ(filled.items(), 8);
    EXPECT_EQ(filled.items_done(), 8);
    EXPECT_EQ(filled.items_empty(), 0);
    EXPECT_TRUE(wh::empty_keys(root, "daily").empty());
    const auto before_refresh = store.current();
    auto refresh = request("refresh");
    refresh.set_first_day("2026-01-05");
    refresh.set_last_day("2026-01-05");
    refresh.set_refetch(true);
    vendor->close = "1616.25";
    manager.submit(refresh);
    EXPECT_EQ(finished(manager, "refresh").state(), ac::wire::TASK_STATE_SUCCEEDED);
    const auto current = store.current();
    EXPECT_EQ(
        std::get<std::string>(store.read(current, "daily/SHFE/2026-01-05")[0][7]),
        "1616.250000");
    EXPECT_EQ(
        std::get<std::string>(store.read(current, "daily/SHFE/2026-01-06")[0][7]),
        "1500.000000");
    EXPECT_EQ(
        std::get<std::string>(store.read(before_refresh, "daily/SHFE/2026-01-05")[0][7]),
        "1500.000000");
    EXPECT_THROW(manager.submit(request("first")), Error);
    manager.stop();
    ac::Manager restarted(root, {{"tushare", factory(vendor)}});
    EXPECT_EQ(restarted.get("first").state(), first.state());
    EXPECT_THROW(restarted.submit(request("first")), Error);
    ac::wire::ListAcquisitionTasks query;
    const auto page = restarted.list(query);
    ASSERT_EQ(page.tasks_size(), 4);
    EXPECT_TRUE(page.next_id().empty());
    // Newest first.
    EXPECT_EQ(page.tasks(0).request().id(), "refresh");
    EXPECT_EQ(page.tasks(3).request().id(), "first");
    query.set_after_id(page.tasks(0).request().id());
    EXPECT_EQ(restarted.list(query).tasks(0).request().id(), page.tasks(1).request().id());
    query.clear_after_id();
    EXPECT_EQ(restarted.list(query).tasks_size(), 4);
}

TEST_F(Acquisition, AnEmptyAnswerBeforeTwoMoreTradingDaysStaysMissing)
{
    // A provider may publish a day late, or after a holiday.
    auto vendor = std::make_shared<Vendor>();
    vendor->full_calendar = true;
    const auto today = std::chrono::floor<std::chrono::days>(
        std::chrono::system_clock::now() + std::chrono::hours(8));
    for (int back = 1; back <= 10; ++back) {
        auto compact = ac::day_text(today - std::chrono::days(back));
        std::erase(compact, '-');
        vendor->empty.insert(compact);
    }
    ac::Manager manager(root, {{"tushare", factory(vendor)}});
    auto recent = request("recent");
    recent.set_first_day(ac::day_text(today - std::chrono::days(10)));
    recent.set_last_day(ac::day_text(today - std::chrono::days(1)));
    manager.submit(recent);
    ASSERT_EQ(finished(manager, "recent").state(), ac::wire::TASK_STATE_SUCCEEDED);
    // The fixture opens on weekdays; only days with two open days after them are final.
    std::vector<std::string> asked;
    for (const auto& day : vendor->days)
        asked.push_back(
            "daily/SHFE/" + day.substr(0, 4) + "-" + day.substr(4, 2) + "-" + day.substr(6));
    std::sort(asked.begin(), asked.end());
    ASSERT_GE(asked.size(), 3);
    EXPECT_EQ(wh::empty_keys(root, "daily"), std::set<std::string>(asked.begin(), asked.end() - 2));
}

TEST_F(Acquisition, DayByDayTasksAskOnlyForTheCalendarsOpenDays)
{
    // The fixture's 2026 calendar opens on the 5th and 6th, closes on the 7th.
    auto vendor = std::make_shared<Vendor>();
    ac::Manager manager(root, {{"tushare", factory(vendor)}});
    auto calendar = request("calendar");
    calendar.set_table(::warehouse::TABLE_CALENDAR);
    manager.submit(calendar);
    ASSERT_EQ(finished(manager, "calendar").state(), ac::wire::TASK_STATE_SUCCEEDED);
    ac::wire::StartAcquisition minutes;
    minutes.set_id("minutes");
    minutes.set_table(::warehouse::TABLE_MINUTES);
    minutes.add_instruments("SHFE/rb/2026-05");
    minutes.set_first_day("2026-01-05");
    minutes.set_last_day("2026-01-08");
    manager.submit(minutes);
    const auto task = finished(manager, "minutes");
    ASSERT_EQ(task.state(), ac::wire::TASK_STATE_SUCCEEDED) << task.error().message();
    EXPECT_EQ(task.items(), 6);
    EXPECT_EQ(task.items_done(), 6);
}

TEST_F(Acquisition, AProviderIsNotAskedForToday)
{
    // A provider's day so far would be stored as the whole day.
    auto vendor = std::make_shared<Vendor>();
    vendor->full_calendar = true;
    ac::Manager manager(root, {{"tushare", factory(vendor)}});
    const auto today = std::chrono::floor<std::chrono::days>(
        std::chrono::system_clock::now() + std::chrono::hours(8));
    auto through_today = request("through-today");
    through_today.set_first_day(ac::day_text(today - std::chrono::days(7)));
    through_today.set_last_day(ac::day_text(today));
    manager.submit(through_today);
    ASSERT_EQ(finished(manager, "through-today").state(), ac::wire::TASK_STATE_SUCCEEDED);
    auto compact = ac::day_text(today);
    std::erase(compact, '-');
    EXPECT_FALSE(vendor->days.empty());
    EXPECT_EQ(std::count(vendor->days.begin(), vendor->days.end(), compact), 0);
}

TEST_F(Acquisition, CompletedTaskVersionsExcludeTheNextTasksCommittedReferences)
{
    auto vendor = std::make_shared<Vendor>();
    std::promise<void> entered;
    std::mutex mutex;
    std::condition_variable_any changed;
    bool released = false;
    vendor->before = [&](const Json& request, std::stop_token stop) {
        if (request.at("api_name") == "fut_daily"
            && request.at("params").at("exchange") == "CZCE") {
            entered.set_value();
            std::unique_lock lock(mutex);
            changed.wait(lock, stop, [&] {
                return released;
            });
            ac::check_stop(stop);
        }
    };
    auto sources = wh::source_versions(root);
    wh::SourceVersions completed;
    ac::Manager manager(root, {{"tushare", factory(vendor)}}, [&](const auto& versions) {
        completed = versions;
    });
    auto first = request("first");
    first.set_first_day("2026-01-05");
    first.set_last_day("2026-01-05");
    manager.submit(first);
    ASSERT_EQ(finished(manager, "first").state(), ac::wire::TASK_STATE_SUCCEEDED);
    sources["tushare"] = completed.at("tushare");

    auto second = request("second");
    second.set_exchanges(0, "CZCE");
    second.set_first_day("2020-01-05");
    second.set_last_day("2020-01-05");
    manager.submit(second);
    ASSERT_EQ(entered.get_future().wait_for(5s), std::future_status::ready);
    const auto in_flight = manager.get("second");
    EXPECT_EQ(in_flight.state(), ac::wire::TASK_STATE_RUNNING);
    EXPECT_EQ(in_flight.items(), 2);
    EXPECT_EQ(in_flight.items_done(), 1);
    wh::Store store(root, "tushare");
    EXPECT_TRUE(store.current().partitions.contains("contracts/CZCE"));
    wh::Store research(wh::source_directory(root, "research"), "research");
    const auto first_version = wh::compose(root, research, sources);
    EXPECT_TRUE(first_version.partitions.contains("daily/SHFE/2026-01-05"));
    EXPECT_FALSE(first_version.partitions.contains("contracts/CZCE"));
    EXPECT_FALSE(first_version.partitions.contains("calendar/CZCE/2020"));

    {
        std::lock_guard lock(mutex);
        released = true;
    }
    changed.notify_all();
    const auto done = finished(manager, "second");
    ASSERT_EQ(done.state(), ac::wire::TASK_STATE_SUCCEEDED) << done.error().message();
    sources["tushare"] = completed.at("tushare");
    const auto second_version = wh::compose(root, research, sources);
    EXPECT_TRUE(second_version.partitions.contains("daily/CZCE/2020-01-05"));
    EXPECT_TRUE(second_version.partitions.contains("contracts/CZCE"));
    EXPECT_TRUE(second_version.partitions.contains("calendar/CZCE/2020"));
    EXPECT_FALSE(research.version(first_version.identity).partitions.contains("contracts/CZCE"));
}

TEST_F(Acquisition, CancellingAnInFlightRequestKeepsFetchedDaysAndDoesNotRetry)
{
    auto vendor = std::make_shared<Vendor>();
    std::promise<void> entered;
    vendor->before = [&](const Json& request, std::stop_token stop) {
        if (request.at("api_name") == "fut_daily"
            && request.at("params").at("trade_date") == "20260106") {
            entered.set_value();
            std::mutex mutex;
            std::unique_lock lock(mutex);
            std::condition_variable_any changed;
            changed.wait(lock, stop, [] {
                return false;
            });
            ac::check_stop(stop);
        }
    };
    auto sources = wh::source_versions(root);
    ac::Manager manager(root, {{"tushare", factory(vendor)}}, [&](const auto& versions) {
        for (const auto& [provider, identity] : versions)
            sources[provider] = identity;
    });
    manager.submit(request("cancel"));
    ASSERT_EQ(entered.get_future().wait_for(5s), std::future_status::ready);
    // A later task waits its turn instead of being refused.
    EXPECT_EQ(manager.submit(request("overlap")).state(), ac::wire::TASK_STATE_QUEUED);
    manager.cancel("overlap");
    manager.cancel("cancel");
    const auto task = finished(manager, "cancel");
    EXPECT_EQ(task.state(), ac::wire::TASK_STATE_CANCELLED);
    EXPECT_EQ(task.requests_sent(), 7);
    EXPECT_EQ(task.items(), 4);
    EXPECT_EQ(task.items_done(), 3);
    wh::Store store(root, "tushare");
    EXPECT_EQ(store.current().partitions.at("settlement/SHFE/2026-01-05").rows, 2);
    EXPECT_EQ(store.current().partitions.at("daily/SHFE/2026-01-05").rows, 1);
    manager.stop();
    wh::Store research(wh::source_directory(root, "research"), "research");
    const auto published = wh::compose(root, research, sources);
    EXPECT_EQ(published.partitions.at("daily/SHFE/2026-01-05").rows, 1);
    const auto calls = vendor->calls.size();
    ac::Manager restarted(root, {{"tushare", factory(vendor)}});
    EXPECT_EQ(restarted.get("cancel").state(), ac::wire::TASK_STATE_CANCELLED);
    EXPECT_EQ(vendor->calls.size(), calls);
}

TEST_F(Acquisition, TasksRunInTurnTheQueueIsBoundedAndShutdownInterruptsProviderWaits)
{
    auto vendor = std::make_shared<Vendor>();
    std::atomic<int> entered = 0;
    vendor->before = [&](const Json&, std::stop_token stop) {
        ++entered;
        std::mutex mutex;
        std::unique_lock lock(mutex);
        std::condition_variable_any changed;
        changed.wait(lock, stop, [] {
            return false;
        });
        ac::check_stop(stop);
    };
    ac::Manager manager(root, {{"tushare", factory(vendor)}});
    for (int i = 0; i < 16; ++i)
        manager.submit(request("task-" + std::to_string(i)));
    const auto deadline = std::chrono::steady_clock::now() + 5s;
    while (entered < 1 && std::chrono::steady_clock::now() < deadline)
        std::this_thread::sleep_for(5ms);
    ASSERT_EQ(entered, 1);
    EXPECT_EQ(manager.get("task-1").state(), ac::wire::TASK_STATE_QUEUED);
    EXPECT_THROW(manager.submit(request("overflow")), Error);
    const auto start = std::chrono::steady_clock::now();
    manager.stop();
    EXPECT_LT(std::chrono::steady_clock::now() - start, 2s);
    EXPECT_EQ(manager.get("task-0").state(), ac::wire::TASK_STATE_CANCELLED);
    EXPECT_THROW(manager.get("task-1"), Error);
    EXPECT_THROW(manager.list({}), Error);
}

TEST_F(Acquisition, ALaterSourceFillsOnlyWhatTheOneBeforeItLacksAndAFailureKeepsTheRest)
{
    struct Daily final : ac::Source
    {
        Daily(std::vector<std::string>& asked, std::set<std::string> holds, bool fails = false)
            : asked(asked),
              holds(std::move(holds)),
              fails(fails)
        {}

        bool supports(std::string_view table, std::string_view exchange) const override
        {
            return table == "daily" && exchange == "SHFE";
        }

        std::vector<wh::DailyBar>
        daily(const std::string& exchange, const std::string& day) override
        {
            asked.push_back(day);
            if (fails)
                throw ac::SourceError("unavailable", "fixture refused");
            if (!holds.contains(day))
                return {};
            return {
                {.exchange = exchange, .product = "rb", .contract = "SHFE/rb/2026-05", .day = day}
            };
        }

        std::vector<std::string>& asked;
        std::set<std::string> holds;
        bool fails;
    };

    std::vector<std::string> first, second;
    ac::Manager manager(
        root,
        {{"shfe",
             [&](auto) {
                 return std::make_unique<Daily>(first, std::set<std::string>{"2026-01-05"});
             }},
            {"sina", [&](auto) {
                 return std::make_unique<Daily>(second, std::set<std::string>{"2026-01-06"});
             }}});
    auto task = request("fill");
    task.set_last_day("2026-01-06");
    task.set_first_day("2026-01-05");
    manager.submit(task);
    const auto filled = finished(manager, "fill");
    ASSERT_EQ(filled.state(), ac::wire::TASK_STATE_SUCCEEDED);
    EXPECT_EQ(filled.items(), 2);
    EXPECT_EQ(filled.items_done(), 2);
    EXPECT_EQ(filled.items_empty(), 0);
    EXPECT_EQ(first, (std::vector<std::string>{"2026-01-05", "2026-01-06"}));
    EXPECT_EQ(second, std::vector<std::string>{"2026-01-06"});
    wh::Store research(wh::source_directory(root, "research"), "research");
    const auto version = wh::compose(root, research, wh::source_versions(root));
    EXPECT_EQ(version.partitions.at("daily/SHFE/2026-01-05").source, "shfe");
    EXPECT_EQ(version.partitions.at("daily/SHFE/2026-01-06").source, "sina");

    // Quarantining the primary partition causes Manager to fetch the fallback source.
    replace_file_durably(root / "acquisition/quarantine.txt", "shfe daily/SHFE/2026-01-05\n");
    std::vector<std::string> q_first, q_second;
    ac::Manager quarantined_mgr(
        root,
        {{"shfe",
             [&](auto) {
                 return std::make_unique<Daily>(q_first, std::set<std::string>{"2026-01-05"});
             }},
            {"sina", [&](auto) {
                 return std::make_unique<Daily>(
                     q_second,
                     std::set<std::string>{"2026-01-05", "2026-01-06"});
             }}});
    task.set_id("quarantine_backfill");
    quarantined_mgr.submit(task);
    const auto backfilled = finished(quarantined_mgr, "quarantine_backfill");
    ASSERT_EQ(backfilled.state(), ac::wire::TASK_STATE_SUCCEEDED);
    EXPECT_EQ(backfilled.items(), 2);
    EXPECT_EQ(backfilled.items_done(), 2);
    EXPECT_EQ(q_first, std::vector<std::string>{"2026-01-06"});
    EXPECT_EQ(q_second, std::vector<std::string>{"2026-01-05"});
    const auto clean = wh::compose(root, research, wh::source_versions(root));
    EXPECT_EQ(clean.partitions.at("daily/SHFE/2026-01-05").source, "sina");
    EXPECT_EQ(clean.partitions.at("daily/SHFE/2026-01-06").source, "sina");

    std::vector<std::string> ignored, kept;
    auto failed_sources = wh::source_versions(root / "broken");
    ac::Manager broken(
        root / "broken",
        {{"shfe",
             [&](auto) {
                 return std::make_unique<Daily>(ignored, std::set<std::string>{}, true);
             }},
            {"sina",
                [&](auto) {
                    return std::make_unique<Daily>(kept, std::set<std::string>{"2026-01-05"});
                }}},
        [&](const auto& versions) {
            for (const auto& [provider, identity] : versions)
                failed_sources[provider] = identity;
        });
    task.set_id("broken");
    task.set_last_day("2026-01-05");
    broken.submit(task);
    const auto failed = finished(broken, "broken");
    EXPECT_EQ(failed.state(), ac::wire::TASK_STATE_FAILED);
    EXPECT_NE(failed.error().message().find("shfe"), std::string::npos);
    wh::Store fallback(wh::source_directory(root / "broken", "sina"), "sina");
    EXPECT_TRUE(fallback.current().partitions.contains("daily/SHFE/2026-01-05"));
    wh::Store kept_research(wh::source_directory(root / "broken", "research"), "research");
    const auto published = wh::compose(root / "broken", kept_research, failed_sources);
    EXPECT_EQ(published.partitions.at("daily/SHFE/2026-01-05").source, "sina");
}

TEST_F(Acquisition, FailedTaskPersistenceIsVisibleAndRecoveryDoesNotResubmit)
{
    auto vendor = std::make_shared<Vendor>();
    std::promise<void> entered, fenced;
    std::mutex mutex;
    std::condition_variable_any changed;
    bool release_failure = false, release_fence = false;
    std::atomic<int> attempts = 0;
    std::atomic<int> notifications = 0;
    vendor->before = [&](const Json&, std::stop_token stop) {
        const auto attempt = ++attempts;
        if (attempt > 2)
            return;
        std::unique_lock lock(mutex);
        (attempt == 1 ? entered : fenced).set_value();
        changed.wait(lock, stop, [&] {
            return attempt == 1 ? release_failure : release_fence;
        });
        ac::check_stop(stop);
        if (attempt == 1) {
            fail_next_directory_syncs_for_testing(1);
            throw ac::SourceError("unavailable", "fixture provider stopped");
        }
    };
    ac::wire::AcquisitionTask failed;
    {
        ac::Manager manager(root, {{"tushare", factory(vendor)}}, [&](const auto&) {
            ++notifications;
        });
        manager.submit(request("disk"));
        ASSERT_EQ(entered.get_future().wait_for(5s), std::future_status::ready);
        manager.submit(request("fence"));
        {
            std::lock_guard lock(mutex);
            release_failure = true;
        }
        changed.notify_all();
        // The next worker has started, so the failed task's future is ready.
        ASSERT_EQ(fenced.get_future().wait_for(5s), std::future_status::ready);
        EXPECT_EQ(notifications, 1);
        failed = manager.get("disk");
        EXPECT_EQ(failed.state(), ac::wire::TASK_STATE_FAILED);
        EXPECT_TRUE(failed.has_finished_ms());
        EXPECT_EQ(failed.error().code(), ::common::ERROR_CODE_UNAVAILABLE);
        EXPECT_NE(failed.error().message().find("fixture provider stopped"), std::string::npos);
        EXPECT_NE(failed.error().message().find("task state was not saved"), std::string::npos);
        const auto listed = manager.list({});
        EXPECT_EQ(listed.tasks_size(), 2);
        for (const auto& task : listed.tasks())
            if (task.request().id() == "disk")
                EXPECT_EQ(task.SerializeAsString(), failed.SerializeAsString());

        fail_next_directory_syncs_for_testing(1);
        EXPECT_THROW(manager.submit(request("blocked")), std::runtime_error);
        EXPECT_FALSE(fs::exists(root / "acquisition/blocked.pb"));
        EXPECT_EQ(manager.get("disk").SerializeAsString(), failed.SerializeAsString());
        EXPECT_EQ(attempts, 2);
        EXPECT_EQ(notifications, 1);
        fail_next_directory_syncs_for_testing(0);
        EXPECT_EQ(manager.submit(request("next")).state(), ac::wire::TASK_STATE_QUEUED);
        EXPECT_EQ(manager.get("disk").SerializeAsString(), failed.SerializeAsString());
        EXPECT_EQ(attempts, 2);
        EXPECT_EQ(notifications, 1);
        {
            std::lock_guard lock(mutex);
            release_fence = true;
        }
        changed.notify_all();
        EXPECT_EQ(finished(manager, "fence").state(), ac::wire::TASK_STATE_SUCCEEDED);
        EXPECT_EQ(finished(manager, "next").state(), ac::wire::TASK_STATE_SUCCEEDED);
        manager.stop();
    }
    const auto calls = attempts.load();
    ac::Manager restarted(root, {{"tushare", factory(vendor)}});
    EXPECT_EQ(restarted.get("disk").SerializeAsString(), failed.SerializeAsString());
    EXPECT_EQ(attempts, calls);
}

TEST_F(Acquisition, FailedCompletionPersistenceKeepsCommittedDataAndReportsFailure)
{
    auto vendor = std::make_shared<Vendor>();
    auto sources = wh::source_versions(root);
    wh::SourceVersions committed;
    std::promise<void> completed;
    int notifications = 0;
    ac::Manager manager(root, {{"tushare", factory(vendor)}}, [&](const auto& versions) {
        committed = versions;
        ++notifications;
        fail_next_directory_syncs_for_testing(1);
        completed.set_value();
    });
    manager.submit(request("disk"));
    ASSERT_EQ(completed.get_future().wait_for(5s), std::future_status::ready);
    manager.stop();
    const auto task = manager.get("disk");
    EXPECT_EQ(task.state(), ac::wire::TASK_STATE_FAILED);
    EXPECT_FALSE(task.error().message().empty());
    EXPECT_EQ(task.items_done(), task.items());
    EXPECT_EQ(manager.list({}).tasks(0).SerializeAsString(), task.SerializeAsString());
    EXPECT_EQ(notifications, 1);
    wh::Store source(root, "tushare");
    ASSERT_EQ(committed.at("tushare"), source.current().identity);
    EXPECT_TRUE(source.current().partitions.contains("daily/SHFE/2026-01-05"));
    wh::Store research(wh::source_directory(root, "research"), "research");
    sources["tushare"] = committed.at("tushare");
    const auto published = wh::compose(root, research, sources);
    EXPECT_TRUE(published.partitions.contains("daily/SHFE/2026-01-05"));
    EXPECT_EQ(notifications, 1);
}

TEST_F(Acquisition, ADamagedTaskFileCostsOnlyThatTask)
{
    auto vendor = std::make_shared<Vendor>();
    fs::create_directories(root / "acquisition");
    std::ofstream(root / "acquisition/damaged.pb") << "not a task";
    ac::Manager manager(root, {{"tushare", factory(vendor)}});
    EXPECT_EQ(
        finished(manager, manager.submit(request("next")).request().id()).state(),
        ac::wire::TASK_STATE_SUCCEEDED);
    EXPECT_EQ(manager.list({}).tasks_size(), 1);
    EXPECT_THROW(manager.get("damaged"), std::runtime_error);
}

TEST_F(Acquisition, MarketRestartMarksUnfinishedTasksAndServesIndependentReadOnlyClients)
{
    testing_support::WarehouseHost host(root);
    create_directories_durably(root / "data/acquisition");
    ac::wire::AcquisitionTask pending;
    *pending.mutable_request() = request("interrupted");
    pending.set_state(ac::wire::TASK_STATE_RUNNING);
    pending.set_started_ms(1);
    replace_file_durably(root / "data/acquisition/interrupted.pb", pending.SerializeAsString());
    host.start();
    const auto call = [&](testing_support::WarehouseChannel& channel,
                          ::warehouse::Request request) {
        request.set_id(1);
        channel.send(request.SerializeAsString(), 5s);
        ::warehouse::Response result;
        EXPECT_TRUE(result.ParseFromString(channel.receive(5s)));
        return result;
    };
    auto one = host.open(), two = host.open();
    ::warehouse::Request query;
    query.mutable_get_acquisition_task()->set_id("interrupted");
    const auto result = call(one, query);
    ASSERT_TRUE(result.has_get_acquisition_task()) << result.DebugString();
    EXPECT_EQ(result.get_acquisition_task().state(), ac::wire::TASK_STATE_INTERRUPTED);
    EXPECT_GT(result.get_acquisition_task().finished_ms(), 0);
    one = host.open();
    query.mutable_list_acquisition_tasks();
    EXPECT_EQ(
        call(two, query).list_acquisition_tasks().tasks(0).state(),
        ac::wire::TASK_STATE_INTERRUPTED);
    query.mutable_get_status();
    EXPECT_TRUE(call(one, query).has_get_status());
}

Json minute_row(const std::string& time, int close = 3100)
{
    return Json::array({"RB2605.SHF", time, close, close + 2, close - 1, close, 3, 30000, 2000});
}

TEST_F(Acquisition, MinutesKeepNightTradingDatesAndContractScopedPartitions)
{
    auto vendor = std::make_shared<Vendor>();
    vendor->minutes = {
        minute_row("2026-01-05 09:01:00"),
        minute_row("2026-01-05 21:01:00", 3101),
        minute_row("2026-01-06 09:01:00", 3102)
    };
    ac::Manager manager(root, {{"tushare", factory(vendor)}});
    auto task = request("minutes");
    task.set_table(::warehouse::TABLE_MINUTES);
    task.clear_exchanges();
    task.add_instruments("SHFE/rb/2026-05");
    task.set_first_day("2026-01-05");
    task.set_last_day("2026-01-07");
    manager.submit(task);
    const auto done = finished(manager, "minutes");
    ASSERT_EQ(done.state(), ac::wire::TASK_STATE_SUCCEEDED) << done.error().message();
    EXPECT_EQ(done.items(), 6);
    EXPECT_EQ(done.items_done(), 6);
    EXPECT_EQ(done.items_empty(), 0);
    EXPECT_EQ(vendor->minute_offsets, (std::vector<std::size_t>{0}));
    wh::Store store(root, "tushare");
    const auto version = store.current();
    ASSERT_EQ(version.partitions.size(), 8);
    EXPECT_TRUE(version.partitions.contains("calendar/SHFE/2026"));
    EXPECT_TRUE(version.partitions.contains("contracts/SHFE"));
    EXPECT_TRUE(version.partitions.contains("settlement/SHFE/2026-01-05"));
    EXPECT_TRUE(version.partitions.contains("daily/SHFE/2026-01-05"));
    EXPECT_FALSE(version.partitions.contains("minutes/SHFE/2026-01-06"));
    const auto rows = store.read(version, "minutes/SHFE/2026-01-06/rb/2026-05");
    ASSERT_EQ(rows.size(), 2);
    EXPECT_EQ(std::get<std::int64_t>(rows[0][4]), 1767618000000);
    EXPECT_FALSE(std::get<bool>(rows[0][5]));
    EXPECT_EQ(rows[0][11], wh::Cell{});
    EXPECT_EQ(std::get<std::string>(rows[0][9]), "3101.000000");
    task.set_id("repeat");
    manager.submit(task);
    EXPECT_EQ(finished(manager, "repeat").state(), ac::wire::TASK_STATE_SUCCEEDED);
    EXPECT_EQ(vendor->minute_offsets.size(), 1);
    task.clear_instruments();
    task.set_id("no-contract");
    EXPECT_THROW(manager.submit(task), std::invalid_argument);
}

TEST_F(Acquisition, AProductWithoutDaysCoversTheListedLivesOfItsContracts)
{
    auto vendor = std::make_shared<Vendor>();
    vendor->full_calendar = true;
    ac::Manager manager(root, {{"tushare", factory(vendor)}});
    auto task = request("product");
    task.clear_exchanges();
    task.clear_first_day();
    task.clear_last_day();
    task.add_instruments("SHFE/rb");
    manager.submit(task);
    const auto done = finished(manager, "product");
    ASSERT_EQ(done.state(), ac::wire::TASK_STATE_SUCCEEDED) << done.error().message();
    // The fixture lists RB2605 from 2025-08-01 to 2026-05-15.
    ASSERT_FALSE(vendor->days.empty());
    EXPECT_EQ(vendor->days.front(), "20250801");
    EXPECT_EQ(vendor->days.back(), "20260515");

    auto unknown = task;
    unknown.set_id("unknown");
    unknown.set_instruments(0, "SHFE/cu");
    manager.submit(unknown);
    EXPECT_EQ(finished(manager, "unknown").state(), ac::wire::TASK_STATE_FAILED);
    auto both = request("both");
    both.add_instruments("SHFE/rb");
    EXPECT_THROW(manager.submit(both), std::invalid_argument);
    auto open = request("open");
    open.clear_last_day();
    EXPECT_THROW(manager.submit(open), std::invalid_argument);
}

TEST_F(Acquisition, AContractWithoutDaysTakesTheMinutesOfItsListedLife)
{
    auto vendor = std::make_shared<Vendor>();
    vendor->full_calendar = true;
    vendor->minutes = {
        minute_row("2025-07-31 09:01:00"),
        minute_row("2025-08-01 09:01:00"),
        minute_row("2026-05-15 09:01:00"),
        minute_row("2026-05-18 09:01:00")
    };
    ac::Manager manager(root, {{"tushare", factory(vendor)}});
    auto task = request("life");
    task.set_table(::warehouse::TABLE_MINUTES);
    task.clear_exchanges();
    task.clear_first_day();
    task.clear_last_day();
    task.add_instruments("SHFE/rb/2026-05");
    manager.submit(task);
    const auto done = finished(manager, "life");
    ASSERT_EQ(done.state(), ac::wire::TASK_STATE_SUCCEEDED) << done.error().message();
    std::set<std::string> minutes;
    for (const auto& [key, part] : wh::Store(root, "tushare").current().partitions)
        if (key.starts_with("minutes/"))
            minutes.insert(key);
    EXPECT_EQ(
        minutes,
        (std::set<std::string>{
            "minutes/SHFE/2025-08-01/rb/2026-05",
            "minutes/SHFE/2026-05-15/rb/2026-05"
        }));
}

TEST_F(Acquisition, ADayByDayTaskPublishesVersionsInBatches)
{
    // Each version lists every partition, so one version per day grows the
    // store quadratically.
    auto vendor = std::make_shared<Vendor>();
    vendor->full_calendar = true;
    std::size_t weekdays = 0;
    for (auto day = ac::day_of("2025-08-01"); day <= ac::day_of("2026-05-15");
        day += std::chrono::days(1))
        if (std::chrono::weekday(day).iso_encoding() < 6) {
            vendor->minutes.push_back(minute_row(ac::day_text(day) + " 09:01:00"));
            ++weekdays;
        }
    ac::Manager manager(root, {{"tushare", factory(vendor)}});
    auto task = request("year");
    task.set_table(::warehouse::TABLE_MINUTES);
    task.clear_exchanges();
    task.add_instruments("SHFE/rb/2026-05");
    task.set_first_day("2025-08-01");
    task.set_last_day("2026-05-15");
    manager.submit(task);
    const auto done = finished(manager, "year");
    ASSERT_EQ(done.state(), ac::wire::TASK_STATE_SUCCEEDED) << done.error().message();
    wh::Store store(root, "tushare");
    EXPECT_EQ(store.current().partitions.size(), 3 * weekdays + 3);
    const auto versions =
        std::distance(fs::directory_iterator(store.root() / "versions"), fs::directory_iterator{});
    EXPECT_LE(versions, 10);
}

TEST_F(Acquisition, FullMinutePagesAdvanceAndRepeatedPagesFail)
{
    auto vendor = std::make_shared<Vendor>();
    vendor->full_calendar = true;
    for (auto day = ac::day_of("2026-01-05"); day <= ac::day_of("2026-01-30");
        day += std::chrono::days(1)) {
        if (std::chrono::weekday(day).iso_encoding() >= 6)
            continue;
        for (int hour : {9, 10, 11, 13, 14, 21, 22})
            for (int minute = 0; minute < 60; ++minute) {
                if (hour == 10 && minute == 30)
                    continue;
                char clock[16];
                std::snprintf(clock, sizeof(clock), " %02d:%02d:00", hour, minute);
                vendor->minutes.push_back(minute_row(ac::day_text(day) + clock));
            }
    }
    ASSERT_GT(vendor->minutes.size(), 8000);
    std::reverse(vendor->minutes.begin(), vendor->minutes.end());
    auto source = factory(vendor)({});
    const auto rows = source->minutes("SHFE/rb/2026-05", "2026-01-05");
    ASSERT_FALSE(rows.empty());
    EXPECT_EQ(vendor->minute_offsets, (std::vector<std::size_t>{0, 8000}));
    EXPECT_TRUE(std::is_sorted(rows.begin(), rows.end(), [](const auto& a, const auto& b) {
        return a.start_ms < b.start_ms;
    }));
    source->minutes("SHFE/rb/2026-05", "2026-01-06");
    EXPECT_EQ(vendor->minute_offsets.size(), 2);
    ac::Tushare repeated(
        token,
        std::make_shared<ac::Budget>(500),
        {},
        [&](const std::string& body, auto stop) {
            auto request = Json::parse(body);
            if (request.at("api_name") == "ft_mins")
                request["params"]["offset"] = 0;
            return (*vendor)(request.dump(), stop);
        });
    EXPECT_THROW(repeated.minutes("SHFE/rb/2026-05", "2026-01-05"), ac::SourceError);
}

TEST_F(Acquisition, InvalidMinuteLabelsVolumesAndContractIdentityAreRejected)
{
    for (int failure = 0; failure < 4; ++failure) {
        auto vendor = std::make_shared<Vendor>();
        auto row = minute_row("2026-01-06 09:01:00");
        if (failure == 0)
            row[1] = "2026-01-06 10:30:00";
        if (failure == 1)
            row[6] = 1.5;
        if (failure == 2)
            row[0] = "CU2605.SHF";
        if (failure == 3)
            row[1] = "2026-01-06 09:01:30";
        vendor->minutes.push_back(row);
        EXPECT_THROW(
            factory(vendor)({})->minutes("SHFE/rb/2026-05", "2026-01-06"),
            ac::SourceError);
    }

    // Zero-volume 10:30:00 morning-break noise is filtered without failing the window.
    auto vendor = std::make_shared<Vendor>();
    auto break_noise = minute_row("2026-01-06 10:30:00");
    break_noise[6] = 0;
    vendor->minutes = {
        minute_row("2026-01-06 10:15:00", 3100),
        break_noise,
        minute_row("2026-01-06 10:31:00", 3102)
    };
    const auto kept = factory(vendor)({})->minutes("SHFE/rb/2026-05", "2026-01-06");
    ASSERT_EQ(kept.size(), 2U);
    EXPECT_EQ(std::get<std::string>(kept[0].close), "3100");
    EXPECT_EQ(std::get<std::string>(kept[1].close), "3102");
}

TEST_F(Acquisition, Pre2024ShanghaiSettlementAutomaticallyFetchesTushareCloseTodayFallback)
{
    auto vendor = std::make_shared<Vendor>();
    vendor->full_calendar = true;
    std::vector<std::string> shfe_days;
    const std::string pre_2024 = R"({"report_date":"20230510","o_code":0,"o_cursor":[
        {"INSTRUMENTID":"cu1811","SPECLONGMARGINRATIO":0.10,"SPECSHORTMARGINRATIO":0.11,
        "TRADEFEERATIO":0.04,"TRADEFEEUNIT":0}]})";
    const std::string post_2024 = R"({"report_date":"20241030","o_code":"0000","o_cursor":[
        {"INSTRUMENTID":"cu1811","SPECLONGMARGINRATIO":0.10,"SPECSHORTMARGINRATIO":0.11,
        "TRADEFEERATIO":0.04,"TRADEFEEUNIT":0,"TTRADEFEERATIO":0.02,"TTRADEFEEUNIT":0}]})";
    auto budget = std::make_shared<ac::Budget>(500);
    ac::Manager manager(
        root,
        {{"shfe",
             [&](auto stop) {
                 return std::make_unique<ac::Exchange>(
                     "SHFE",
                     budget,
                     stop,
                     [&](const ac::HttpRequest& req, auto) {
                         if (req.path.find("20230510") != std::string::npos) {
                             shfe_days.push_back("2023-05-10");
                             return ac::HttpReply{200, pre_2024};
                         }
                         shfe_days.push_back("2024-10-30");
                         return ac::HttpReply{200, post_2024};
                     });
             }},
            {"tushare", factory(vendor)}});

    ac::wire::StartAcquisition early;
    early.set_id("early");
    early.set_table(::warehouse::TABLE_SETTLEMENT);
    early.add_exchanges("SHFE");
    early.set_first_day("2023-05-10");
    early.set_last_day("2023-05-10");
    manager.submit(early);
    const auto early_done = finished(manager, "early");
    ASSERT_EQ(early_done.state(), ac::wire::TASK_STATE_SUCCEEDED) << early_done.error().message();
    EXPECT_EQ(early_done.items(), 1);
    EXPECT_EQ(early_done.items_done(), 1);

    vendor->calls.clear();
    ac::wire::StartAcquisition modern;
    modern.set_id("modern");
    modern.set_table(::warehouse::TABLE_SETTLEMENT);
    modern.add_exchanges("SHFE");
    modern.set_first_day("2024-10-30");
    modern.set_last_day("2024-10-30");
    manager.submit(modern);
    const auto modern_done = finished(manager, "modern");
    ASSERT_EQ(modern_done.state(), ac::wire::TASK_STATE_SUCCEEDED) << modern_done.error().message();
    EXPECT_EQ(std::ranges::count(vendor->calls, "fut_settle"), 0);

    wh::Store research(wh::source_directory(root, "research"), "research");
    const auto composed = wh::compose(root, research, wh::source_versions(root));
    EXPECT_EQ(composed.partitions.at("settlement/SHFE/2023-05-10").source, "shfe+tushare");
    EXPECT_EQ(composed.partitions.at("settlement/SHFE/2024-10-30").source, "shfe");
}

// An update's market tasks, without the reports that follow them.
std::vector<ac::wire::StartAcquisition>
market_requests(const fs::path& root, const std::string& day, const std::string& prefix)
{
    auto requests = ac::update_requests(root, day, prefix);
    std::erase_if(requests, [](const auto& request) {
        return request.table() == ac::wire::TABLE_WAREHOUSE_RECEIPTS
            || request.table() == ac::wire::TABLE_MEMBER_POSITIONS
            || request.table() == ac::wire::TABLE_INVENTORY;
    });
    return requests;
}

} // namespace

TEST_F(Acquisition, AnUpdateBringsEachAcquiredTableToYesterday)
{
    wh::Store research(wh::source_directory(root, "research"), "research");
    {
        auto writer = research.writer();
        std::vector<wh::CalendarDay> calendar;
        for (const auto* day : {"2026-10-28", "2026-10-29", "2026-10-30"})
            calendar.push_back({"SHFE", day, true, {}});
        writer.put("calendar/SHFE/2026", wh::rows(calendar));
        wh::Contract listed{.exchange = "SHFE", .contract = "SHFE/rb/2027-01", .product = "rb"};
        listed.list_date = "2026-01-16";
        listed.delist_date = "2027-01-15";
        writer.put("contracts/SHFE", wh::rows(std::vector{listed}));
        writer.put(
            "daily/SHFE/2026-10-28",
            wh::rows(std::vector<wh::DailyBar>{{"SHFE", "rb", "SHFE/rb/2027-01", "2026-10-28"}}));
        writer.put(
            "settlement/SHFE/2026-10-30",
            wh::rows(std::vector<wh::Settlement>{{"SHFE", "rb", "SHFE/rb/2027-01", "2026-10-30"}}));
        writer.put(
            "minutes/SHFE/2026-10-29/rb/2027-01",
            wh::rows(std::vector<wh::MinuteBar>{{"SHFE", "rb", "SHFE/rb/2027-01", "2026-10-29"}}));
        writer.commit();
    }

    // Daily and minutes end before the last open day; settlement lacks the
    // earliest acquired daily bar (2026-10-28), so update backfills it.
    auto requests = market_requests(root, "2026-10-30", "update-1");
    ASSERT_EQ(requests.size(), 3);
    EXPECT_EQ(requests[0].id(), "update-1-daily");
    EXPECT_EQ(requests[0].table(), ac::wire::TABLE_DAILY);
    EXPECT_EQ(requests[0].first_day(), "2026-10-29");
    EXPECT_EQ(requests[0].last_day(), "2026-10-30");
    EXPECT_EQ(
        std::vector<std::string>(requests[0].exchanges().begin(), requests[0].exchanges().end()),
        std::vector<std::string>{"SHFE"});
    EXPECT_EQ(requests[1].table(), ac::wire::TABLE_MINUTES);
    EXPECT_EQ(requests[1].first_day(), "2026-10-30");
    EXPECT_TRUE(requests[1].last_day().empty());
    EXPECT_EQ(requests[1].instruments(0), "SHFE/rb/2027-01");
    EXPECT_EQ(requests[2].table(), ac::wire::TABLE_SETTLEMENT);
    EXPECT_EQ(requests[2].first_day(), "2026-10-28");
    EXPECT_EQ(requests[2].last_day(), "2026-10-30");

    // Once 2026-10-28 has its settlement parameters, the daily update
    // (2026-10-29..30) already spans the remaining days without extra tasks.
    {
        auto healed = research.writer();
        healed.put(
            "settlement/SHFE/2026-10-28",
            wh::rows(std::vector<wh::Settlement>{{"SHFE", "rb", "SHFE/rb/2027-01", "2026-10-28"}}));
        healed.commit();
    }
    requests = market_requests(root, "2026-10-30", "update-covered");
    ASSERT_EQ(requests.size(), 2);

    // A new year without its calendar asks for the calendar first and brings
    // standalone parameter tables into the new year too.
    {
        auto standalone = research.writer();
        standalone.put(
            "calendar/DCE/2026",
            wh::rows(std::vector<wh::CalendarDay>{{"DCE", "2026-10-30", true, {}}}));
        standalone.put(
            "settlement/DCE/2026-10-30",
            wh::rows(std::vector<wh::Settlement>{{"DCE", "m", "DCE/m/2027-01", "2026-10-30"}}));
        standalone.commit();
    }
    requests = market_requests(root, "2027-01-04", "update-2");
    ASSERT_EQ(requests.size(), 4);
    EXPECT_EQ(requests[0].table(), ac::wire::TABLE_CALENDAR);
    EXPECT_EQ(requests[0].exchanges(0), "DCE");
    EXPECT_EQ(requests[0].exchanges(1), "SHFE");
    EXPECT_EQ(requests[0].first_day(), "2027-01-04");
    EXPECT_EQ(requests[3].table(), ac::wire::TABLE_SETTLEMENT);
    EXPECT_EQ(requests[3].exchanges(0), "DCE");
    EXPECT_EQ(requests[3].first_day(), "2027-01-01");
    EXPECT_EQ(requests[3].last_day(), "2027-01-04");
}

TEST_F(Acquisition, ContractTablesAreRequestedForExchangesWithoutOneOrAllOnRefresh)
{
    wh::Store research(wh::source_directory(root, "research"), "research");
    wh::Contract listed{.exchange = "SHFE", .contract = "SHFE/rb/2027-01", .product = "rb"};
    listed.list_date = "2026-01-16";
    listed.delist_date = "2027-01-15";
    {
        auto writer = research.writer();
        writer.put("contracts/SHFE", wh::rows(std::vector{listed}));
        writer.commit();
    }
    const std::vector<std::string> exchanges{"SHFE", "DCE"};

    const auto missing = ac::contracts_request(root, exchanges, "2026-10-30", "contracts-1", true);
    ASSERT_TRUE(missing);
    EXPECT_EQ(
        std::vector<std::string>(missing->exchanges().begin(), missing->exchanges().end()),
        std::vector<std::string>{"DCE"});
    EXPECT_TRUE(missing->refetch());
    EXPECT_FALSE(ac::contracts_request(root, {"SHFE"}, "2026-10-30", "contracts-2", true));
    EXPECT_EQ(
        ac::contracts_request(root, exchanges, "2026-10-30", "contracts-3", false)
            ->exchanges_size(),
        2);

    auto again = research.writer();
    again.put("contracts/SHFE", wh::rows(std::vector{listed}));
    EXPECT_EQ(again.commit().identity, research.current().identity);
}

TEST_F(Acquisition, ThePriceTickCheckCoversEachExchangesLastOpenDay)
{
    EXPECT_FALSE(ac::price_ticks_request(root, {"SHFE"}, "2026-11-01", "price-ticks-0"));
    wh::Store research(wh::source_directory(root, "research"), "research");
    {
        auto writer = research.writer();
        std::vector<wh::CalendarDay> calendar;
        for (const auto* day : {"2026-10-29", "2026-10-30", "2026-11-02"})
            calendar.push_back({"SHFE", day, true, {}});
        writer.put("calendar/SHFE/2026", wh::rows(calendar));
        writer.commit();
    }

    const auto request =
        ac::price_ticks_request(root, {"SHFE", "DCE"}, "2026-11-01", "price-ticks-1");
    ASSERT_TRUE(request);
    EXPECT_EQ(request->table(), ac::wire::TABLE_PRICE_TICKS);
    ASSERT_EQ(request->exchanges_size(), 1);
    EXPECT_EQ(request->exchanges(0), "SHFE");
    EXPECT_EQ(request->first_day(), "2026-10-30");
    EXPECT_EQ(request->last_day(), "2026-11-01");
}

TEST_F(Acquisition, AMarketTaskRunsAheadOfAReportBackfillWhichThenContinues)
{
    auto vendor = std::make_shared<Vendor>();
    vendor->fundamental_value = "353.123456";
    ac::Manager manager(root, {{"tushare", factory(vendor)}});
    bool submitted = false;
    vendor->before = [&](const Json& query, std::stop_token) {
        if (query.at("api_name") == "fut_inv_weekly" && !std::exchange(submitted, true)) {
            auto market = request("market");
            market.set_first_day("2026-01-05");
            market.set_last_day("2026-01-05");
            manager.submit(market);
        }
    };
    auto reports = request("reports");
    reports.set_table(::warehouse::TABLE_INVENTORY);
    reports.set_first_day("2026-01-05");
    reports.set_last_day("2026-01-09");
    manager.submit(reports);

    ASSERT_EQ(finished(manager, "reports").state(), ac::wire::TASK_STATE_SUCCEEDED);
    ASSERT_EQ(finished(manager, "market").state(), ac::wire::TASK_STATE_SUCCEEDED);
    const auto first = std::ranges::find(vendor->calls, "fut_inv_weekly");
    const auto market = std::ranges::find(vendor->calls, "fut_daily");
    const auto last = std::ranges::find(vendor->calls | std::views::reverse, "fut_inv_weekly");
    ASSERT_NE(market, vendor->calls.end());
    EXPECT_LT(first, market);
    EXPECT_GT(last.base() - 1, market);
}

TEST_F(Acquisition, AReportTaskThatGaveWayKeepsTheMarketTasksNewerData)
{
    auto vendor = std::make_shared<Vendor>();
    vendor->fundamental_value = "353.123456";
    std::mutex mutex;
    wh::SourceVersions published;
    ac::Manager manager(
        root,
        {{"tushare", factory(vendor)}},
        [&](const wh::SourceVersions& committed) {
            std::lock_guard lock(mutex);
            for (const auto& [provider, version] : committed)
                published[provider] = version;
        });
    bool submitted = false;
    vendor->before = [&](const Json& query, std::stop_token) {
        if (query.at("api_name") == "fut_inv_weekly" && !std::exchange(submitted, true)) {
            auto market = request("market");
            market.set_first_day("2026-01-05");
            market.set_last_day("2026-01-05");
            manager.submit(market);
        }
    };
    auto reports = request("reports");
    reports.set_table(::warehouse::TABLE_INVENTORY);
    reports.set_first_day("2026-01-05");
    reports.set_last_day("2026-01-05");
    manager.submit(reports);

    ASSERT_EQ(finished(manager, "reports").state(), ac::wire::TASK_STATE_SUCCEEDED);
    ASSERT_EQ(finished(manager, "market").state(), ac::wire::TASK_STATE_SUCCEEDED);
    std::lock_guard lock(mutex);
    EXPECT_EQ(published.at("tushare"), wh::source_versions(root).at("tushare"));
}

TEST_F(Acquisition, AnEmptyWarehouseListsProductsAfterItsContractRefresh)
{
    auto vendor = std::make_shared<Vendor>();
    ac::Manager manager(root, {{"tushare", factory(vendor)}});
    manager.submit(*ac::contracts_request(root, {"SHFE"}, "2026-10-30", "contracts-1", true));
    const auto task = finished(manager, "contracts-1");
    ASSERT_EQ(task.state(), ac::wire::TASK_STATE_SUCCEEDED) << task.error().message();
    wh::Store research(wh::source_directory(root, "research"), "research");
    const auto version = wh::compose(root, research, wh::source_versions(root)).identity;
    ::warehouse::DatasetRef wanted;
    wanted.set_version(version);
    EXPECT_GT(wh::Reader(root).coverage(wanted).products_size(), 0);
}

TEST_F(Acquisition, FundamentalReportsFollowTheDaysAnExchangeHasMarketBarsFor)
{
    wh::Store research(wh::source_directory(root, "research"), "research");
    auto writer = research.writer();
    writer.put(
        "calendar/SHFE/2026",
        wh::rows(
            std::vector<wh::CalendarDay>{
                {"SHFE", "2026-01-02", true, {}},
                {"SHFE", "2026-01-05", true, {}},
                {"SHFE", "2026-01-06", true, {}}
            }));
    for (const auto* day : {"2026-01-05", "2026-01-06"})
        writer.put(
            std::string("daily/SHFE/") + day,
            wh::rows(std::vector<wh::DailyBar>{{"SHFE", "rb", "SHFE/rb/2027-01", day}}),
            {day});
    writer.put(
        "warehouse_receipts/SHFE/2026-01-05",
        wh::rows(
            std::vector<wh::WarehouseReceipt>{
                {.exchange = "SHFE", .product = "rb", .day = "2026-01-05"}
            }),
        {"2026-01-05"});
    writer.commit();
    const auto requests = ac::update_requests(root, "2026-01-06", "update-1");
    const auto of = [&](ac::wire::Table table) {
        return std::ranges::find(requests, table, &ac::wire::StartAcquisition::table);
    };
    ASSERT_NE(of(ac::wire::TABLE_WAREHOUSE_RECEIPTS), requests.end());
    EXPECT_EQ(of(ac::wire::TABLE_WAREHOUSE_RECEIPTS)->first_day(), "2026-01-06");
    ASSERT_NE(of(ac::wire::TABLE_MEMBER_POSITIONS), requests.end());
    EXPECT_EQ(of(ac::wire::TABLE_MEMBER_POSITIONS)->first_day(), "2026-01-05");
    EXPECT_EQ(of(ac::wire::TABLE_MEMBER_POSITIONS)->last_day(), "2026-01-06");
    ASSERT_NE(of(ac::wire::TABLE_INVENTORY), requests.end());
    EXPECT_EQ(requests.back().table(), ac::wire::TABLE_INVENTORY);
}

TEST_F(Acquisition, AnUpdateResumesEachExchangeAtItsOwnGap)
{
    struct Daily final : ac::Source
    {
        explicit Daily(std::set<std::string>& asked)
            : asked(asked)
        {}

        bool supports(std::string_view table, std::string_view) const override
        {
            return table == "daily";
        }

        std::vector<wh::DailyBar>
        daily(const std::string& exchange, const std::string& day) override
        {
            asked.insert(exchange + " " + day);
            return {
                {.exchange = exchange,
                    .product = "x",
                    .contract = exchange + "/x/2027-01",
                    .day = day}
            };
        }

        std::set<std::string>& asked;
    };

    wh::Store research(wh::source_directory(root, "research"), "research");
    {
        auto writer = research.writer();
        for (const std::string exchange : {"SHFE", "DCE"}) {
            std::vector<wh::CalendarDay> calendar;
            for (const auto* day :
                {"2026-10-26", "2026-10-27", "2026-10-28", "2026-10-29", "2026-10-30"})
                calendar.push_back({exchange, day, true, {}});
            writer.put("calendar/" + exchange + "/2026", wh::rows(calendar));
        }
        const auto held = [&](const std::string& exchange, const std::string& day) {
            writer.put(
                "daily/" + exchange + "/" + day,
                wh::rows(std::vector<wh::DailyBar>{{exchange, "x", exchange + "/x/2027-01", day}}));
        };
        held("SHFE", "2026-10-26");
        held("SHFE", "2026-10-30");
        held("DCE", "2026-10-28");
        held("DCE", "2026-10-30");
        writer.commit();
    }
    const auto update = market_requests(root, "2026-10-30", "own");
    ASSERT_FALSE(update.empty());
    ASSERT_EQ(update[0].table(), ac::wire::TABLE_DAILY);
    EXPECT_EQ(update[0].first_day(), "2026-10-27");

    std::set<std::string> asked;
    ac::Manager manager(root, {{"shfe", [&](auto) {
                                    return std::make_unique<Daily>(asked);
                                }}});
    manager.submit(update[0]);
    ASSERT_EQ(finished(manager, "own-daily").state(), ac::wire::TASK_STATE_SUCCEEDED);
    EXPECT_TRUE(asked.contains("SHFE 2026-10-27"));
    EXPECT_TRUE(asked.contains("DCE 2026-10-29"));
    EXPECT_FALSE(asked.contains("DCE 2026-10-27"));
    EXPECT_FALSE(asked.contains("DCE 2026-10-28"));
}

TEST_F(Acquisition, AnUpdateBackfillsInteriorGapsAndFollowsRolledDominantMinutes)
{
    wh::Store research(wh::source_directory(root, "research"), "research");
    const auto make_contract = [](const std::string& exchange,
                                   const std::string& product,
                                   const std::string& month,
                                   const std::string& listed,
                                   const std::string& delisted) {
        wh::Contract c{
            .exchange = exchange,
            .contract = exchange + "/" + product + "/" + month,
            .product = product,
            .delivery_month = month
        };
        c.list_date = listed;
        c.delist_date = delisted;
        return c;
    };
    const auto make_daily = [](const std::string& exchange,
                                const std::string& product,
                                const std::string& month,
                                const std::string& day,
                                const std::string& settle,
                                const std::string& oi) {
        return wh::DailyBar{
            .exchange = exchange,
            .product = product,
            .contract = exchange + "/" + product + "/" + month,
            .day = day,
            .settlement = settle,
            .open_interest = oi
        };
    };
    {
        auto writer = research.writer();
        std::vector<wh::CalendarDay> shfe_cal, dce_cal;
        for (const auto* day : {"2026-10-28", "2026-10-29", "2026-10-30"}) {
            shfe_cal.push_back({"SHFE", day, true, {}});
            dce_cal.push_back({"DCE", day, true, {}});
        }
        writer.put("calendar/SHFE/2026", wh::rows(shfe_cal));
        writer.put("calendar/DCE/2026", wh::rows(dce_cal));
        writer.put(
            "contracts/SHFE",
            wh::rows(
                std::vector{
                    make_contract("SHFE", "rb", "2026-10", "2025-10-16", "2026-11-15"),
                    make_contract("SHFE", "rb", "2027-01", "2026-01-16", "2027-01-15"),
                    make_contract("SHFE", "rb", "2027-05", "2026-05-16", "2027-05-15"),
                }));
        writer.put(
            "contracts/DCE",
            wh::rows(
                std::vector{
                    make_contract("DCE", "m", "2026-10", "2025-10-16", "2026-11-15"),
                    make_contract("DCE", "m", "2027-01", "2026-01-16", "2027-01-15"),
                }));
        // SHFE daily has an interior gap on 2026-10-29, and DCE daily rolls without any stored minutes.
        writer.put(
            "daily/SHFE/2026-10-28",
            wh::rows(
                std::vector{
                    make_daily("SHFE", "rb", "2026-10", "2026-10-28", "3100", "2000"),
                    make_daily("SHFE", "rb", "2027-01", "2026-10-28", "3120", "1500"),
                }));
        writer.put(
            "daily/SHFE/2026-10-30",
            wh::rows(
                std::vector{
                    make_daily("SHFE", "rb", "2026-10", "2026-10-30", "3105", "1200"),
                    make_daily("SHFE", "rb", "2027-01", "2026-10-30", "3130", "2500"),
                }));
        for (const auto* day : {"2026-10-28", "2026-10-29", "2026-10-30"}) {
            writer.put(
                std::string("daily/DCE/") + day,
                wh::rows(
                    std::vector{
                        make_daily("DCE", "m", "2026-10", day, "3000", "1000"),
                        make_daily("DCE", "m", "2027-01", day, "3020", "3000"),
                    }));
            writer.put(
                std::string("settlement/SHFE/") + day,
                wh::rows(std::vector<wh::Settlement>{{"SHFE", "rb", "SHFE/rb/2026-10", day}}));
            writer.put(
                std::string("settlement/DCE/") + day,
                wh::rows(std::vector<wh::Settlement>{{"DCE", "m", "DCE/m/2026-10", day}}));
        }
        // SHFE/rb/2026-10 minutes have an interior gap on 2026-10-29.
        writer.put(
            "minutes/SHFE/2026-10-28/rb/2026-10",
            wh::rows(std::vector<wh::MinuteBar>{{"SHFE", "rb", "SHFE/rb/2026-10", "2026-10-28"}}));
        writer.put(
            "minutes/SHFE/2026-10-30/rb/2026-10",
            wh::rows(std::vector<wh::MinuteBar>{{"SHFE", "rb", "SHFE/rb/2026-10", "2026-10-30"}}));
        writer.commit();
    }

    // 1) Interior gap in daily and minutes triggers backfill even though last == yesterday;
    //    newly dominant SHFE/rb/2027-01 (overtook on 10-30) is added automatically while DCE/m is not.
    auto requests = market_requests(root, "2026-10-30", "gap-roll");
    ASSERT_EQ(requests.size(), 2);
    EXPECT_EQ(requests[0].table(), ac::wire::TABLE_DAILY);
    EXPECT_EQ(requests[0].first_day(), "2026-10-29");
    EXPECT_EQ(requests[0].last_day(), "2026-10-30");
    EXPECT_EQ(
        std::vector<std::string>(requests[0].exchanges().begin(), requests[0].exchanges().end()),
        std::vector<std::string>{"SHFE"});
    EXPECT_EQ(requests[1].table(), ac::wire::TABLE_MINUTES);
    EXPECT_EQ(requests[1].first_day(), "2026-10-29");
    EXPECT_EQ(
        std::vector<std::string>(
            requests[1].instruments().begin(),
            requests[1].instruments().end()),
        (std::vector<std::string>{"SHFE/rb/2026-10", "SHFE/rb/2027-01"}));

    // 2) Fill the 10-29 daily & minute gaps with an OI overtake on 10-29:
    //    SHFE/rb/2026-10 is now complete, and SHFE/rb/2027-01 is requested from 2026-10-29 (pre-roll).
    {
        auto writer = research.writer();
        writer.put(
            "daily/SHFE/2026-10-29",
            wh::rows(
                std::vector{
                    make_daily("SHFE", "rb", "2026-10", "2026-10-29", "3102", "1600"),
                    make_daily("SHFE", "rb", "2027-01", "2026-10-29", "3125", "2200"),
                }));
        writer.put(
            "minutes/SHFE/2026-10-29/rb/2026-10",
            wh::rows(std::vector<wh::MinuteBar>{{"SHFE", "rb", "SHFE/rb/2026-10", "2026-10-29"}}));
        writer.commit();
    }
    requests = market_requests(root, "2026-10-30", "roll-only");
    ASSERT_EQ(requests.size(), 1);
    EXPECT_EQ(requests[0].table(), ac::wire::TABLE_MINUTES);
    EXPECT_EQ(requests[0].first_day(), "2026-10-29");
    EXPECT_EQ(
        std::vector<std::string>(
            requests[0].instruments().begin(),
            requests[0].instruments().end()),
        std::vector<std::string>{"SHFE/rb/2027-01"});

    // 3) Once 2027-01 minutes exist and 2027-01 expires on 10-30 while 2027-05 is alive,
    //    expiry rolls to 2027-05 starting from 2026-10-29 even if 2027-01 had larger OI.
    {
        auto writer = research.writer();
        writer.put(
            "contracts/SHFE",
            wh::rows(
                std::vector{
                    make_contract("SHFE", "rb", "2026-10", "2025-10-16", "2026-11-15"),
                    make_contract("SHFE", "rb", "2027-01", "2026-01-16", "2026-10-30"),
                    make_contract("SHFE", "rb", "2027-05", "2026-05-16", "2027-05-15"),
                }));
        writer.put(
            "daily/SHFE/2026-10-29",
            wh::rows(
                std::vector{
                    make_daily("SHFE", "rb", "2027-01", "2026-10-29", "3125", "2200"),
                    make_daily("SHFE", "rb", "2027-05", "2026-10-29", "3140", "900"),
                }));
        writer.put(
            "daily/SHFE/2026-10-30",
            wh::rows(
                std::vector{
                    make_daily("SHFE", "rb", "2027-01", "2026-10-30", "3130", "2000"),
                    make_daily("SHFE", "rb", "2027-05", "2026-10-30", "3145", "1100"),
                }));
        writer.put(
            "minutes/SHFE/2026-10-29/rb/2027-01",
            wh::rows(std::vector<wh::MinuteBar>{{"SHFE", "rb", "SHFE/rb/2027-01", "2026-10-29"}}));
        writer.put(
            "minutes/SHFE/2026-10-30/rb/2027-01",
            wh::rows(std::vector<wh::MinuteBar>{{"SHFE", "rb", "SHFE/rb/2027-01", "2026-10-30"}}));
        writer.commit();
    }
    requests = market_requests(root, "2026-10-30", "expiry-roll");
    ASSERT_EQ(requests.size(), 1);
    EXPECT_EQ(requests[0].table(), ac::wire::TABLE_MINUTES);
    EXPECT_EQ(requests[0].first_day(), "2026-10-29");
    EXPECT_EQ(
        std::vector<std::string>(
            requests[0].instruments().begin(),
            requests[0].instruments().end()),
        std::vector<std::string>{"SHFE/rb/2027-05"});
}

TEST_F(Acquisition, AnUpdateFollowsDominantIndependentlyOfCollectedMonths)
{
    wh::Store research(wh::source_directory(root, "research"), "research");
    const std::vector<std::string>
        days{"2026-10-26", "2026-10-27", "2026-10-28", "2026-10-29", "2026-10-30"};
    const std::map<std::string, std::vector<std::string>> interests{
        {"2027-01", {"2000", "2000", "2000", "1200", "1200"}},
        {"2027-03", {"9000", "100", "100", "100", "9000"}},
        {"2027-05", {"1500", "1500", "1500", "2500", "2500"}},
        {"2027-10", {"10", "10", "10", "10", "10"}},
    };
    {
        auto writer = research.writer();
        std::vector<wh::CalendarDay> calendar;
        std::vector<wh::Contract> contracts;
        for (const auto& [month, _] : interests)
            contracts.push_back(
                {.exchange = "SHFE",
                    .contract = "SHFE/rb/" + month,
                    .product = "rb",
                    .delivery_month = month,
                    .list_date = "2026-01-01",
                    .delist_date = month + "-15"});
        writer.put("contracts/SHFE", wh::rows(contracts));
        for (std::size_t i = 0; i < days.size(); ++i) {
            const auto& day = days[i];
            calendar.push_back({"SHFE", day, true, {}});
            std::vector<wh::DailyBar> daily;
            for (const auto& [month, values] : interests)
                daily.push_back(
                    {.exchange = "SHFE",
                        .product = "rb",
                        .contract = "SHFE/rb/" + month,
                        .day = day,
                        .settlement = std::string("3000"),
                        .open_interest = values[i]});
            writer.put("daily/SHFE/" + day, wh::rows(daily), {day});
            writer.put(
                "settlement/SHFE/" + day,
                wh::rows(std::vector<wh::Settlement>{{"SHFE", "rb", "SHFE/rb/2027-01", day}}));
            if (day >= "2026-10-28")
                writer.put(
                    "minutes/SHFE/" + day + "/rb/2027-10",
                    wh::rows(std::vector<wh::MinuteBar>{{"SHFE", "rb", "SHFE/rb/2027-10", day}}));
        }
        writer.put("calendar/SHFE/2026", wh::rows(calendar));
        writer.commit();
    }
    auto requests = market_requests(root, days.back(), "far-collected");
    ASSERT_EQ(requests.size(), 1);
    EXPECT_EQ(requests[0].table(), ac::wire::TABLE_MINUTES);
    ASSERT_EQ(requests[0].first_days_size(), 2);
    EXPECT_EQ(requests[0].first_days().at("SHFE/rb/2027-01"), "2026-10-28");
    EXPECT_EQ(requests[0].first_days().at("SHFE/rb/2027-05"), "2026-10-29");
    {
        auto writer = research.writer();
        for (const auto& day : days)
            if (day >= "2026-10-28")
                writer.put(
                    "minutes/SHFE/" + day + "/rb/2027-01",
                    wh::rows(std::vector<wh::MinuteBar>{{"SHFE", "rb", "SHFE/rb/2027-01", day}}));
        writer.commit();
    }
    requests = market_requests(root, days.back(), "near-and-far-collected");
    ASSERT_EQ(requests.size(), 1);
    EXPECT_EQ(requests[0].instruments_size(), 1);
    EXPECT_EQ(requests[0].instruments(0), "SHFE/rb/2027-05");
    EXPECT_EQ(requests[0].first_day(), "2026-10-29");
}

TEST_F(Acquisition, RemoteTasksAreSharedByRegisteredClientsAndSurviveDisconnect)
{
    testing_support::WarehouseHost host(root);
    std::ifstream input(root / "config/warehouse.json");
    auto config = Json::parse(input);
    config["acquisition"]["tushare"] = {{"requests_per_minute", 1U}};
    replace_file_durably(root / "config/warehouse.json", config.dump());
    replace_file_durably(
        root / "credentials/asterion.warehouse.tushare.token",
        "private-provider-token");
    host.start();
    const auto call = [&](const std::string& name, ::warehouse::Request query) {
        query.set_id(1);
        auto channel = host.open(name);
        channel.send(query.SerializeAsString(), 5s);
        ::warehouse::Response response;
        EXPECT_TRUE(response.ParseFromString(channel.receive(5s)));
        EXPECT_EQ(response.SerializeAsString().find("private-provider-token"), std::string::npos);
        return response;
    };
    ::warehouse::Request query;
    query.mutable_get_acquisition_options();
    const auto catalog = call("reader", query);
    ASSERT_TRUE(catalog.has_get_acquisition_options()) << catalog.DebugString();
    EXPECT_EQ(catalog.get_acquisition_options().tables_size(), 8);
    EXPECT_EQ(catalog.get_acquisition_options().tables(0).exchanges(0), "SHFE");
    auto* start = query.mutable_start_acquisition();
    *start = request("remote");
    // Future dates exercise real admission and persistence without provider traffic.
    start->set_first_day("9999-01-01");
    start->set_last_day("9999-01-01");
    const auto admitted = call("manager", query);
    ASSERT_TRUE(admitted.has_start_acquisition()) << admitted.DebugString();
    EXPECT_EQ(call("manager", query).error().code(), ::common::ERROR_CODE_CONFLICT);
    query.mutable_get_acquisition_task()->set_id("remote");
    ::warehouse::Response observed;
    for (int i = 0; i < 100; ++i) {
        observed = call("reader", query);
        if (observed.get_acquisition_task().state() == ac::wire::TASK_STATE_SUCCEEDED)
            break;
        std::this_thread::sleep_for(10ms);
    }
    EXPECT_EQ(observed.get_acquisition_task().state(), ac::wire::TASK_STATE_SUCCEEDED);
    EXPECT_EQ(observed.get_acquisition_task().requests_sent(), 0U);
    query.mutable_cancel_acquisition()->set_id("remote");
    EXPECT_TRUE(call("reader", query).has_cancel_acquisition());
    // An unregistered identity and a wrong server pin fail before business admission.
    ipc::create_identity(root / "stranger.crt", root / "stranger.key", "unregistered test");
    query.mutable_get_status();
    EXPECT_THROW(call("stranger", query), std::exception);
    auto tls = host.tls();
    tls.peers = {std::string(64, 'a')};
    testing_support::WarehouseChannel wrong_pin(host.port, tls);
    query.set_id(1);
    wrong_pin.send(query.SerializeAsString(), 2s);
    EXPECT_THROW(wrong_pin.receive(2s), std::exception);
    EXPECT_TRUE(call("reader", query).has_get_status());
}

TEST_F(Acquisition, RemotePublicTaskPublishesAfterItsAdministratorDisconnects)
{
    const auto* venue = std::getenv("ASTERION_EXCHANGE_ACCEPTANCE_SOURCE");
    const auto* day = std::getenv("ASTERION_EXCHANGE_ACCEPTANCE_DAY");
    if (!venue || !day)
        GTEST_SKIP() << "Opt-in public exchange acceptance requires a source and day";
    testing_support::WarehouseHost host(root);
    std::ifstream input(root / "config/warehouse.json");
    auto config = Json::parse(input);
    config["acquisition"]["exchanges"] = {venue};
    replace_file_durably(root / "config/warehouse.json", config.dump());
    host.start();
    const auto call = [&](const std::string& client, ::warehouse::Request request) {
        request.set_id(1);
        auto connection = host.open(client);
        connection.send(request.SerializeAsString(), 5s);
        ::warehouse::Response response;
        if (!response.ParseFromString(connection.receive(5s)))
            throw std::runtime_error("invalid Warehouse reply");
        return response;
    };
    ::warehouse::Request query;
    auto* start = query.mutable_start_acquisition();
    start->set_id("public");
    start->set_table(::warehouse::TABLE_DAILY);
    start->set_first_day(day);
    start->set_last_day(day);
    start->add_exchanges(venue);
    const auto accepted = call("manager", query); // This connection now closes.
    ASSERT_TRUE(accepted.has_start_acquisition()) << accepted.DebugString();
    query.mutable_get_acquisition_task()->set_id("public");
    ac::wire::AcquisitionTask task;
    const auto deadline = std::chrono::steady_clock::now() + 75s;
    do {
        const auto reply = call("reader", query);
        ASSERT_TRUE(reply.has_get_acquisition_task()) << reply.DebugString();
        task = reply.get_acquisition_task();
        if (task.state() != ac::wire::TASK_STATE_QUEUED
            && task.state() != ac::wire::TASK_STATE_RUNNING)
            break;
        std::this_thread::sleep_for(50ms);
    } while (std::chrono::steady_clock::now() < deadline);
    ASSERT_EQ(task.state(), ac::wire::TASK_STATE_SUCCEEDED) << task.error().message();
    auto* list = query.mutable_get_dataset_version();
    list->set_table(::warehouse::TABLE_DAILY);
    list->set_exchange(venue);
    ::warehouse::DatasetVersion version;
    do {
        const auto reply = call("reader", query);
        ASSERT_TRUE(reply.has_get_dataset_version()) << reply.DebugString();
        version = reply.get_dataset_version();
        if (!version.partitions().empty())
            break;
        std::this_thread::sleep_for(50ms);
    } while (std::chrono::steady_clock::now() < deadline);
    ASSERT_EQ(version.partitions_size(), 1);
    const auto& part = version.partitions(0);
    ASSERT_EQ(part.key(), std::string("daily/") + venue + "/" + day);
    ASSERT_EQ(part.days_size(), 1);
    EXPECT_EQ(part.days(0), day);
    ASSERT_GT(part.rows(), 0U);
    auto* file = query.mutable_read_dataset_file();
    file->mutable_dataset()->set_version(version.dataset().version());
    file->set_key(part.key());
    std::string bytes;
    for (;;) {
        file->set_offset(bytes.size());
        const auto reply = call("reader", query);
        ASSERT_TRUE(reply.has_read_dataset_file()) << reply.DebugString();
        const auto& chunk = reply.read_dataset_file();
        ASSERT_FALSE(chunk.data().empty());
        bytes += chunk.data();
        if (bytes.size() >= chunk.size()) {
            EXPECT_EQ(bytes.size(), chunk.size());
            break;
        }
    }
    EXPECT_EQ(sha256_bytes(bytes), part.sha256());
    std::cout << part.key() << ": " << part.rows() << " rows, version "
              << version.dataset().version() << ", sha256 " << part.sha256() << '\n';
}

TEST_F(Acquisition, UnattendedFailedTasksDeliverDeduplicatedWebhookAlertsAndClearOnSuccess)
{
    std::mutex mutex;
    std::vector<Json> received;
    httplib::Server server;
    server.Post("/warehouse-hook", [&](const httplib::Request& req, httplib::Response& res) {
        std::lock_guard lock(mutex);
        received.push_back(Json::parse(req.body));
        res.status = 200;
    });
    const int hook_port = server.bind_to_any_port("127.0.0.1");
    ASSERT_GT(hook_port, 0);
    std::jthread listener([&] {
        server.listen_after_bind();
    });

    struct StopServer
    {
        httplib::Server& s;

        ~StopServer()
        {
            s.stop();
        }
    } stop_server{server};

    testing_support::WarehouseHost host(root);
    std::ifstream input(root / "config/warehouse.json");
    auto config = Json::parse(input);
    config["acquisition"]["exchanges"] = {"SHFE"};
    replace_file_durably(root / "config/warehouse.json", config.dump());
    replace_file_durably(
        root / "credentials/asterion.warehouse.webhook",
        "http://127.0.0.1:" + std::to_string(hook_port) + "/warehouse-hook\n");
    host.start();

    const auto call = [&](const std::string& client, ::warehouse::Request request) {
        request.set_id(1);
        auto connection = host.open(client);
        connection.send(request.SerializeAsString(), 5s);
        ::warehouse::Response response;
        if (!response.ParseFromString(connection.receive(5s)))
            throw std::runtime_error("invalid Warehouse reply");
        return response;
    };
    const auto submit_and_wait =
        [&](const std::string& id, const std::string& exchange, const std::string& day) {
            ::warehouse::Request query;
            auto* start = query.mutable_start_acquisition();
            start->set_id(id);
            start->set_table(::warehouse::TABLE_DAILY);
            start->set_first_day(day);
            start->set_last_day(day);
            start->add_exchanges(exchange);
            const auto accepted = call("manager", query);
            EXPECT_TRUE(accepted.has_start_acquisition()) << accepted.DebugString();
            query.mutable_get_acquisition_task()->set_id(id);
            for (int i = 0; i < 200; ++i) {
                const auto reply = call("reader", query);
                const auto state = reply.get_acquisition_task().state();
                if (state != ac::wire::TASK_STATE_QUEUED && state != ac::wire::TASK_STATE_RUNNING)
                    return reply.get_acquisition_task();
                std::this_thread::sleep_for(10ms);
            }
            return ac::wire::AcquisitionTask{};
        };
    const auto wait_alerts = [&](std::size_t count) {
        for (int i = 0; i < 200; ++i) {
            {
                std::lock_guard lock(mutex);
                if (received.size() >= count)
                    return true;
            }
            std::this_thread::sleep_for(10ms);
        }
        return false;
    };

    // 1. Unsupported exchange fails task -> sends acquisition_failed once; second failure deduplicates.
    EXPECT_EQ(
        submit_and_wait("fail-1", "CFFEX", "9999-01-01").state(),
        ac::wire::TASK_STATE_FAILED);
    ASSERT_TRUE(wait_alerts(1));
    EXPECT_EQ(
        submit_and_wait("fail-2", "CFFEX", "9999-01-01").state(),
        ac::wire::TASK_STATE_FAILED);
    std::this_thread::sleep_for(60ms);
    {
        std::lock_guard lock(mutex);
        ASSERT_EQ(received.size(), 1U);
        EXPECT_EQ(received[0].at("service"), "asterion-warehouse");
        EXPECT_EQ(received[0].at("account"), "warehouse");
        EXPECT_EQ(received[0].at("kind"), "acquisition_failed");
        EXPECT_EQ(received[0].at("details").at("table"), "daily");
    }

    // 2. Succeeding daily task clears deduplication key, so a later failure alerts again.
    EXPECT_EQ(
        submit_and_wait("ok-1", "SHFE", "9999-01-01").state(),
        ac::wire::TASK_STATE_SUCCEEDED);
    EXPECT_EQ(
        submit_and_wait("fail-3", "CFFEX", "9999-01-01").state(),
        ac::wire::TASK_STATE_FAILED);
    ASSERT_TRUE(wait_alerts(2));
    {
        std::lock_guard lock(mutex);
        ASSERT_EQ(received.size(), 2U);
        EXPECT_EQ(received[1].at("details").at("task_id"), "fail-3");
    }
}
