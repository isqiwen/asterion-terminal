#include "composition.hpp"
#include "contract_dates.hpp"
#include <algorithm>
#include <fstream>
#include <map>
#include <memory>
#include <set>
#include <sstream>
#include <stdexcept>

namespace asterion::warehouse {
namespace {

bool same_price_ticks(const std::vector<Row>& stored, const std::vector<PriceTick>& expected)
{
    if (stored.size() != expected.size())
        return false;
    for (std::size_t i = 0; i < expected.size(); ++i) {
        const auto& row = stored[i];
        const auto& item = expected[i];
        if (row[0] != Cell{item.exchange} || row[1] != Cell{item.product} || row[2] != item.contract
            || row[3] != Cell{item.effective_from} || row[4] != Cell{item.effective_until}
            || !std::holds_alternative<std::string>(row[5])
            || Decimal::parse(std::get<std::string>(row[5])) != item.price_tick
            || row[6] != Cell{item.source_url})
            return false;
    }
    return true;
}

bool cell_missing(const Cell& cell)
{
    return std::holds_alternative<std::monostate>(cell);
}

bool positive_number(const Cell& cell)
{
    if (const auto* d = std::get_if<Decimal>(&cell))
        return *d > Decimal{};
    if (const auto* s = std::get_if<std::string>(&cell))
        return !s->empty() && (*s)[0] != '-' && s->find_first_of("123456789") != std::string::npos;
    return false;
}

bool nonneg_decimal_le(std::string_view a, std::string_view b)
{
    if (a.empty() || b.empty() || a.starts_with('-') || b.starts_with('-'))
        return false;
    const auto da = a.find('.'), db = b.find('.');
    const auto ia = a.substr(0, da), ib = b.substr(0, db);
    if (ia.size() != ib.size())
        return ia.size() < ib.size();
    if (ia != ib)
        return ia < ib;
    const auto fa = da == std::string_view::npos ? std::string_view{} : a.substr(da + 1);
    const auto fb = db == std::string_view::npos ? std::string_view{} : b.substr(db + 1);
    const auto n = std::max(fa.size(), fb.size());
    for (std::size_t i = 0; i < n; ++i) {
        const char ca = i < fa.size() ? fa[i] : '0';
        const char cb = i < fb.size() ? fb[i] : '0';
        if (ca != cb)
            return ca < cb;
    }
    return true;
}

bool rows_lack_fallback_columns(std::string_view table, const std::vector<Row>& rows)
{
    if (table == "settlement") {
        return std::ranges::any_of(rows, [](const Row& r) {
            return cell_missing(r[4]) || cell_missing(r[5]) || cell_missing(r[6])
                || cell_missing(r[7]) || cell_missing(r[8]) || cell_missing(r[9]);
        });
    }
    return std::ranges::any_of(rows, [](const Row& r) {
        const bool traded = positive_number(r[11]);
        const bool ohlc_missing = traded
            && (cell_missing(r[4]) || cell_missing(r[5]) || cell_missing(r[6])
                || cell_missing(r[7]));
        return ohlc_missing || cell_missing(r[8]) || cell_missing(r[9]) || cell_missing(r[10])
            || cell_missing(r[12]) || cell_missing(r[13]) || cell_missing(r[14])
            || cell_missing(r[15]) || cell_missing(r[16]) || cell_missing(r[17]);
    });
}

bool fill_missing_columns(std::string_view table, Row& dst, const Row& src)
{
    bool filled = false;
    if (table == "settlement") {
        for (const std::size_t col : {4U, 5U})
            if (cell_missing(dst[col]) && !cell_missing(src[col])) {
                dst[col] = src[col];
                filled = true;
            }
        for (const auto& [rate_col, lot_col] : {std::pair{6U, 7U}, std::pair{8U, 9U}})
            if ((cell_missing(dst[rate_col]) || cell_missing(dst[lot_col]))
                && !cell_missing(src[rate_col]) && !cell_missing(src[lot_col])
                && (cell_missing(dst[rate_col]) || dst[rate_col] == src[rate_col])
                && (cell_missing(dst[lot_col]) || dst[lot_col] == src[lot_col])) {
                dst[rate_col] = src[rate_col];
                dst[lot_col] = src[lot_col];
                filled = true;
            }
        return filled;
    }
    if ((cell_missing(dst[4]) || cell_missing(dst[5]) || cell_missing(dst[6])
            || cell_missing(dst[7]))
        && !cell_missing(src[4]) && !cell_missing(src[5]) && !cell_missing(src[6])
        && !cell_missing(src[7])) {
        const bool within_limits = cell_missing(dst[16]) || cell_missing(dst[17])
            || (nonneg_decimal_le(std::get<std::string>(dst[16]), std::get<std::string>(src[6]))
                && nonneg_decimal_le(
                    std::get<std::string>(src[5]),
                    std::get<std::string>(dst[17])));
        if (within_limits) {
            for (const std::size_t col : {4U, 5U, 6U, 7U})
                dst[col] = src[col];
            filled = true;
        }
    }
    for (const std::size_t col : {8U, 9U, 10U, 12U, 13U, 14U, 15U})
        if (cell_missing(dst[col]) && !cell_missing(src[col])) {
            dst[col] = src[col];
            filled = true;
        }
    if ((cell_missing(dst[16]) || cell_missing(dst[17])) && !cell_missing(src[16])
        && !cell_missing(src[17])) {
        const bool covers_ohlc = cell_missing(dst[5]) || cell_missing(dst[6])
            || (nonneg_decimal_le(std::get<std::string>(src[16]), std::get<std::string>(dst[6]))
                && nonneg_decimal_le(
                    std::get<std::string>(dst[5]),
                    std::get<std::string>(src[17])));
        if (covers_ohlc) {
            dst[16] = src[16];
            dst[17] = src[17];
            filled = true;
        }
    }
    return filled;
}

} // namespace

const std::vector<std::string>& sources_of(std::string_view table)
{
    static const std::map<std::string_view, std::vector<std::string>> order{
        {"contracts", {"tushare"}},
        {"contract_dates", {"czce"}},
        {"calendar", {"tushare"}},
        {"daily", {"tushare", "shfe", "ine", "czce", "dce", "cffex", "gfex", "sina"}},
        {"minutes", {"tushare", "sina"}},
        {"settlement", {"shfe", "ine", "czce", "gfex", "tushare", "cffex"}},
        {"price_ticks", {"verified", "czce", "gtja"}},
        {"warehouse_receipts", {"shfe", "ine", "tushare"}},
        {"member_positions", {"shfe", "ine", "gfex", "czce", "tushare"}},
        {"inventory", {"shfe", "tushare"}},
    };
    return order.at(table);
}

SourceVersions source_versions(const std::filesystem::path& data)
{
    SourceVersions versions;
    for (const auto* table :
        {"contracts",
            "calendar",
            "daily",
            "minutes",
            "settlement",
            "price_ticks",
            "warehouse_receipts",
            "member_positions",
            "inventory"})
        for (const auto& provider : sources_of(table))
            if (!versions.contains(provider))
                versions[provider] =
                    Store(source_directory(data, provider), provider).current_identity();
    return versions;
}

Quarantine load_quarantine(const std::filesystem::path& data)
{
    const auto path = data / "acquisition/quarantine.txt";
    Quarantine result;
    if (!std::filesystem::exists(path))
        return result;
    std::ifstream input(path);
    if (!input)
        throw std::runtime_error("cannot read warehouse quarantine file: " + path.string());
    std::string line;
    std::size_t line_no = 0;
    while (std::getline(input, line)) {
        ++line_no;
        if (const auto hash = line.find('#'); hash != std::string::npos)
            line.erase(hash);
        std::istringstream tokens(line);
        std::string provider, key, extra;
        if (!(tokens >> provider))
            continue;
        if (!(tokens >> key) || (tokens >> extra))
            throw std::invalid_argument(
                "invalid quarantine entry at " + path.string() + ":" + std::to_string(line_no)
                + " (expected: <provider> <partition_key>)");
        require_provider(provider);
        require_key(key);
        result.emplace(std::move(provider), std::move(key));
    }
    return result;
}

Version compose(
    const std::filesystem::path& data,
    Store& unified,
    const SourceVersions& versions,
    SourceCache& sources)
{
    const auto quarantined = load_quarantine(data);
    auto writer = unified.writer();
    writer.clear();
    for (const auto* table :
        {"contracts",
            "calendar",
            "daily",
            "minutes",
            "settlement",
            "price_ticks",
            "warehouse_receipts",
            "member_positions",
            "inventory"}) {
        const bool merge_columns =
            std::string_view(table) == "daily" || std::string_view(table) == "settlement";
        std::set<std::string> taken;
        std::map<std::string, std::vector<std::string>> candidates;
        const auto prefix = std::string(table) + "/";
        for (const auto& provider : sources_of(table)) {
            auto& source = sources[provider];
            if (!source.store)
                source.store = std::make_unique<Store>(source_directory(data, provider), provider);
            const auto& identity = versions.at(provider);
            if (source.version.identity != identity) {
                if (identity.empty()) {
                    source.head = {};
                    source.version = {};
                } else if (source.head.identity.empty()) {
                    auto next_head = source.store->head(identity);
                    Version next_version{
                        next_head.identity,
                        provider,
                        next_head.parent,
                        next_head.created_ns,
                        {}
                    };
                    for (const auto& [name, digest] : next_head.shards)
                        next_version.partitions.merge(source.store->shard(name, digest));
                    source.head = std::move(next_head);
                    source.version = std::move(next_version);
                } else {
                    auto next_head = source.store->head(identity);
                    std::vector<std::map<std::string, Partition>> loaded;
                    for (const auto& [name, digest] : next_head.shards) {
                        const auto found = source.head.shards.find(name);
                        if (found == source.head.shards.end() || found->second != digest)
                            loaded.push_back(source.store->shard(name, digest));
                    }
                    for (const auto& [name, digest] : source.head.shards) {
                        const auto found = next_head.shards.find(name);
                        if (found == next_head.shards.end() || found->second != digest) {
                            for (auto at = source.version.partitions.lower_bound(name);
                                at != source.version.partitions.end()
                                && at->first.starts_with(name);)
                                at = shard_of(at->first) == name
                                    ? source.version.partitions.erase(at)
                                    : std::next(at);
                        }
                    }
                    for (auto& shard_parts : loaded)
                        source.version.partitions.merge(shard_parts);
                    source.head = std::move(next_head);
                    source.version.identity = source.head.identity;
                    source.version.provider = provider;
                    source.version.parent = source.head.parent;
                    source.version.created_ns = source.head.created_ns;
                }
            }
            const auto& version = source.version;
            for (auto at = version.partitions.lower_bound(prefix);
                at != version.partitions.end() && at->first.starts_with(prefix);
                ++at) {
                if (quarantined.contains({provider, at->first}))
                    continue;
                if (merge_columns)
                    candidates[at->first].push_back(provider);
                else if (taken.insert(at->first).second)
                    writer.adopt(at->first, *source.store, version);
            }
        }
        for (const auto& [key, providers] : candidates) {
            const auto& first = sources.at(providers.front());
            if (providers.size() == 1) {
                writer.adopt(key, *first.store, first.version);
                continue;
            }
            auto merged = first.store->read(first.version, key);
            if (!rows_lack_fallback_columns(table, merged)) {
                writer.adopt(key, *first.store, first.version);
                continue;
            }
            std::map<std::string, std::size_t> by_contract;
            for (std::size_t i = 0; i < merged.size(); ++i)
                by_contract.emplace(std::get<std::string>(merged[i][2]), i);
            std::string provenance = providers.front();
            for (std::size_t p = 1;
                p < providers.size() && rows_lack_fallback_columns(table, merged);
                ++p) {
                const auto& secondary = sources.at(providers[p]);
                bool used = false;
                for (const auto& src_row : secondary.store->read(secondary.version, key)) {
                    const auto it = by_contract.find(std::get<std::string>(src_row[2]));
                    if (it != by_contract.end())
                        used = fill_missing_columns(table, merged[it->second], src_row) || used;
                }
                if (used)
                    provenance += "+" + providers[p];
            }
            if (provenance == providers.front())
                writer.adopt(key, *first.store, first.version);
            else
                writer.put(key, merged, first.version.partitions.at(key).days, provenance);
        }
    }
    const auto& catalogue = sources.at("tushare");
    const auto& reference = sources.at("czce");
    const std::string key = "contracts/CZCE";
    if (catalogue.version.partitions.contains(key)
        && reference.version.partitions.contains(czce_dates_key)) {
        std::vector<Contract> contracts;
        for (const auto& r : catalogue.store->read(catalogue.version, key))
            contracts.push_back(read_contract(r));
        apply_contract_dates(contracts, read_contract_dates(*reference.store, reference.version));
        writer.put(key, rows(contracts), {}, "tushare+czce");
    }
    return writer.commit();
}

Version compose(const std::filesystem::path& data, Store& unified, const SourceVersions& versions)
{
    SourceCache sources;
    return compose(data, unified, versions, sources);
}

std::string
publish_verified_price_ticks(const std::filesystem::path& data, std::span<const PriceTick> ticks)
{
    std::map<std::string, std::vector<PriceTick>> grouped;
    for (const auto& item : ticks)
        grouped[item.exchange].push_back(item);
    Store store(source_directory(data, "verified"), "verified");
    const auto current = store.current();
    bool unchanged = current.partitions.size() == grouped.size();
    for (const auto& [exchange, items] : grouped) {
        const auto key = "price_ticks/" + exchange;
        if (!unchanged || !current.partitions.contains(key)
            || !same_price_ticks(store.read(current, key), items)) {
            unchanged = false;
            break;
        }
    }
    if (unchanged)
        return current.identity;
    auto writer = store.writer();
    writer.clear();
    for (const auto& [exchange, items] : grouped)
        writer.put("price_ticks/" + exchange, rows(items));
    return writer.commit().identity;
}

} // namespace asterion::warehouse
