#include "ws_heads.hpp"

#include <curl/curl.h>

#include <algorithm>
#include <stdexcept>
#include <string_view>

#if LIBCURL_VERSION_NUM >= 0x075600
#include "json.hpp"

#include <array>
#include <cerrno>
#include <chrono>
#include <limits>
#include <poll.h>
#endif

namespace arb::live {
namespace {

struct CurlRuntime {
    CurlRuntime() {
        if (curl_global_init(CURL_GLOBAL_DEFAULT) != CURLE_OK) {
            throw std::runtime_error("WebSocket libcurl initialization failed");
        }
    }

    ~CurlRuntime() { curl_global_cleanup(); }
};

struct Endpoint {
    std::string url;
    std::string scheme;
    bool loopback;
};

Endpoint parse_endpoint(const std::string& url) {
    constexpr auto invalid_url = "WebSocket endpoint requires WSS or literal loopback WS";
    const auto scheme_end = url.find("://");
    if (scheme_end == std::string::npos || url.find('#') != std::string::npos ||
        std::any_of(url.begin(), url.end(), [](unsigned char ch) { return ch <= 0x20 || ch == 0x7f; })) {
        throw std::invalid_argument(invalid_url);
    }
    const auto authority = std::string_view(url).substr(scheme_end + 3);
    const auto host_port = authority.substr(0, authority.find_first_of("/?"));
    auto loopback_host = [&](std::string_view host) {
        return host_port == host ||
               (host_port.starts_with(host) && host_port[host.size()] == ':');
    };
    const bool loopback = loopback_host("127.0.0.1") || loopback_host("[::1]");

    static const CurlRuntime runtime;
    const std::unique_ptr<CURLU, decltype(&curl_url_cleanup)> parsed(curl_url(), curl_url_cleanup);
    if (!parsed || curl_url_set(parsed.get(), CURLUPART_URL, url.c_str(),
                                CURLU_DISALLOW_USER | CURLU_NON_SUPPORT_SCHEME) != CURLUE_OK) {
        throw std::invalid_argument(invalid_url);
    }
    auto part = [&](CURLUPart field) {
        char* value = nullptr;
        const auto status = curl_url_get(parsed.get(), field, &value, 0);
        const std::unique_ptr<char, decltype(&curl_free)> holder(value, curl_free);
        return status == CURLUE_OK ? std::string(holder.get()) : std::string{};
    };
    const auto scheme = part(CURLUPART_SCHEME);
    if (part(CURLUPART_HOST).empty() || (scheme != "wss" && !(scheme == "ws" && loopback))) {
        throw std::invalid_argument(invalid_url);
    }
    return {url, scheme, loopback};
}

#if LIBCURL_VERSION_NUM >= 0x075600

using TimePoint = Clock::time_point;
using Milliseconds = std::chrono::milliseconds;
constexpr auto max_startup_wait = Milliseconds{3000};
constexpr std::size_t max_message_bytes = 64 * 1024;
constexpr std::string_view subscribe_request =
    R"({"jsonrpc":"2.0","id":1,"method":"eth_subscribe","params":["newHeads"]})";

bool hex_body(std::string_view value) {
    return value.size() > 2 && value.starts_with("0x") &&
           std::all_of(value.begin() + 2, value.end(), [](char ch) {
               return (ch >= '0' && ch <= '9') || (ch >= 'a' && ch <= 'f') || (ch >= 'A' && ch <= 'F');
           });
}

bool valid_hash(const Json::Value& value) {
    if (!value.isString()) return false;
    const auto text = value.asString();
    return text.size() == 66 && hex_body(text);
}

bool valid_height(const Json::Value& value) {
    if (!value.isString()) return false;
    const auto text = value.asString();
    return text.size() <= 18 && hex_body(text) && (text.size() == 3 || text[2] != '0');
}

bool supported(const Endpoint& endpoint) {
    const auto* version = curl_version_info(CURLVERSION_NOW);
    if (!version || !version->protocols || (!endpoint.loopback && !(version->features & CURL_VERSION_ASYNCHDNS))) {
        return false;
    }
    for (const char* const* protocol = version->protocols; *protocol; ++protocol) {
        if (endpoint.scheme == *protocol) return true;
    }
    return false;
}

std::size_t reject_response_data(char*, std::size_t, std::size_t, void*) noexcept {
    return 0;
}

#endif

}  // namespace

class WsHeads::Impl {
public:
    explicit Impl(const std::string& endpoint) : endpoint_(parse_endpoint(endpoint)) {}

    ~Impl() {
#if LIBCURL_VERSION_NUM >= 0x075600
        close();
#endif
    }

