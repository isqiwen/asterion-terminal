#pragma once
#include <asterion/base/time.hpp>
#include <chrono>
#include <cstdint>
#include <memory>
#include <sys/socket.h>
#include <sys/un.h>

namespace asterion {

inline constexpr std::uint64_t watchdog_stall_limit_ms = 30000;

// The liveness signal for systemd's WatchdogSec=. Outside such a unit it does nothing.
class SystemdWatchdog final
{
public:
    explicit SystemdWatchdog(std::shared_ptr<const Clock> clock = default_clock());
    ~SystemdWatchdog();
    SystemdWatchdog(const SystemdWatchdog&) = delete;
    SystemdWatchdog& operator=(const SystemdWatchdog&) = delete;
    // Sends at most twice per watchdog interval, as systemd asks.
    void notify();
    bool notify_if_healthy(bool healthy);

private:
    int socket_ = -1;
    sockaddr_un address_{};
    socklen_t length_ = 0;
    std::chrono::steady_clock::duration interval_{};
    std::chrono::steady_clock::time_point next_{};
    std::shared_ptr<const Clock> clock_;
};

} // namespace asterion
