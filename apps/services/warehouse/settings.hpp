#pragma once
#include "exchange_rules.hpp"
#include <chrono>
#include <cstdint>
#include <filesystem>
#include <optional>
#include <string>
#include <vector>
#include <set>
#include <asterion/system/ipc/tcp_channel.hpp>

namespace asterion::warehouse {

// Read-only installation settings. Provider secrets come only from systemd's
// credential directory. TLS identities and registered clients belong to this host.
struct Settings
{
    std::filesystem::path directory;
    std::string bind;
    std::uint16_t port = 0;
    ipc::TlsIdentity tls;
    std::set<std::string> clients; // Verified fingerprints
    std::vector<std::string> exchanges;
    std::string tushare_token;
    unsigned tushare_requests_per_minute = 0;
    // Beijing time of day for the daily update; none when it is off.
    std::optional<std::chrono::minutes> update_at;
    std::optional<std::string> alert_webhook;
    std::uintmax_t low_disk_bytes = 5ULL * 1024 * 1024 * 1024;
    ExchangeRules rules;
};

std::filesystem::path load_data_directory(const std::filesystem::path& root);

Settings load_settings(
    const std::filesystem::path& root,
    const std::optional<std::filesystem::path>& credentials);

} // namespace asterion::warehouse
