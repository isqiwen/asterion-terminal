#include <asterion/system/ipc/rpc_client.hpp>
#include <asterion/system/ipc/local_channel.hpp>
#include <asterion/base/error.hpp>
#include "local_security.hpp"
#include "tls_security.hpp"
#include <asio.hpp>
#include <asio/ssl.hpp>
#include <openssl/err.h>
#include <openssl/ssl.h>
#include <algorithm>
#include <array>
#include <atomic>
#include <list>
#include <vector>
#include <type_traits>
#include <utility>

namespace asterion::ipc {

using namespace std::chrono_literals;
using Local = asio::local::stream_protocol;
using Tcp = asio::ip::tcp;
using Tls = asio::ssl::stream<Tcp::socket>;

struct Reactor::Impl
{
    asio::io_context io;
    // Set by wake() and taken by the next wait(): a wake-up is never lost to a
    // client that pumps the loop in between.
    std::atomic<bool> woken{false};
};

Reactor::Reactor()
    : impl_(std::make_unique<Impl>())
{}

Reactor::~Reactor() = default;

void Reactor::wait(std::optional<std::chrono::milliseconds> limit)
{
    if (impl_->woken.exchange(false))
        return;
    auto& io = impl_->io;
    io.restart();
    // Without outstanding I/O the loop would return at once instead of waiting.
    const auto work = asio::make_work_guard(io);
    if (limit)
        io.run_one_for(*limit);
    else
        io.run_one();
}

void Reactor::wake()
{
    // The posted handler only interrupts a wait that is already blocking.
    if (!impl_->woken.exchange(true))
        asio::post(impl_->io, [] {});
}

struct RpcClient::Impl
{
    struct Pending
    {
        virtual ~Pending() = default;
        virtual void cancel() = 0;
        virtual void advance() = 0;

        bool done = false;
    };

    template <class Stream, class Result>
    struct Exchange final : Pending, std::enable_shared_from_this<Exchange<Stream, Result>>
    {
        enum class Phase
        {
            resolving,
            connecting,
            handshaking,
            sending,
            receiving
        };

        Exchange(
            Impl& client,
            Stream stream,
            std::string payload,
            std::chrono::milliseconds reply_timeout,
            std::chrono::steady_clock::time_point expires,
            std::chrono::milliseconds send_timeout,
            std::function<void(Payload)> frame,
            bool keep_alive = false,
            bool reused = false)
            : client(client),
              stream(std::move(stream)),
              timer(client.io),
              resolver(client.io),
              frame(std::move(frame)),
              retry_payload(reused ? payload : std::string{}),
              payload(client.payloads.retain(std::move(payload))),
              reply_timeout(reply_timeout),
              send_timeout(send_timeout),
              expires(expires),
              keep_alive(keep_alive),
              reused(reused)
        {}

        void close()
        {
            asio::error_code ignored;
            resolver.cancel();
            timer.cancel();
            stream.lowest_layer().close(ignored);
        }

        void fail(std::exception_ptr error)
        {
            if (this->done)
                return;
            this->done = true;
            close();
            result.set_exception(std::move(error));
        }

        std::string timeout_message() const
        {
            switch (phase) {
                case Phase::resolving:
                    return "RPC address resolution timed out";
                case Phase::connecting:
                    return "RPC connection timed out";
                case Phase::handshaking:
                    return "RPC TLS handshake timed out";
                case Phase::sending:
                case Phase::receiving:
                    if constexpr (std::is_void_v<Result>)
                        return "RPC stream timed out waiting for next frame";
                    if (keep_alive)
                        return "RPC read timed out";
                    return "RPC request timed out; command outcome may be unknown";
            }
            return "RPC request timed out; command outcome may be unknown";
        }