    bool next(Clock::time_point deadline) {
        if (Clock::now() >= deadline) return false;
#if LIBCURL_VERSION_NUM >= 0x075600
        if (failed_) throw std::runtime_error("WebSocket session failed; replace client");
        try {
            if (!connection_) start_upgrade();
            if (socket_ == CURL_SOCKET_BAD && !finish_upgrade(deadline)) return false;
            if (sent_ < subscribe_request.size() && !send_subscription(deadline)) return false;
            bool waiting_for_ack = subscription_.empty();
            auto wait_deadline = waiting_for_ack ? std::min(deadline, ack_deadline_) : deadline;
            while (Clock::now() < wait_deadline) {
                std::array<char, 4096> buffer;
                const curl_ws_frame* frame = nullptr;
                std::size_t size = 0;
                const auto status = curl_ws_recv(connection_.get(), buffer.data(), buffer.size(), &size, &frame);
                if (status == CURLE_AGAIN) {
                    if (!wait_socket(POLLIN, wait_deadline)) break;
                    continue;
                }
                if (status != CURLE_OK || !frame || (frame->flags & CURLWS_CLOSE)) {
                    throw std::runtime_error("WebSocket receive failed or session closed");
                }
                if (frame->flags & (CURLWS_PING | CURLWS_PONG)) continue;
                if (consume(*frame, std::string_view(buffer.data(), size))) return true;
                if (waiting_for_ack && !subscription_.empty()) {
                    waiting_for_ack = false;
                    wait_deadline = deadline;
                }
            }
            if (waiting_for_ack && Clock::now() >= ack_deadline_) {
                throw std::runtime_error("WebSocket subscription acknowledgement timed out");
            }
            return false;
        } catch (...) {
            failed_ = true;
            close();
            throw;
        }
#else
        throw std::runtime_error("WebSocket support unavailable in libcurl build");
#endif
    }

private:
    Endpoint endpoint_;

#if LIBCURL_VERSION_NUM >= 0x075600
    template<class T>
    void set(CURLoption option, T value) {
        if (curl_easy_setopt(connection_.get(), option, value) != CURLE_OK) {
            throw std::runtime_error("WebSocket libcurl option setup failed");
        }
    }

    void start_upgrade() {
        if (!supported(endpoint_)) {
            throw std::runtime_error("WebSocket support or bounded DNS unavailable in libcurl runtime");
        }
        connection_.reset(curl_easy_init());
        multi_.reset(curl_multi_init());
        if (!connection_ || !multi_) throw std::runtime_error("WebSocket libcurl handle initialization failed");
        set(CURLOPT_URL, endpoint_.url.c_str());
        set(CURLOPT_PROTOCOLS_STR, endpoint_.scheme.c_str());
        if (endpoint_.loopback) set(CURLOPT_NOPROXY, "*");
        set(CURLOPT_FOLLOWLOCATION, 0L);
        set(CURLOPT_DISALLOW_USERNAME_IN_URL, 1L);
        set(CURLOPT_SSL_VERIFYPEER, 1L);
        set(CURLOPT_SSL_VERIFYHOST, 2L);
        set(CURLOPT_NOSIGNAL, 1L);
        set(CURLOPT_TCP_NODELAY, 1L);
        set(CURLOPT_CONNECTTIMEOUT_MS, static_cast<long>(max_startup_wait.count()));
        set(CURLOPT_TIMEOUT_MS, static_cast<long>(max_startup_wait.count()));
        set(CURLOPT_WRITEFUNCTION, reject_response_data);
        set(CURLOPT_CONNECT_ONLY, 2L);
        startup_deadline_ = Clock::now() + max_startup_wait;
        if (curl_multi_add_handle(multi_.get(), connection_.get()) != CURLM_OK) {
            throw std::runtime_error("WebSocket upgrade initialization failed");
        }
        added_ = true;
    }

    void check_upgrade(CURLcode status) {
        long response_status = 0;
        if (status != CURLE_OK ||
            curl_easy_getinfo(connection_.get(), CURLINFO_RESPONSE_CODE, &response_status) != CURLE_OK ||
            response_status != 101 ||
            curl_easy_getinfo(connection_.get(), CURLINFO_ACTIVESOCKET, &socket_) != CURLE_OK ||
            socket_ == CURL_SOCKET_BAD) {
            throw std::runtime_error("WebSocket upgrade failed");
        }
    }

    bool finish_upgrade(TimePoint deadline) {
        const auto until = std::min(deadline, startup_deadline_);
        while (Clock::now() < until) {
            int running = 0;
            if (curl_multi_perform(multi_.get(), &running) != CURLM_OK) {
                throw std::runtime_error("WebSocket upgrade failed");
            }
            if (!running) {
                int queued = 0;
                const auto* message = curl_multi_info_read(multi_.get(), &queued);
                if (!message || message->msg != CURLMSG_DONE || message->easy_handle != connection_.get()) {
                    throw std::runtime_error("WebSocket upgrade failed");
                }
                check_upgrade(message->data.result);
                return true;
            }
            const auto remaining = std::chrono::ceil<Milliseconds>(until - Clock::now()).count();
            if (remaining > 0 &&
                curl_multi_poll(multi_.get(), nullptr, 0, static_cast<int>(remaining), nullptr) != CURLM_OK) {
                throw std::runtime_error("WebSocket upgrade polling failed");
            }
        }
        if (Clock::now() >= startup_deadline_) throw std::runtime_error("WebSocket startup timed out");
        return false;
    }

