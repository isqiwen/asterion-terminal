// Test-only Native fixture: suspended I/O without services or user state.
#include "terminal_application.hpp"
#include "service_io.hpp"
#include <asterion/base/serialization.hpp>
#include <asterion/base/error.hpp>
#include <chrono>
#include <cstdlib>
#include <mutex>

namespace asterion::terminal {

struct Application::Impl
{
    ~Impl()
    {
        if (running != 0)
            std::terminate();
    }

    ServiceIo io;
    PayloadBudget replies{1024 * 1024};
    unsigned running = 0;
    std::once_flag stopped;
};

Application::Application()
{
    if (std::getenv("ASTERION_TEST_BRIDGE_INIT_FAILURE"))
        throw Error(ErrorCode::recovery_required, "Fixture initialization requires recovery");
    impl_ = std::make_unique<Impl>();
}

void Application::stop() noexcept
{
    if (!impl_)
        return;
    try {
        std::call_once(impl_->stopped, [this] {
            impl_->io.stop();
        });
    } catch (...) {
    }
}

Application::~Application()
{
    stop();
}

std::future<void> Application::request(std::string wire, Completion complete)
{
    return impl_->io.submit<Payload>(
        [this, wire = std::move(wire)](std::stop_token stop) -> PolledTask<Payload> {
            const auto method = parse_json(wire).at("method");
            if (method == "fixture.untilStop")
                co_await PollUntil{[&] {
                    return stop.stop_requested();
                }};
            if (method == "fixture.slow") {
                ++impl_->running;
                const auto end = std::chrono::steady_clock::now() + std::chrono::milliseconds(250);
                co_await PollUntil{[&] {
                    return std::chrono::steady_clock::now() >= end;
                }};
                --impl_->running;
            }
            if (method == "fixture.fail")
                throw Error(ErrorCode::resource_exhausted, "Fixture response failure");
            co_return impl_->replies.retain(Json{{"running", impl_->running}}.dump());
        },
        std::move(complete),
        ServiceIo::Lane::application);
}

std::future<void> Application::market_watch(bool, WatchCompletion complete)
{
    return impl_->io.submit<std::optional<MarketWatch::Batch>>(
        [](std::stop_token) -> PolledTask<std::optional<MarketWatch::Batch>> {
            co_return std::nullopt;
        },
        std::move(complete),
        ServiceIo::Lane::application);
}

} // namespace asterion::terminal
