#include "rpc.hpp"
#include "json.hpp"

#include <curl/curl.h>

#include <algorithm>
#include <array>
#include <charconv>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <limits>
#include <stdexcept>
#include <string_view>
#include <unordered_map>
#include <utility>
#include <vector>

namespace arb::live {
namespace {

constexpr std::size_t max_response_bytes = 1024 * 1024;
constexpr std::size_t max_rpc_pools = 64;
constexpr long connect_timeout_ms = 2500L;
constexpr long request_timeout_ms = 5000L;
constexpr std::array selectors{"0x0dfe1681", "0xd21220a7", "0x0902f1ac"};

struct CurlRuntime {
    CurlRuntime() {
        if (curl_global_init(CURL_GLOBAL_DEFAULT) != CURLE_OK) {
            throw std::runtime_error("libcurl initialization failed");
        }
    }
    ~CurlRuntime() { curl_global_cleanup(); }
};

void ensure_curl() {
    static const CurlRuntime runtime;
}

CURL* make_handle() {
    CURL* handle = curl_easy_init();
    if (!handle) {
        throw std::runtime_error("libcurl handle initialization failed");
    }
    return handle;
}

bool is_loopback_endpoint(const std::string& endpoint) {
    ensure_curl();
    if (endpoint.find_first_of("\r\n") != std::string::npos ||
        endpoint.find('\0') != std::string::npos) {
        throw std::invalid_argument("invalid RPC endpoint URL");
    }
    const std::unique_ptr<CURLU, decltype(&curl_url_cleanup)> url(curl_url(), curl_url_cleanup);
    if (!url || curl_url_set(url.get(), CURLUPART_URL, endpoint.c_str(), CURLU_DISALLOW_USER) != CURLUE_OK) {
        throw std::invalid_argument("invalid RPC endpoint URL");
    }
    const auto get_part = [&](CURLUPart part) {
        char* text = nullptr;
        const auto status = curl_url_get(url.get(), part, &text, 0);
        const std::unique_ptr<char, decltype(&curl_free)> holder(text, curl_free);
        return status == CURLUE_OK ? std::string(holder.get()) : std::string{};
    };
    const auto scheme = get_part(CURLUPART_SCHEME);
    const auto host = get_part(CURLUPART_HOST);
    const bool loopback = host == "127.0.0.1" || host == "[::1]";
    if (host.empty() || !get_part(CURLUPART_FRAGMENT).empty() ||
        (scheme != "https" && !(scheme == "http" && loopback))) {
        throw std::invalid_argument("RPC endpoint requires HTTPS or literal loopback HTTP");
    }
    return loopback;
}

std::size_t collect_response(char* source, std::size_t size, std::size_t count, void* context) noexcept {
    auto& output = *static_cast<std::string*>(context);
    if (size == 0 || count == 0 || count > (max_response_bytes - output.size()) / size) {
        return 0;
    }
    const auto bytes = size * count;
    try {
        output.append(source, bytes);
        return bytes;
    } catch (...) {
        return 0;
    }
}

bool retryable_transport(CURLcode status) {
    switch (status) {
        case CURLE_COULDNT_RESOLVE_PROXY:
        case CURLE_COULDNT_RESOLVE_HOST:
        case CURLE_COULDNT_CONNECT:
        case CURLE_OPERATION_TIMEDOUT:
        case CURLE_SEND_ERROR:
        case CURLE_RECV_ERROR:
        case CURLE_GOT_NOTHING:
        case CURLE_PARTIAL_FILE:
            return true;
        default:
            return false;
    }
}

bool retryable_http(long status) {
    return status == 408 || status == 429 || status == 500 || status == 502 ||
           status == 503 || status == 504 || (status >= 520 && status <= 524);
}

class Http {
public:
    explicit Http(const std::string& endpoint)
        : loopback_(is_loopback_endpoint(endpoint)),
          headers_(curl_slist_append(nullptr, "Content-Type: application/json"), curl_slist_free_all),
          conn_(make_handle(), curl_easy_cleanup) {
        if (!headers_) {
            throw std::runtime_error("libcurl headers allocation failed");
        }
        set(CURLOPT_URL, endpoint.c_str());
        set(CURLOPT_PROTOCOLS_STR, loopback_ ? "https,http" : "https");
        if (loopback_) {
            set(CURLOPT_NOPROXY, "*");
        }
        set(CURLOPT_HTTPHEADER, headers_.get());
        set(CURLOPT_FOLLOWLOCATION, 0L);
        set(CURLOPT_DISALLOW_USERNAME_IN_URL, 1L);
        set(CURLOPT_SSL_VERIFYPEER, 1L);
        set(CURLOPT_SSL_VERIFYHOST, 2L);
        set(CURLOPT_CONNECTTIMEOUT_MS, connect_timeout_ms);
        set(CURLOPT_NOSIGNAL, 1L);
        set(CURLOPT_TCP_KEEPALIVE, 1L);
        set(CURLOPT_TCP_NODELAY, 1L);
        set(CURLOPT_MAXFILESIZE_LARGE, static_cast<curl_off_t>(max_response_bytes));
        set(CURLOPT_WRITEFUNCTION, collect_response);
        set(CURLOPT_WRITEDATA, &response_);
    }