    void close() noexcept {
        // A connect-only socket remains available only while its easy handle is registered.
        if (added_) curl_multi_remove_handle(multi_.get(), connection_.get());
        added_ = false;
        connection_.reset();
        multi_.reset();
    }

    bool wait_socket(short events, TimePoint deadline) const {
        for (;;) {
            const auto remaining = std::chrono::ceil<Milliseconds>(deadline - Clock::now()).count();
            if (remaining <= 0) return false;
            pollfd descriptor{socket_, events, 0};
            const auto wait_ms = static_cast<int>(std::min<decltype(remaining)>(
                std::numeric_limits<int>::max(), remaining));
            const int result = ::poll(&descriptor, 1, wait_ms);
            if (result > 0) {
                if (descriptor.revents & events) return true;
                throw std::runtime_error("WebSocket socket closed or unavailable");
            }
            if (result == 0) continue;
            if (errno != EINTR) throw std::runtime_error("WebSocket socket polling failed");
        }
    }

    bool send_subscription(TimePoint deadline) {
        const auto until = std::min(deadline, startup_deadline_);
        while (sent_ < subscribe_request.size() && Clock::now() < until) {
            const auto remaining = subscribe_request.substr(sent_);
            std::size_t sent = 0;
            const auto status = curl_ws_send(connection_.get(), remaining.data(), remaining.size(),
                                             &sent, 0, CURLWS_TEXT);
            if ((status != CURLE_OK && status != CURLE_AGAIN) || sent > remaining.size()) {
                throw std::runtime_error("WebSocket subscription send failed");
            }
            sent_ += sent;
            if (sent == 0 && !wait_socket(POLLOUT, until)) break;
        }
        if (sent_ == subscribe_request.size()) {
            ack_deadline_ = Clock::now() + max_startup_wait;
            return true;
        }
        if (Clock::now() >= startup_deadline_) throw std::runtime_error("WebSocket subscription send timed out");
        return false;
    }

    bool consume(const curl_ws_frame& frame, std::string_view bytes) {
        if (!(frame.flags & CURLWS_TEXT) || frame.offset != static_cast<curl_off_t>(frame_offset_) ||
            frame.bytesleft < 0 || bytes.size() > max_message_bytes - message_.size() ||
            frame.bytesleft > static_cast<curl_off_t>(max_message_bytes - message_.size() - bytes.size())) {
            throw std::runtime_error("WebSocket data frame invalid or oversized");
        }
        message_.append(bytes);
        frame_offset_ += bytes.size();
        if (frame.bytesleft != 0) return false;
        frame_offset_ = 0;
        if (frame.flags & CURLWS_CONT) return false;
        const auto document = json::parse(message_);
        message_.clear();
        return accept_document(document);
    }

    bool accept_document(const Json::Value& document) {
        if (!document.isObject() || !document["jsonrpc"].isString() ||
            document["jsonrpc"].asString() != "2.0" || document.isMember("error")) {
            throw std::runtime_error("invalid WebSocket JSON-RPC envelope");
        }
        if (subscription_.empty()) {
            const auto& id = document["id"];
            const auto& result = document["result"];
            if ((id.type() != Json::intValue && id.type() != Json::uintValue) ||
                !id.isUInt64() || id.asUInt64() != 1 || !result.isString()) {
                throw std::runtime_error("invalid WebSocket subscription acknowledgement");
            }
            const auto subscription = result.asString();
            if (subscription.size() > 130 || !hex_body(subscription)) {
                throw std::runtime_error("invalid WebSocket subscription ID");
            }
            subscription_ = subscription;
            return false;
        }
        const auto& method = document["method"];
        const auto& params = document["params"];
        if (document.isMember("id") || !method.isString() || method.asString() != "eth_subscription" ||
            !params.isObject() || !params["subscription"].isString() ||
            params["subscription"].asString() != subscription_) {
            throw std::runtime_error("invalid or foreign WebSocket subscription notification");
        }
        const auto& result = params["result"];
        if (!result.isObject() || !valid_hash(result["hash"]) || !valid_hash(result["parentHash"]) ||
            !valid_height(result["number"])) {
            throw std::runtime_error("invalid WebSocket newHeads notification");
        }
        return true;
    }

    std::unique_ptr<CURL, decltype(&curl_easy_cleanup)> connection_{nullptr, curl_easy_cleanup};
    std::unique_ptr<CURLM, decltype(&curl_multi_cleanup)> multi_{nullptr, curl_multi_cleanup};
    curl_socket_t socket_ = CURL_SOCKET_BAD;
    TimePoint startup_deadline_{};
    TimePoint ack_deadline_{};
    std::string subscription_;
    std::string message_;
    std::size_t frame_offset_ = 0;
    std::size_t sent_ = 0;
    bool added_ = false;
    bool failed_ = false;
#endif
};

WsHeads::WsHeads(const std::string& endpoint) : impl_(std::make_unique<Impl>(endpoint)) {}
WsHeads::~WsHeads() = default;

bool WsHeads::next(Clock::time_point deadline) {
    return impl_->next(deadline);
}

}  // namespace arb::live
