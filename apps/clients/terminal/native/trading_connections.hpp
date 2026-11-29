#pragma once
#include <asterion/base/serialization.hpp>
#include <asterion/system/ipc/tcp_channel.hpp>
#include <filesystem>
#include <mutex>

namespace asterion::terminal {

struct TradingEndpoint
{
    std::string host, session;
    std::uint16_t port;
    ipc::TlsIdentity tls;
};

// Saved destinations contain no CTP credentials. The Terminal's private key
// stays in its own installation and is never included in a snapshot.
class TradingConnections
{
public:
    explicit TradingConnections(std::filesystem::path data)
        : data_(std::move(data))
    {}

    Json snapshot() const;
    Json get(const std::string& id) const;
    void save(Json value, const std::string& revision);
    void remove(const std::string& id, const std::string& revision);
    std::string fingerprint() const;
    void prepare_identity();
    std::string rotate_identity();
    ipc::TlsIdentity tls(const std::string& server_fingerprint) const;
    TradingEndpoint endpoint(const std::string& id) const;

private:
    std::filesystem::path path(const std::string& id) const;

    std::filesystem::path data_;
    mutable std::mutex fingerprint_mutex_;
    mutable std::filesystem::file_time_type certificate_mtime_{};
    mutable std::uintmax_t certificate_size_ = 0;
    mutable std::string cached_fingerprint_;
};

} // namespace asterion::terminal
