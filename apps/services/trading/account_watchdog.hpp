#pragma once
#include "live_session.hpp"
#include "systemd_watchdog.hpp"
#include <asterion/system/progress.hpp>

namespace asterion::trading {

// systemd restarts an instance whose startup recovery or account loop has
// stalled: initialization, state loop, or a pending command/write has not
// moved within this limit.
inline bool watchdog_healthy(
    const Progress::Observation& initialization,
    const LiveSession::Health* account,
    std::uint64_t stall_limit_ms = watchdog_stall_limit_ms)
{
    if (initialization.pending && initialization.age_ms > stall_limit_ms)
        return false;
    if (!account)
        return true;
    return account->state.age_ms <= stall_limit_ms
        && (!account->command.pending || account->command.age_ms <= stall_limit_ms)
        && (!account->persistence.pending || account->persistence.age_ms <= stall_limit_ms);
}

} // namespace asterion::trading