        std::string failure_message(asio::error_code error) const
        {
            if (error.category() == asio::error::get_ssl_category()) {
                const auto reason = ERR_GET_REASON(error.value());
                if (reason == SSL_R_CERTIFICATE_VERIFY_FAILED)
                    return "RPC server certificate fingerprint mismatch";
                if (reason == SSL_R_TLSV13_ALERT_CERTIFICATE_REQUIRED
                    || reason == SSL_R_SSLV3_ALERT_BAD_CERTIFICATE
                    || reason == SSL_R_TLSV1_ALERT_UNKNOWN_CA)
                    return "RPC client certificate rejected by server";
            }
            switch (phase) {
                case Phase::resolving:
                    return "RPC address resolution failed: " + error.message();
                case Phase::connecting:
                    if (error == asio::error::connection_refused)
                        return "RPC connection refused";
                    if (error == asio::error::host_unreachable
                        || error == asio::error::network_unreachable)
                        return "RPC host unreachable";
                    return "RPC connection failed before sending: " + error.message();
                case Phase::handshaking:
                    return "RPC TLS handshake failed: " + error.message();
                case Phase::sending:
                case Phase::receiving:
                    if constexpr (std::is_void_v<Result>) {
                        if (error == asio::error::eof || error == asio::error::connection_reset
                            || error == asio::ssl::error::stream_truncated)
                            return "RPC stream disconnected";
                        return "RPC stream failed: " + error.message();
                    }
                    if (keep_alive)
                        return "RPC read connection failed: " + error.message();
                    return "RPC connection failed; command outcome may be unknown: "
                        + error.message();
            }
            return "RPC connection failed; command outcome may be unknown: " + error.message();
        }

        void cancel() override
        {
            const char* message = "RPC request cancelled; command outcome may be unknown";
            if (phase == Phase::resolving || phase == Phase::connecting
                || phase == Phase::handshaking)
                message = "RPC connection cancelled";
            else if constexpr (std::is_void_v<Result>)
                message = "RPC stream cancelled";
            else if (keep_alive)
                message = "RPC read cancelled";
            fail(std::make_exception_ptr(Error(ErrorCode::unavailable, message)));
        }

        void advance() override
        {
            if constexpr (std::is_void_v<Result>) {
                if (client.polling && std::exchange(delivered, false))
                    return;
                if (!this->done && std::exchange(next_frame, false))
                    receive();
            }
        }

        bool accepted(asio::error_code error)
        {
            if (this->done)
                return false;
            if (std::chrono::steady_clock::now() >= expires) {
                fail(std::make_exception_ptr(Error(ErrorCode::unavailable, timeout_message())));
                return false;
            }
            if (error) {
                // Only an idempotent query on a pooled keep-alive TLS socket may reconnect once
                // if the peer closed the idle connection before answering.
                if constexpr (std::is_same_v<Stream, Tls> && !std::is_void_v<Result>) {
                    if (reused && !retry_payload.empty()) {
                        reused = false;
                        close();
                        payload.reset();
                        try {
                            payload = client.payloads.retain(std::move(retry_payload));
                            retry_payload.clear();
                            // Asio 1.30.2 move assignment overwrites an occupied SSL handle.
                            Tls replacement(client.io, *client.tls);
                            std::swap(stream, replacement);
                            start();
                            return false;
                        } catch (...) {
                            fail(std::current_exception());
                            return false;
                        }
                    }
                }
                fail(
                    std::make_exception_ptr(Error(ErrorCode::unavailable, failure_message(error))));
                return false;
            }
            return true;
        }

        void deadline(std::chrono::milliseconds timeout)
        {
            timer.expires_at(std::min(expires, std::chrono::steady_clock::now() + timeout));
            timer.async_wait([self = this->shared_from_this()](asio::error_code error) {
                if (!error)
                    self->fail(
                        std::make_exception_ptr(
                            Error(ErrorCode::unavailable, self->timeout_message())));
            });
        }

        void start()
        {
            if (!accepted({}))
                return;
            if constexpr (std::is_same_v<Stream, Tls> && !std::is_void_v<Result>) {
                if (reused) {
                    send();
                    return;
                }
            }
            deadline(5s);
            const auto self = this->shared_from_this();
            if constexpr (!std::is_same_v<Stream, Local::socket>) {
                phase = Phase::resolving;
                resolver.async_resolve(
                    client.address,
                    std::to_string(client.port),
                    [self](asio::error_code error, Tcp::resolver::results_type addresses) {
                        if (!self->accepted(error))
                            return;
                        self->endpoints.clear();
                        for (const auto& entry : addresses)
                            self->endpoints.push_back(entry.endpoint());
                        std::stable_partition(
                            self->endpoints.begin(),
                            self->endpoints.end(),
                            [](const Tcp::endpoint& endpoint) {
                                return endpoint.address().is_v4();
                            });
                        self->phase = Phase::connecting;
                        asio::async_connect(
                            self->stream.lowest_layer(),
                            self->endpoints,
                            [self](asio::error_code error, const Tcp::endpoint&) {
                                if (!self->accepted(error))
                                    return;
                                if constexpr (std::is_same_v<Stream, Tls>) {
                                    self->phase = Phase::handshaking;
                                    // Match RpcHost::Options::handshake (10 s) so slow remote mTLS links finish.
                                    self->deadline(10s);
                                    self->stream.async_handshake(
                                        asio::ssl::stream_base::client,
                                        [self](asio::error_code error) {
                                            if (self->accepted(error))
                                                self->send();
                                        });
                                } else
                                    self->send();
                            });
                    });
            } else {
                phase = Phase::connecting;
                stream.async_connect(
                    Local::endpoint(client.address),
                    [self](asio::error_code error) {
                        if (!self->accepted(error))
                            return;
                        try {
                            detail::verify_local_peer(self->stream.native_handle());
                            self->send();
                        } catch (...) {
                            self->fail(std::current_exception());
                        }
                    });
            }
        }