    bool loopback_fixture() const { return loopback_; }

    Json::Value post(const Json::Value& call, Clock::time_point deadline) {
        const auto body = json::serialize(call);
        response_.clear();
        set(CURLOPT_POSTFIELDSIZE_LARGE, static_cast<curl_off_t>(body.size()));
        set(CURLOPT_COPYPOSTFIELDS, body.c_str());
        set(CURLOPT_TIMEOUT_MS, budget_ms(deadline));
        const CURLcode status = curl_easy_perform(conn_.get());
        if (status != CURLE_OK) {
            const auto message = std::string("RPC transport failed: ") + curl_easy_strerror(status);
            if (retryable_transport(status)) {
                throw RpcRetryable(message);
            }
            throw std::runtime_error(message);
        }
        long response_status = 0;
        if (curl_easy_getinfo(conn_.get(), CURLINFO_RESPONSE_CODE, &response_status) != CURLE_OK) {
            throw std::runtime_error("RPC HTTP response status unavailable");
        }
        if (response_status != 200) {
            const auto message = "RPC HTTP status " + std::to_string(response_status);
            if (retryable_http(response_status)) {
                throw RpcRetryable(message);
            }
            throw std::runtime_error(message);
        }
        return json::parse(response_);
    }

private:
    static long budget_ms(Clock::time_point deadline) {
        if (deadline == Clock::time_point::max()) {
            return request_timeout_ms;
        }
        const auto now = Clock::now();
        if (deadline <= now) {
            throw RpcRetryable("shadow deadline reached during RPC");
        }
        const auto time_left = std::chrono::ceil<std::chrono::milliseconds>(deadline - now).count();
        return static_cast<long>(std::min<std::int64_t>(request_timeout_ms, time_left));
    }

    template<class T>
    void set(CURLoption option, T value) {
        if (curl_easy_setopt(conn_.get(), option, value) != CURLE_OK) {
            throw std::runtime_error("libcurl option setup failed");
        }
    }

