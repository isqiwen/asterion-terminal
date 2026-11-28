#pragma once
#include <asterion/base/error.hpp>
#include <asterion/system/ipc/rpc_client.hpp>
#include <asterion/system/ipc/tcp_channel.hpp>
#include <asterion/system/process/child.hpp>
#include <deque>
#include <string_view>
#include <thread>

namespace asterion::testing_support {

inline void wait_for_service_port(ChildProcess& process, std::uint16_t port, std::string_view name)
{
    using namespace std::chrono_literals;
    const auto deadline = std::chrono::steady_clock::now() + 10s;
    for (;;) {
        try {
            ipc::TcpChannel::connect("127.0.0.1", port, 100ms);
            return;
        } catch (const Error& error) {
            if (process.exited())
                throw std::runtime_error(
                    std::string(name) + " exited before listening ("
                    + std::to_string(process.exit_code()) + ")");
            if (std::chrono::steady_clock::now() >= deadline)
                throw std::runtime_error(std::string(name) + " did not listen: " + error.what());
            std::this_thread::sleep_for(10ms);
        }
    }
}

// Synchronous test view over the production TLS client, including watch frames.
class WarehouseChannel
{
    struct State
    {
        State(std::uint16_t port, ipc::TlsIdentity tls)
            : client("127.0.0.1", port, std::move(tls), 1, PayloadBudget(64 * 1024 * 1024))
        {}

        std::deque<Payload> frames;
        std::future<void> finished;
        ipc::RpcClient client;
    };

public:
    WarehouseChannel(std::uint16_t port, ipc::TlsIdentity tls)
        : state_(std::make_unique<State>(port, std::move(tls)))
    {}

    void send(std::string value, std::chrono::milliseconds timeout)
    {
        auto* s = state_.get();
        s->client.cancel();
        s->client.poll();
        s->frames.clear();
        s->finished = s->client.watch(std::move(value), timeout, [s](Payload frame) {
            s->frames.push_back(std::move(frame));
        });
    }

    std::string receive(std::chrono::milliseconds timeout)
    {
        auto& s = *state_;
        const auto deadline = std::chrono::steady_clock::now() + timeout;
        while (s.frames.empty()) {
            s.client.poll(std::chrono::milliseconds(10));
            if (s.frames.empty()
                && s.finished.wait_for(std::chrono::seconds(0)) == std::future_status::ready) {
                s.finished.get();
                throw std::runtime_error("Warehouse closed before a frame");
            }
            if (std::chrono::steady_clock::now() >= deadline)
                throw std::runtime_error("Warehouse response timed out");
        }
        auto value = *s.frames.front();
        s.frames.pop_front();
        return value;
    }

    void close()
    {
        state_->client.cancel();
    }

private:
    std::unique_ptr<State> state_;
};

} // namespace asterion::testing_support
