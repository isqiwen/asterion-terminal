#include "strategy_local_bars.hpp"
#include "dominant_series.hpp"
#include <asterion/protocol/common.hpp>
#include <google/protobuf/util/message_differencer.h>
#include <fstream>
#include <optional>
#include <set>

namespace asterion::trading {
namespace fs = std::filesystem;
namespace wire = ::strategy;
namespace pb = ::trading;

std::vector<wire::Bars> resume_recorded_inputs(const fs::path& run, wire::Instance& configuration)
{
    if (!fs::is_regular_file(run))
        throw std::invalid_argument("no recorded strategy instance: " + run.stem().string());
    sqlite::Database previous(run, sqlite::Database::Access::read_only);
    sqlite::Database::Statement stored(previous, "SELECT value FROM configuration");
    wire::Instance recorded;
    if (!stored.step() || !recorded.ParseFromString(stored.blob(0)))
        throw std::invalid_argument("invalid strategy record: " + run.string());
    auto wanted = configuration;
    if (!configuration.has_warmup() && recorded.has_warmup())
        configuration.mutable_warmup()->Swap(recorded.mutable_warmup());
    for (auto* item : {&recorded, &wanted}) {
        item->clear_id();
        item->clear_resume_from();
        item->clear_local_bars();
        item->clear_package_version();
        item->mutable_params()->clear();
        item->clear_weight_limits();
        item->clear_warmup();
        item->clear_warmup_steps();
        item->clear_execution();
    }
    if (!google::protobuf::util::MessageDifferencer::Equals(recorded, wanted))
        throw std::invalid_argument(
            "a resumed instance needs the same package, contracts and period");
    std::vector<wire::Bars> inputs;
    sqlite::Database::Statement steps(previous, "SELECT input FROM steps ORDER BY sequence");
    while (steps.step()) {
        auto& input = inputs.emplace_back();
        if (!input.ParseFromString(steps.blob(0)))
            throw std::invalid_argument("invalid strategy record: " + run.string());
    }
    return inputs;
}

std::int64_t local_bar_retention(::common::Period period)
{
    switch (period) {
        case ::common::PERIOD_MINUTES_1:
            return 20000;
        case ::common::PERIOD_MINUTES_5:
            return 5000;
        case ::common::PERIOD_MINUTES_10:
        case ::common::PERIOD_MINUTES_15:
            return 3000;
        case ::common::PERIOD_MINUTES_30:
        case ::common::PERIOD_MINUTES_60:
            return 1500;
        default:
            return 1000;
    }
}

std::map<InstrumentId, std::string> cached_expiries(const fs::path& root)
{
    std::map<InstrumentId, std::string> out;
    const auto cache = root / "catalog.pb";
    if (!fs::is_regular_file(cache) || fs::is_symlink(cache)
        || fs::file_size(cache) > 64 * 1024 * 1024)
        return out;
    std::ifstream input(cache, std::ios::binary);
    pb::ContractCatalog catalog;
    if (!catalog.ParseFromIstream(&input) || catalog.contracts_size() > 20000)
        return out;
    for (const auto& entry : catalog.contracts())
        if (!entry.expiry_day().empty())
            out.emplace(
                InstrumentId{entry.instrument().exchange(), entry.instrument().symbol()},
                entry.expiry_day());
    return out;
}

std::vector<wire::Bars> load_local_bars(
    sqlite::Database& db,
    const wire::Instance& configuration,
    bool allow_empty,
    const std::map<InstrumentId, std::string>& expiries)
{
    std::set<InstrumentId> selected;
    for (const auto& id : configuration.instruments())
        selected.insert({id.exchange(), id.symbol()});
    std::vector<LiveSeries> series;
    for (const auto& spec : configuration.series()) {
        const auto& item = series.emplace_back(make_live_series(spec, expiries));
        selected.insert(item.candidates.begin(), item.candidates.end());
    }
    const auto& history = configuration.warmup().bars();
    auto warmup = history.begin();
    std::vector<wire::Bars> inputs;
    wire::Bars raw;
    const auto complete = [&] {
        if (raw.bars().empty())
            return;
        const auto end = raw.bars(0).end_ms();
        bool covered = false;
        while (warmup != history.end() && warmup->bars(0).end_ms() <= end) {
            covered = warmup->bars(0).end_ms() == end;
            record_series_step_bars(series, *warmup++);
        }
        if (!covered) {
            auto filtered = filter_and_roll_bars(configuration, series, raw);
            if (!filtered.bars().empty())
                inputs.push_back(std::move(filtered));
        }
        raw.clear_bars();
    };
    sqlite::Database::Statement query(
        db,
        "SELECT end_ms, exchange, symbol, bar FROM bars WHERE period=? ORDER BY end_ms");
    query.bind(1, static_cast<std::int64_t>(configuration.period()));
    while (query.step()) {
        if (!selected.contains({query.text(1), query.text(2)}))
            continue;
        if (!raw.bars().empty() && query.integer(0) != raw.bars(0).end_ms())
            complete();
        if (!raw.add_bars()->ParseFromString(query.blob(3)))
            throw std::runtime_error("invalid locally persisted strategy bar");
    }
    complete();
    if (inputs.empty() && !allow_empty)
        throw std::invalid_argument(
            series.empty()
                ? "no locally recorded bars for the selected contracts and period"
                : "no local bars with the previous-day open interest needed for the selected series");
    return inputs;
}

void store_local_bars(
    sqlite::Database& db,
    std::map<std::tuple<int, std::string, std::string>, std::uint64_t>& write_counts,
    ::common::Period period,
    const wire::Bars& input)
{
    const auto keep = local_bar_retention(period);
    const auto period_value = static_cast<std::int64_t>(period);
    sqlite::Database::Transaction transaction(db);
    sqlite::Database::Statement insert(
        db,
        "INSERT OR REPLACE INTO bars(period, end_ms, exchange, symbol, bar) VALUES(?,?,?,?,?)");
    std::optional<sqlite::Database::Statement> prune;
    for (const auto& bar : input.bars()) {
        const auto& exchange = bar.instrument().exchange();
        const auto& symbol = bar.instrument().symbol();
        insert.reset();
        insert.bind(1, period_value)
            .bind(2, bar.end_ms())
            .bind(3, exchange)
            .bind(4, symbol)
            .bind_blob(5, bar.SerializeAsString())
            .step();
        if (++write_counts[{static_cast<int>(period), exchange, symbol}] % 64 == 0) {
            if (!prune)
                prune.emplace(
                    db,
                    "DELETE FROM bars WHERE period=? AND exchange=? AND symbol=? AND end_ms < (" "SELECT end_ms FROM bars WHERE period=? AND exchange=? AND symbol=? " "ORDER BY end_ms DESC LIMIT 1 OFFSET ?)");
            else
                prune->reset();
            prune->bind(1, period_value)
                .bind(2, exchange)
                .bind(3, symbol)
                .bind(4, period_value)
                .bind(5, exchange)
                .bind(6, symbol)
                .bind(7, keep - 1)
                .step();
        }
    }
    transaction.commit();
}

pb::RecordedBars query_recorded_bars(sqlite::Database& db, const pb::GetRecordedBars& query)
{
    if (query.period() == ::common::PERIOD_UNSPECIFIED || query.period() > ::common::PERIOD_DAY)
        throw std::invalid_argument("recorded bars require a valid period");
    const auto limit = query.limit() ? query.limit() : 500U;
    if (limit > 500U)
        throw std::invalid_argument("recorded bar pages contain 1 to 500 bars");
    const auto& exchange = query.instrument().exchange();
    const auto& symbol = query.instrument().symbol();
    sqlite::Database::Statement statement(
        db,
        "SELECT bar FROM bars WHERE period=? AND (? = '' OR exchange=?) " "AND (? = '' OR symbol=?) AND end_ms > ? " "ORDER BY end_ms ASC, exchange ASC, symbol ASC LIMIT ?");
    statement.bind(1, static_cast<std::int64_t>(query.period()))
        .bind(2, exchange)
        .bind(3, exchange)
        .bind(4, symbol)
        .bind(5, symbol)
        .bind(6, query.after_end_ms())
        .bind(7, static_cast<std::int64_t>(limit));
    pb::RecordedBars out;
    while (statement.step()) {
        auto* bar = out.add_bars();
        if (!bar->ParseFromString(statement.blob(0)))
            throw std::runtime_error("invalid locally persisted strategy bar");
    }
    return out;
}

} // namespace asterion::trading