    bool loopback_;
    std::string response_;
    std::unique_ptr<curl_slist, decltype(&curl_slist_free_all)> headers_;
    std::unique_ptr<CURL, decltype(&curl_easy_cleanup)> conn_;
};

unsigned hex_digit(char byte) {
    if (byte >= '0' && byte <= '9') {
        return static_cast<unsigned>(byte - '0');
    }
    if (byte >= 'a' && byte <= 'f') {
        return 10U + static_cast<unsigned>(byte - 'a');
    }
    if (byte >= 'A' && byte <= 'F') {
        return 10U + static_cast<unsigned>(byte - 'A');
    }
    throw std::runtime_error("invalid RPC hexadecimal digit");
}

Amount decode_digits(std::string_view digits) {
    Amount value = 0;
    for (const char digit : digits) {
        value = (value << 4) | hex_digit(digit);
    }
    return value;
}

std::string rpc_string(const Json::Value& value) {
    if (!value.isString()) {
        throw std::runtime_error("RPC response requires a string");
    }
    return value.asString();
}

Amount parse_quantity(const Json::Value& json_value, std::size_t max_digits) {
    const std::string value = rpc_string(json_value);
    if (!value.starts_with("0x") || value.size() < 3 || value.size() > max_digits + 2 ||
        (value.size() > 3 && value[2] == '0')) {
        throw std::runtime_error("invalid RPC quantity");
    }
    return decode_digits(std::string_view(value).substr(2));
}

std::string encode_quantity(U number) {
    std::array<char, 16> digits{};
    const auto end = std::to_chars(digits.data(), digits.data() + digits.size(), number, 16).ptr;
    return "0x" + std::string(digits.data(), end);
}

std::string fixed_hex(std::string_view value, std::size_t digits) {
    if (!value.starts_with("0x") || value.size() != digits + 2) {
        throw std::runtime_error("invalid RPC data width");
    }
    std::string canonical = "0x";
    canonical.reserve(value.size());
    for (const char digit : value.substr(2)) {
        canonical.push_back("0123456789abcdef"[hex_digit(digit)]);
    }
    return canonical;
}

std::string_view abi_word(std::string_view word, std::size_t value_digits) {
    constexpr std::size_t word_digits = 64;
    const auto padding = word_digits - value_digits;
    if (word.size() != word_digits || word.substr(0, padding).find_first_not_of('0') != std::string_view::npos) {
        throw std::runtime_error("RPC ABI padding or value width is invalid");
    }
    return word.substr(padding);
}

std::string decode_address(const Json::Value& result) {
    const auto canonical = fixed_hex(rpc_string(result), 64);
    return "0x" + std::string(abi_word(std::string_view(canonical).substr(2), 40));
}

Update decode_reserves(const std::string& id, const Json::Value& result) {
    const auto canonical = fixed_hex(rpc_string(result), 192);
    const std::string_view data = std::string_view(canonical).substr(2);
    const auto reserve0 = decode_digits(abi_word(data.substr(0, 64), 28));
    const auto reserve1 = decode_digits(abi_word(data.substr(64, 64), 28));
    (void)abi_word(data.substr(128), 8);
    if (reserve0 == 0 || reserve1 == 0) {
        throw std::runtime_error("RPC pool reserves are empty");
    }
    return {id, reserve0, reserve1};
}

BlockHeader decode_header(const Json::Value& value) {
    if (!value.isObject()) {
        throw std::runtime_error("RPC block header is missing");
    }
    const auto timestamp = parse_quantity(value["timestamp"], 16);
    const auto gas_limit = static_cast<U>(parse_quantity(value["gasLimit"], 16));
    if (timestamp == 0 || timestamp > static_cast<Amount>(std::numeric_limits<I>::max() / 1000) || gas_limit == 0) {
        throw std::runtime_error("RPC block header has invalid timestamp or gas limit");
    }
    return {
        static_cast<U>(parse_quantity(value["number"], 16)),
        fixed_hex(rpc_string(value["hash"]), 64),
        fixed_hex(rpc_string(value["parentHash"]), 64),
        static_cast<I>(timestamp) * 1000,
        parse_quantity(value["baseFeePerGas"], 32),
        gas_limit,
    };
}

bool same_header(const BlockHeader& a, const BlockHeader& b) {
    return a.height == b.height && a.hash == b.hash && a.parent_hash == b.parent_hash &&
           a.timestamp_ms == b.timestamp_ms && a.base_fee == b.base_fee && a.gas_limit == b.gas_limit;
}

Json::Value request(U id, const char* method, Json::Value parameters) {
    Json::Value call(Json::objectValue);
    call["jsonrpc"] = "2.0";
    call["id"] = Json::UInt64(id);
    call["method"] = method;
    call["params"] = std::move(parameters);
    return call;
}

U envelope_id(const Json::Value& response) {
    if (!response.isObject() || !response["jsonrpc"].isString() || response["jsonrpc"].asString() != "2.0") {
        throw std::runtime_error("invalid JSON-RPC response envelope");
    }
    const auto& id = response["id"];
    if ((id.type() != Json::intValue && id.type() != Json::uintValue) || !id.isUInt64() || id.asUInt64() == 0) {
        throw std::runtime_error("invalid JSON-RPC response ID");
    }
    return id.asUInt64();
}

Json::Value take_result(Json::Value& response, const char* method) {
    if (response.isMember("error") || !response.isMember("result")) {
        throw std::runtime_error(std::string("JSON-RPC result unavailable for ") + method);
    }
    return std::move(response["result"]);
}

} // namespace

class RpcSource::Impl {
public:
    Impl(const std::string& endpoint, const LiveConfig& config)
        : http_(endpoint), chain_id_(config.chain_id), pools_(config.pools) {
        if (pools_.empty() || pools_.size() > max_rpc_pools || chain_id_ != 1) {
            throw std::invalid_argument("RPC source requires Ethereum mainnet and 1 to 64 pools");
        }
        for (auto& pool : pools_) {
            pool.address = fixed_hex(pool.address, 40);
            pool.token0 = fixed_hex(pool.token0, 40);
            pool.token1 = fixed_hex(pool.token1, 40);
        }
    }