        void send()
        {
            phase = Phase::sending;
            deadline(send_timeout);
            const auto size = static_cast<std::uint32_t>(payload->size());
            header = {
                static_cast<unsigned char>(size >> 24),
                static_cast<unsigned char>(size >> 16),
                static_cast<unsigned char>(size >> 8),
                static_cast<unsigned char>(size)
            };
            // A plain TCP connection starts with the magic, sent with the only request.
            std::array<asio::const_buffer, 3> buffers{
                asio::buffer(connection_magic, std::is_same_v<Stream, Tcp::socket> ? 4 : 0),
                asio::buffer(header),
                asio::buffer(*payload)
            };
            asio::async_write(
                stream,
                buffers,
                [self = this->shared_from_this()](asio::error_code error, std::size_t) {
                    if (self->accepted(error))
                        self->receive();
                });
        }

        void receive()
        {
            phase = Phase::receiving;
            payload.reset();
            deadline(reply_timeout);
            asio::async_read(
                stream,
                asio::buffer(header),
                [self = this->shared_from_this()](asio::error_code error, std::size_t) {
                    if (!self->accepted(error))
                        return;
                    self->retry_payload.clear();
                    self->reused = false;
                    const auto& h = self->header;
                    const auto size = (std::uint32_t{h[0]} << 24) | (std::uint32_t{h[1]} << 16)
                        | (std::uint32_t{h[2]} << 8) | h[3];
                    if (!size || size > self->client.frame_bytes) {
                        self->fail(
                            std::make_exception_ptr(Error(
                                ErrorCode::resource_exhausted,
                                "IPC frame too large or empty")));
                        return;
                    }
                    std::shared_ptr<std::string> incoming;
                    try {
                        incoming = self->client.payloads.allocate(size);
                    } catch (const Error& error) {
                        self->fail(
                            std::make_exception_ptr(Error(
                                error.code(),
                                "RPC response payload capacity reached; command outcome may be unknown")));
                        return;
                    } catch (...) {
                        self->fail(std::current_exception());
                        return;
                    }
                    self->payload = incoming;
                    asio::async_read(
                        self->stream,
                        asio::buffer(*incoming),
                        [self](asio::error_code error, std::size_t) {
                            if (!self->accepted(error))
                                return;
                            if constexpr (std::is_void_v<Result>) {
                                self->timer.cancel();
                                try {
                                    self->frame(std::move(self->payload));
                                    self->next_frame = true;
                                    self->delivered = !self->client.polling;
                                } catch (...) {
                                    self->fail(std::current_exception());
                                }
                            } else {
                                self->done = true;
                                self->resolver.cancel();
                                self->timer.cancel();
                                if constexpr (std::is_same_v<Stream, Tls>) {
                                    if (self->keep_alive)
                                        self->client.return_idle_tls(std::move(self->stream));
                                    else
                                        self->close();
                                } else {
                                    self->close();
                                }
                                self->result.set_value(std::move(self->payload));
                            }
                        });
                });
        }

        Impl& client;
        Stream stream;
        asio::steady_timer timer;
        Tcp::resolver resolver;
        std::vector<Tcp::endpoint> endpoints;
        std::promise<Result> result;
        std::function<void(Payload)> frame;
        bool next_frame = false;
        bool delivered = false;
        std::string retry_payload;
        Payload payload;
        std::array<unsigned char, 4> header{};
        const std::chrono::milliseconds reply_timeout;
        const std::chrono::milliseconds send_timeout;
        const std::chrono::steady_clock::time_point expires;
        const bool keep_alive = false;
        bool reused = false;
        Phase phase = Phase::connecting;
    };

    struct IdleTls
    {
        Tls stream;
        std::chrono::steady_clock::time_point expires;
    };

    void clear_idle_tls()
    {
        asio::error_code ignored;
        for (auto& entry : idle_tls)
            entry.stream.lowest_layer().close(ignored);
        idle_tls.clear();
    }

