#include "contract_dates.hpp"

namespace asterion::warehouse {

ContractDateMap read_contract_dates(const Store& store, const Version& version)
{
    ContractDateMap dates;
    if (version.partitions.contains(czce_dates_key))
        for (const auto& r : store.read(version, czce_dates_key)) {
            const auto& id = std::get<std::string>(r[0]);
            dates.emplace(
                id,
                ContractDates{
                    id,
                    std::get<std::string>(r[1]),
                    std::get<std::string>(r[2]),
                    std::get<std::string>(r[3]),
                    r[4]
                });
        }
    return dates;
}

ContractDateMap current_czce_dates(const std::filesystem::path& directory)
{
    const Store store(source_directory(directory, "czce"), "czce");
    const auto id = store.current_identity();
    if (id.empty())
        return {};
    const auto head = store.head(id);
    const auto shard = head.shards.find(czce_dates_key);
    if (shard == head.shards.end())
        return {};
    return read_contract_dates(store, {.partitions = store.shard(shard->first, shard->second)});
}

void apply_contract_dates(std::vector<Contract>& contracts, const ContractDateMap& dates)
{
    for (auto& contract : contracts)
        if (const auto at = dates.find(contract.contract); at != dates.end()) {
            contract.list_date = at->second.list_date;
            contract.delist_date = at->second.delist_date;
            if (at->second.last_delivery_date != Cell{})
                contract.last_delivery_date = at->second.last_delivery_date;
        }
}

} // namespace asterion::warehouse