    bool loopback_fixture() const { return http_.loopback_fixture(); }
    void require_chain_verification() noexcept { chain_verified_ = false; }

    BlockHeader latest(Clock::time_point deadline) {
        verify_chain(deadline);
        return read_header("latest", deadline);
    }

    BlockHeader header_at(U height, Clock::time_point deadline) {
        verify_chain(deadline);
        return read_header_at(height, deadline);
    }

    Snapshot snapshot(const BlockHeader& expected, Clock::time_point deadline) {
        const auto start = Clock::now();
        if (fixed_hex(expected.hash, 64) != expected.hash || fixed_hex(expected.parent_hash, 64) != expected.parent_hash ||
            expected.timestamp_ms <= 0 || expected.gas_limit == 0) {
            throw std::invalid_argument("invalid expected RPC block header");
        }
        verify_chain(deadline);
        return fetch_snapshot(expected, start, deadline);
    }

    std::optional<Snapshot> poll(Clock::time_point deadline) {
        const auto start = Clock::now();
        const auto head = latest(deadline);
        if (last_head_ && head.height == last_head_->height && head.hash == last_head_->hash) {
            if (!same_header(head, *last_head_)) {
                throw std::runtime_error("RPC returned inconsistent metadata for an unchanged block hash");
            }
            return std::nullopt;
        }
        auto result = fetch_snapshot(head, start, deadline);
        last_head_ = head;
        return result;
    }

private:
    void verify_chain(Clock::time_point deadline) {
        if (!chain_verified_) {
            if (parse_quantity(single("eth_chainId", Json::Value(Json::arrayValue), deadline), 16) != chain_id_) {
                throw std::runtime_error("RPC chain ID differs from market config");
            }
            chain_verified_ = true;
        }
    }

    Snapshot fetch_snapshot(const BlockHeader& expected, Clock::time_point start, Clock::time_point deadline) {
        auto updates = pool_state(expected.hash, deadline);
        if (!same_header(expected, read_header_at(expected.height, deadline))) {
            throw std::runtime_error("RPC canonical header changed during market snapshot");
        }
        const auto observed = now_ms();
        const auto elapsed = std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now() - start).count();
        return Snapshot{chain_id_, expected, std::move(updates), observed, elapsed};
    }

    U next_id() {
        if (last_id_ == std::numeric_limits<U>::max()) {
            throw std::runtime_error("JSON-RPC request ID exhausted");
        }
        return ++last_id_;
    }