    std::optional<Tls> take_idle_tls()
    {
        const auto now = std::chrono::steady_clock::now();
        asio::error_code ignored;
        while (!idle_tls.empty()) {
            auto entry = std::move(idle_tls.back());
            idle_tls.pop_back();
            if (now < entry.expires && entry.stream.lowest_layer().is_open())
                return std::move(entry.stream);
            entry.stream.lowest_layer().close(ignored);
        }
        return std::nullopt;
    }

    void return_idle_tls(Tls stream)
    {
        // Stay comfortably inside RpcHost's 30 s idle receive deadline.
        const auto now = std::chrono::steady_clock::now();
        asio::error_code ignored;
        idle_tls.remove_if([&](IdleTls& entry) {
            if (now < entry.expires && entry.stream.lowest_layer().is_open())
                return false;
            entry.stream.lowest_layer().close(ignored);
            return true;
        });
        if (idle_tls.size() < capacity && stream.lowest_layer().is_open())
            idle_tls.push_back({std::move(stream), now + 20s});
        else
            stream.lowest_layer().close(ignored);
    }

    Impl(
        Reactor* reactor,
        std::string address,
        std::uint16_t port,
        std::size_t capacity,
        PayloadBudget payloads,
        std::size_t frame_bytes)
        : own(reactor ? nullptr : std::make_unique<asio::io_context>()),
          io(reactor ? reactor->impl_->io : *own),
          address(std::move(address)),
          port(port),
          capacity(capacity),
          frame_bytes(frame_bytes),
          payloads(std::move(payloads))
    {
        if (this->address.empty() || this->address.find('\0') != std::string::npos || !capacity)
            throw std::invalid_argument("invalid RPC client endpoint or capacity");
        if (!frame_bytes || frame_bytes > Channel::max_frame
            || frame_bytes > this->payloads.limit())
            throw std::invalid_argument("invalid RPC client payload limits");
    }

    ~Impl()
    {
        for (const auto& request : active)
            request->cancel();
        clear_idle_tls();
    }

    template <class Result, class Stream>
    std::future<Result> begin(
        Stream stream,
        std::string payload,
        std::chrono::milliseconds timeout,
        std::chrono::steady_clock::time_point expires,
        std::chrono::milliseconds send_timeout,
        std::function<void(Payload)> frame,
        bool keep_alive = false,
        bool reused = false)
    {
        auto call = std::make_shared<Exchange<Stream, Result>>(
            *this,
            std::move(stream),
            std::move(payload),
            timeout,
            expires,
            send_timeout,
            std::move(frame),
            keep_alive,
            reused);
        auto result = call->result.get_future();
        active.push_back(call);
        call->start();
        return result;
    }

    template <class Result>
    std::future<Result> request(
        std::string payload,
        std::chrono::milliseconds reply_timeout,
        std::chrono::steady_clock::time_point deadline,
        std::chrono::milliseconds send_timeout,
        std::function<void(Payload)> frame = {},
        bool reuse_connection = false)
    {
        if (payload.empty() || payload.size() > frame_bytes)
            throw Error(ErrorCode::resource_exhausted, "IPC frame too large or empty");
        if (reply_timeout <= 0ms)
            throw std::invalid_argument("RPC reply timeout must be positive");
        std::erase_if(active, [](const auto& call) {
            return call->done;
        });
        if (active.size() >= capacity)
            throw Error(ErrorCode::resource_exhausted, "RPC client request capacity reached");
        if (tls) {
            if constexpr (!std::is_void_v<Result>) {
                if (reuse_connection) {
                    if (auto pooled = take_idle_tls())
                        return begin<Result>(
                            std::move(*pooled),
                            std::move(payload),
                            reply_timeout,
                            deadline,
                            send_timeout,
                            std::move(frame),
                            true,
                            true);
                    return begin<Result>(
                        Tls(io, *tls),
                        std::move(payload),
                        reply_timeout,
                        deadline,
                        send_timeout,
                        std::move(frame),
                        true,
                        false);
                }
            }
            return begin<Result>(
                Tls(io, *tls),
                std::move(payload),
                reply_timeout,
                deadline,
                send_timeout,
                std::move(frame));
        }
        if (tcp)
            return begin<Result>(
                Tcp::socket(io),
                std::move(payload),
                reply_timeout,
                deadline,
                send_timeout,
                std::move(frame),
                reuse_connection);
        return begin<Result>(
            Local::socket(io),
            std::move(payload),
            reply_timeout,
            deadline,
            send_timeout,
            std::move(frame),
            reuse_connection);
    }

