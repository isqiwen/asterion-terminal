#include "settings.hpp"
#include "alert_webhook.hpp"
#include <asterion/base/error.hpp>
#include <asterion/base/serialization.hpp>
#include <fstream>
#include <regex>
#include <set>
#include <algorithm>

namespace asterion::warehouse {
namespace fs = std::filesystem;

namespace {

std::string secret(const fs::path& directory, const char* name)
{
    const auto file = directory / name;
    std::ifstream input(file, std::ios::binary);
    if (!input)
        throw Error(
            ErrorCode::invalid_request,
            "Warehouse needs the systemd credential " + file.string());
    std::string value{std::istreambuf_iterator<char>(input), {}};
    while (!value.empty() && (value.back() == '\n' || value.back() == '\r'))
        value.pop_back();
    if (value.empty() || value.size() > 256 || value.find('\0') != std::string::npos)
        throw Error(ErrorCode::invalid_request, "invalid systemd credential " + file.string());
    return value;
}

} // namespace

namespace {

std::string text(const nlohmann::json& object, const std::string& key, const std::string& where)
{
    if (!object.contains(key) || !object.at(key).is_string())
        throw Error(
            ErrorCode::invalid_request,
            "warehouse configuration " + where + " needs " + key);
    return object.at(key).get<std::string>();
}

void exact(
    const nlohmann::json& object,
    const std::set<std::string>& keys,
    const std::string& where)
{
    if (!object.is_object())
        throw Error(ErrorCode::invalid_request, "invalid warehouse configuration: " + where);
    for (const auto& [key, _] : object.items())
        if (!keys.contains(key))
            throw Error(
                ErrorCode::invalid_request,
                "warehouse configuration " + where + " has an unknown key " + key);
    for (const auto& key : keys)
        if (!object.contains(key))
            throw Error(
                ErrorCode::invalid_request,
                "warehouse configuration " + where + " needs " + key);
}

} // namespace

fs::path load_data_directory(const fs::path& root)
{
    const auto file = root / "config" / "warehouse.json";
    const auto where = file.string();
    if (!fs::is_regular_file(file) || fs::file_size(file) > 16384)
        throw Error(ErrorCode::invalid_request, "invalid warehouse configuration: " + where);
    std::ifstream input(file, std::ios::binary);
    const std::string raw{std::istreambuf_iterator<char>(input), {}};
    Json document;
    try {
        document = parse_json(raw, 16384);
    } catch (const std::exception&) {
        throw Error(ErrorCode::invalid_request, "invalid warehouse configuration: " + where);
    }
    exact(document, {"bind", "port", "data", "clients", "acquisition"}, where);
    fs::path directory = text(document, "data", where);
    if (!directory.is_absolute())
        throw Error(
            ErrorCode::invalid_request,
            "warehouse configuration " + where + " needs an absolute data directory");
    if (!fs::is_directory(directory))
        throw Error(
            ErrorCode::invalid_request,
            "Warehouse needs the directory " + directory.string());
    return directory;
}

Settings load_settings(const fs::path& root, const std::optional<fs::path>& credentials)
{
    const auto file = root / "config" / "warehouse.json";
    const auto where = file.string();
    if (!fs::is_regular_file(file) || fs::file_size(file) > 16384)
        throw Error(ErrorCode::invalid_request, "invalid warehouse configuration: " + where);
    std::ifstream input(file, std::ios::binary);
    const std::string raw{std::istreambuf_iterator<char>(input), {}};
    Json document;
    try {
        document = parse_json(raw, 16384);
    } catch (const std::exception&) {
        throw Error(ErrorCode::invalid_request, "invalid warehouse configuration: " + where);
    }
    exact(document, {"bind", "port", "data", "clients", "acquisition"}, where);
    Settings result;
    result.directory = text(document, "data", where);
    if (!result.directory.is_absolute())
        throw Error(
            ErrorCode::invalid_request,
            "warehouse configuration " + where + " needs an absolute data directory");
    if (!fs::is_directory(result.directory))
        throw Error(
            ErrorCode::invalid_request,
            "Warehouse needs the directory " + result.directory.string());
    result.bind = text(document, "bind", where);
    const auto& port = document.at("port");
    if (result.bind.empty() || !port.is_number_unsigned() || port.get<std::uint64_t>() == 0
        || port.get<std::uint64_t>() > 65535)
        throw Error(
            ErrorCode::invalid_request,
            "warehouse configuration " + where + " needs a bind address and a port in 1-65535");
    result.port = static_cast<std::uint16_t>(port.get<std::uint64_t>());
    const auto& clients = document.at("clients");
    if (!clients.is_array() || clients.empty() || clients.size() > 64)
        throw Error(ErrorCode::invalid_request, where + " needs 1-64 clients");
    for (const auto& client : clients) {
        exact(client, {"fingerprint"}, where);
        std::string fingerprint;
        try {
            fingerprint = ipc::normalize_fingerprint(text(client, "fingerprint", where));
        } catch (...) {
            throw Error(ErrorCode::invalid_request, where + " has an invalid client fingerprint");
        }
        if (!result.clients.insert(fingerprint).second)
            throw Error(ErrorCode::invalid_request, where + " has duplicate clients");
        result.tls.peers.push_back(fingerprint);
    }
    const auto certificate = root / "config/tls/server.crt", key = root / "config/tls/server.key";
    for (const auto& path : {certificate, key})
        if (!fs::is_regular_file(path))
            throw Error(
                ErrorCode::invalid_request,
                "Warehouse needs TLS identity " + path.string());
    result.tls.certificate_file = certificate.string();
    result.tls.private_key_file = key.string();
    const auto& acquisition = document.at("acquisition");
    exact(acquisition, {"exchanges", "tushare", "update_at"}, where);
    if (const auto& at = acquisition.at("update_at"); !at.is_null()) {
        static const std::regex clock("([01][0-9]|2[0-3]):[0-5][0-9]");
        const auto text = at.is_string() ? at.get<std::string>() : std::string{};
        if (!std::regex_match(text, clock))
            throw Error(ErrorCode::invalid_request, where + " needs update_at as HH:MM or null");
        result.update_at = std::chrono::hours(std::stoi(text.substr(0, 2)))
            + std::chrono::minutes(std::stoi(text.substr(3)));
    }
    const auto& exchanges = acquisition.at("exchanges");
    if (!exchanges.is_array() || exchanges.size() > 6)
        throw Error(ErrorCode::invalid_request, where + " needs up to six acquisition exchanges");
    std::set<std::string> seen;
    for (const auto& exchange : exchanges) {
        const auto value = exchange.is_string() ? exchange.get<std::string>() : std::string{};
        if (!std::set<std::string>{"SHFE", "INE", "CZCE", "DCE", "CFFEX", "GFEX"}.contains(value)
            || !seen.insert(value).second)
            throw Error(
                ErrorCode::invalid_request,
                where + " has an unknown or duplicate acquisition exchange");
        result.exchanges.push_back(value);
    }
    const auto& tushare = acquisition.at("tushare");
    if (!tushare.is_null()) {
        exact(tushare, {"requests_per_minute"}, where);
        const auto& budget = tushare.at("requests_per_minute");
        if (!budget.is_number_unsigned() || budget.get<std::uint64_t>() < 1
            || budget.get<std::uint64_t>() > 500)
            throw Error(
                ErrorCode::invalid_request,
                where + " needs Tushare requests_per_minute in 1-500");
        result.tushare_requests_per_minute = budget.get<unsigned>();
        if (!credentials)
            throw Error(
                ErrorCode::invalid_request,
                "Warehouse has no systemd credentials for " + where);
        result.tushare_token = secret(*credentials, "asterion.warehouse.tushare.token");
        if (std::any_of(
                result.tushare_token.begin(),
                result.tushare_token.end(),
                [](unsigned char c) {
                    return c <= 32 || c == 127;
                }))
            throw Error(
                ErrorCode::invalid_request,
                "invalid systemd credential "
                    + (*credentials / "asterion.warehouse.tushare.token").string());
    }
    result.alert_webhook =
        load_webhook_credential(credentials, {"asterion.warehouse.webhook", "webhook"});
    result.rules = load_exchange_rules(root / "config" / "exchange_rules.json");
    return result;
}

} // namespace asterion::warehouse
