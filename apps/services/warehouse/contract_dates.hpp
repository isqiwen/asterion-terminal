#pragma once
#include "store.hpp"

namespace asterion::warehouse {

using ContractDateMap = std::map<std::string, ContractDates>;
inline constexpr char czce_dates_key[] = "contract_dates/CZCE";

ContractDateMap read_contract_dates(const Store&, const Version&);
ContractDateMap current_czce_dates(const std::filesystem::path& directory);
void apply_contract_dates(std::vector<Contract>&, const ContractDateMap&);

} // namespace asterion::warehouse