    // A client pumped on its own has its own loop.
    const std::unique_ptr<asio::io_context> own;
    asio::io_context& io;
    const std::string address;
    const std::uint16_t port;
    const std::size_t capacity, frame_bytes;
    const PayloadBudget payloads;
    std::shared_ptr<asio::ssl::context> tls;
    bool tcp = false;
    bool polling = false;
    std::vector<std::shared_ptr<Pending>> active;
    // Node erasure avoids Asio 1.30.2's leaking TLS move assignment.
    std::list<IdleTls> idle_tls;
};

RpcClient::RpcClient(
    Reactor* reactor,
    std::string endpoint,
    std::size_t capacity,
    PayloadBudget payloads,
    std::size_t frame_bytes)
    : impl_(
          std::make_unique<
              Impl>(reactor, std::move(endpoint), 0, capacity, std::move(payloads), frame_bytes))
{
    if (impl_->address.front() != '/')
        throw std::invalid_argument("invalid local socket path");
    static_cast<void>(Local::endpoint(impl_->address));
}

RpcClient::RpcClient(
    Reactor* reactor,
    std::string host,
    std::uint16_t port,
    TlsIdentity identity,
    std::size_t capacity,
    PayloadBudget payloads,
    std::size_t frame_bytes)
    : impl_(
          std::make_unique<
              Impl>(reactor, std::move(host), port, capacity, std::move(payloads), frame_bytes))
{
    if (!port)
        throw std::invalid_argument("TCP host, port and positive timeout are required");
    if (!identity.empty())
        impl_->tls = detail::tls_context(identity);
    impl_->tcp = true;
}

RpcClient::RpcClient(
    std::string endpoint,
    std::size_t capacity,
    PayloadBudget payloads,
    std::size_t frame_bytes)
    : RpcClient(nullptr, std::move(endpoint), capacity, std::move(payloads), frame_bytes)
{}

RpcClient::RpcClient(
    std::string host,
    std::uint16_t port,
    TlsIdentity identity,
    std::size_t capacity,
    PayloadBudget payloads,
    std::size_t frame_bytes)
    : RpcClient(
          nullptr,
          std::move(host),
          port,
          std::move(identity),
          capacity,
          std::move(payloads),
          frame_bytes)
{}

RpcClient::RpcClient(
    Reactor& reactor,
    std::string endpoint,
    std::size_t capacity,
    PayloadBudget payloads,
    std::size_t frame_bytes)
    : RpcClient(&reactor, std::move(endpoint), capacity, std::move(payloads), frame_bytes)
{}

RpcClient::RpcClient(
    Reactor& reactor,
    std::string host,
    std::uint16_t port,
    TlsIdentity identity,
    std::size_t capacity,
    PayloadBudget payloads,
    std::size_t frame_bytes)
    : RpcClient(
          &reactor,
          std::move(host),
          port,
          std::move(identity),
          capacity,
          std::move(payloads),
          frame_bytes)
{}

RpcClient::~RpcClient() = default;

std::future<Payload> RpcClient::request(
    std::string payload,
    std::chrono::milliseconds reply_timeout,
    std::chrono::steady_clock::time_point deadline,
    std::chrono::milliseconds send_timeout,
    bool reuse_connection)
{
    return impl_->request<Payload>(
        std::move(payload),
        reply_timeout,
        deadline,
        send_timeout,
        {},
        reuse_connection);
}

std::future<void> RpcClient::watch(
    std::string payload,
    std::chrono::milliseconds frame_timeout,
    std::function<void(Payload)> frame)
{
    return impl_->request<void>(
        std::move(payload),
        frame_timeout,
        std::chrono::steady_clock::time_point::max(),
        5s,
        std::move(frame));
}

void RpcClient::cancel()
{
    for (const auto& call : impl_->active)
        call->cancel();
    impl_->clear_idle_tls();
}

void RpcClient::poll(std::chrono::milliseconds wait)
{
    impl_->polling = true;
    for (const auto& call : impl_->active)
        call->advance();
    impl_->io.restart();
    if (wait > 0ms) {
        // Keep the wait bounded even when computation has no outstanding RPC.
        const auto work = asio::make_work_guard(impl_->io);
        impl_->io.run_for(wait);
    } else
        impl_->io.poll();
    impl_->polling = false;
    for (const auto& call : impl_->active)
        call->advance();
    std::erase_if(impl_->active, [](const auto& call) {
        return call->done;
    });
}

} // namespace asterion::ipc