    Json::Value single(const char* method, Json::Value parameters, Clock::time_point deadline) {
        const auto id = next_id();
        auto response = http_.post(request(id, method, std::move(parameters)), deadline);
        if (envelope_id(response) != id) {
            throw std::runtime_error("JSON-RPC response ID differs from request");
        }
        return take_result(response, method);
    }

    BlockHeader read_header(const std::string& block_tag, Clock::time_point deadline) {
        Json::Value parameters(Json::arrayValue);
        parameters.append(block_tag);
        parameters.append(false);
        return decode_header(single("eth_getBlockByNumber", std::move(parameters), deadline));
    }

    BlockHeader read_header_at(U height, Clock::time_point deadline) {
        auto header = read_header(encode_quantity(height), deadline);
        if (header.height != height) {
            throw std::runtime_error("RPC returned the wrong height for the numbered block request");
        }
        return header;
    }

    std::vector<Update> pool_state(const std::string& block_hash, Clock::time_point deadline) {
        Json::Value anchor(Json::objectValue);
        anchor["blockHash"] = block_hash;
        anchor["requireCanonical"] = true;
        Json::Value batch(Json::arrayValue);
        std::vector<U> ids;
        ids.reserve(pools_.size() * selectors.size());
        for (const auto& pool : pools_) {
            for (const auto* selector : selectors) {
                Json::Value call(Json::objectValue);
                call["to"] = pool.address;
                call["data"] = selector;
                Json::Value parameters(Json::arrayValue);
                parameters.append(std::move(call));
                parameters.append(anchor);
                const auto id = next_id();
                ids.push_back(id);
                batch.append(request(id, "eth_call", std::move(parameters)));
            }
        }

        auto responses = http_.post(batch, deadline);
        if (!responses.isArray() || responses.size() != ids.size()) {
            throw std::runtime_error("JSON-RPC returned an incomplete snapshot batch");
        }
        std::unordered_map<U, Json::Value> by_id;
        by_id.reserve(ids.size());
        for (auto& response : responses) {
            const auto id = envelope_id(response);
            if (id < ids.front() || id > ids.back() ||
                !by_id.emplace(id, take_result(response, "eth_call")).second) {
                throw std::runtime_error("JSON-RPC snapshot batch has unexpected or duplicate IDs");
            }
        }

        std::vector<Update> updates;
        updates.reserve(pools_.size());
        for (std::size_t i = 0; i < pools_.size(); ++i) {
            const auto& pool = pools_[i];
            const auto first = i * selectors.size();
            if (decode_address(by_id.at(ids[first])) != pool.token0 ||
                decode_address(by_id.at(ids[first + 1])) != pool.token1) {
                throw std::runtime_error("RPC pool token order differs from market config");
            }
            updates.push_back(decode_reserves(pool.address, by_id.at(ids[first + 2])));
        }
        return updates;
    }

    Http http_;
    U chain_id_;
    std::vector<PoolSpec> pools_;
    U last_id_ = 0;
    bool chain_verified_ = false;
    std::optional<BlockHeader> last_head_;
};

RpcSource::RpcSource(const std::string& endpoint, const LiveConfig& config)
    : impl_(std::make_unique<Impl>(endpoint, config)) {}

RpcSource::~RpcSource() = default;

bool RpcSource::loopback_fixture() const {
    return impl_->loopback_fixture();
}

void RpcSource::require_chain_verification() noexcept {
    impl_->require_chain_verification();
}

BlockHeader RpcSource::latest(Clock::time_point deadline) {
    return impl_->latest(deadline);
}

BlockHeader RpcSource::header_at(U height, Clock::time_point deadline) {
    return impl_->header_at(height, deadline);
}

Snapshot RpcSource::snapshot(const BlockHeader& expected, Clock::time_point deadline) {
    return impl_->snapshot(expected, deadline);
}

std::optional<Snapshot> RpcSource::poll(Clock::time_point deadline) {
    return impl_->poll(deadline);
}

} // namespace arb::live
