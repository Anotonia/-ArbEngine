#include "engine.hpp"
#include "json.hpp"
#include "rpc.hpp"
#include "shadow_capture.hpp"
#include "shadow_stress.hpp"

#include <array>
#include <cerrno>
#include <charconv>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <memory>
#include <span>
#include <unordered_set>

#include <fcntl.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>

namespace {

using namespace arb;
using namespace arb::live;

constexpr std::size_t max_config_bytes = 256 * 1024;
constexpr std::size_t max_stream_line_bytes = 1024 * 1024;

std::optional<std::string> input_line(std::istream& source) {
    std::string line;
    char byte;
    while (source.get(byte)) {
        if (byte == '\n') return line;
        if (line.size() == max_stream_line_bytes) throw std::runtime_error("stream line too large");
        line.push_back(byte);
    }
    if (source.bad() || !source.eof()) throw std::runtime_error("stream input failed");
    if (line.empty()) return std::nullopt;
    return line;
}

Json::Value read_config(const std::string& path) {
    std::ifstream input(path, std::ios::binary);
    if (!input) throw std::runtime_error("cannot open configuration");
    std::string bytes(max_config_bytes + 1, '\0');
    input.read(bytes.data(), bytes.size());
    if (input.bad() || !input.eof()) throw std::runtime_error("configuration exceeds size limit or read failed");
    bytes.resize(static_cast<std::size_t>(input.gcount()));
    auto config = json::parse(bytes);
    if (!config.isObject()) throw std::runtime_error("configuration must be a JSON object");
    return config;
}

const Json::Value& field(const Json::Value& object, const char* key) {
    if (!object.isObject() || !object.isMember(key)) {
        throw std::runtime_error(std::string("missing field ") + key);
    }
    return object[key];
}

std::string string_field(const Json::Value& object, const char* key) {
    const auto& value = field(object, key);
    if (!value.isString()) throw std::runtime_error(std::string("expected string in ") + key);
    return value.asString();
}

Amount raw_amount(const Json::Value& value) {
    if (value.isString()) return parse_amount(value.asString());
    if (value.type() == Json::uintValue || value.type() == Json::intValue) {
        if (value.isUInt64()) return value.asUInt64();
    }
    throw std::runtime_error("expected unsigned integer or decimal string");
}

Amount amount_field(const Json::Value& object, const char* key) {
    return raw_amount(field(object, key));
}

U unsigned_field(const Json::Value& object, const char* key) {
    const auto value = amount_field(object, key);
    if (value > std::numeric_limits<U>::max()) {
        throw std::runtime_error(std::string("integer exceeds uint64 in ") + key);
    }
    return static_cast<U>(value);
}

I signed_field(const Json::Value& object, const char* key) {
    const auto& value = field(object, key);
    if (value.type() == Json::stringValue) {
        const auto text = value.asString();
        I integer;
        const auto [end, error] = std::from_chars(text.data(), text.data() + text.size(), integer);
        if (error == std::errc{} && end == text.data() + text.size()) return integer;
    }
    if ((value.type() == Json::intValue || value.type() == Json::uintValue) && value.isInt64()) {
        return value.asInt64();
    }
    throw std::runtime_error(std::string("expected signed integer in ") + key);
}

const Json::Value& array_field(const Json::Value& object, const char* key) {
    const auto& value = field(object, key);
    if (!value.isArray()) throw std::runtime_error(std::string("expected array in ") + key);
    return value;
}

void allow_fields(const Json::Value& object, std::initializer_list<std::string_view> names) {
    if (!object.isObject()) throw std::runtime_error("expected an object in configuration");
    for (const auto& member : object.getMemberNames()) {
        if (std::find(names.begin(), names.end(), member) == names.end()) {
            throw std::runtime_error("unknown shadow configuration field");
        }
    }
}

std::string address_field(const Json::Value& object, const char* key) {
    auto address = string_field(object, key);
    if (address.size() != 42 || address.substr(0, 2) != "0x" ||
        address.find_first_not_of("0123456789abcdefABCDEF", 2) != std::string::npos) {
        throw std::runtime_error(std::string("invalid Ethereum address in ") + key);
    }
    for (auto& digit : address) {
        if (digit >= 'A' && digit <= 'F') digit = static_cast<char>(digit - 'A' + 'a');
    }
    if (address == "0x0000000000000000000000000000000000000000") {
        throw std::runtime_error("zero Ethereum address");
    }
    return address;
}

std::vector<Amount> input_sizes(const Json::Value& config) {
    std::vector<Amount> sizes;
    for (const auto& size : array_field(config, "Sizes")) sizes.push_back(raw_amount(size));
    return sizes;
}

unsigned config_hops(const Json::Value& config) {
    if (!config.isMember("MaxHops")) return 3;
    const auto hops = unsigned_field(config, "MaxHops");
    if (hops < 2 || hops > 4) throw std::runtime_error("MaxHops must be 2, 3 or 4");
    return static_cast<unsigned>(hops);
}

unsigned config_refinements(const Json::Value& config) {
    if (!config.isMember("SizeRefinements")) return 0;
    const auto count = unsigned_field(config, "SizeRefinements");
    if (count > max_size_refinements) throw std::runtime_error("invalid SizeRefinements");
    return static_cast<unsigned>(count);
}

bool config_reuse(const Json::Value& config) {
    if (!config.isMember("ReuseQuotes")) return false;
    const auto& reuse = config["ReuseQuotes"];
    if (!reuse.isBool()) throw std::runtime_error("expected boolean in ReuseQuotes");
    return reuse.asBool();
}

LiveConfig live_config(const std::string& config_path) {
    const auto config = read_config(config_path);
    allow_fields(config, {"ChainID", "Base", "Pools", "Sizes", "MinNet", "ExtraCost", "PriorityFee",
                          "GasUnits", "MaxAgeMS", "MaxRoutes", "MaxHops", "SizeRefinements", "ReuseQuotes"});
    const auto size_limit = unsigned_field(config, "MaxRoutes");
    if (size_limit < 1 || size_limit > 100000) throw std::runtime_error("invalid MaxRoutes");
    LiveConfig live{unsigned_field(config, "ChainID"), address_field(config, "Base"), {},
                    input_sizes(config), amount_field(config, "MinNet"), amount_field(config, "ExtraCost"),
                    amount_field(config, "PriorityFee"), unsigned_field(config, "GasUnits"),
                    signed_field(config, "MaxAgeMS"), static_cast<std::size_t>(size_limit), config_hops(config),
                    config_refinements(config), config_reuse(config)};
    if (live.chain_id != 1 || live.base != weth_mainnet || !live.min_net ||
        live.sizes.empty() || live.sizes.size() > 64 || !live.gas_units ||
        live.max_age_ms < 1 || live.max_age_ms > 300000 ||
        std::any_of(live.sizes.begin(), live.sizes.end(), [](Amount size) { return !size; })) {
        throw std::runtime_error("invalid Ethereum shadow configuration");
    }

    std::unordered_set<std::string> addresses;
    const auto& pools = array_field(config, "Pools");
    if (pools.size() < 2 || pools.size() > 64) throw std::runtime_error("shadow requires 2 to 64 pools");
    for (const auto& pool : pools) {
        allow_fields(pool, {"Address", "Token0", "Token1", "FeeBPS"});
        PoolSpec spec{address_field(pool, "Address"), address_field(pool, "Token0"),
                      address_field(pool, "Token1"), unsigned_field(pool, "FeeBPS")};
        if (spec.token0 >= spec.token1 || spec.fee_bps >= 10000 || !addresses.insert(spec.address).second) {
            throw std::runtime_error("invalid or duplicate V2 pool configuration");
        }
        live.pools.push_back(std::move(spec));
    }
    return live;
}

Config offline_config(const std::string& path) {
    const auto t = read_config(path);
    const auto cap = unsigned_field(t, "MaxRoutes");
    if (cap > std::numeric_limits<std::size_t>::max()) throw std::runtime_error("invalid MaxRoutes");
    Config config{string_field(t, "Base"), {}, input_sizes(t), amount_field(t, "FixedCost"),
                  amount_field(t, "MinNet"), signed_field(t, "MaxAgeMS"), static_cast<std::size_t>(cap),
                  config_hops(t), config_refinements(t), config_reuse(t)};
    for (const auto& pool : array_field(t, "Pools")) {
        config.pools.push_back({string_field(pool, "ID"), string_field(pool, "A"),
                                string_field(pool, "B"), amount_field(pool, "RA"),
                                amount_field(pool, "RB"), unsigned_field(pool, "FeeBPS")});
    }
    return config;
}

Event stream_event(std::string_view line) {
    const auto t = json::parse(line);
    const auto& reorg = field(t, "Reorg");
    const auto reorg_text = reorg.isString() ? reorg.asString() : "";
    if (!reorg.isBool() && reorg_text != "true" && reorg_text != "false") {
        throw std::runtime_error("expected boolean in Reorg");
    }
    Event event{unsigned_field(t, "Seq"), signed_field(t, "AsOfMS"),
                reorg.isBool() ? reorg.asBool() : reorg_text == "true", {}};
    for (const auto& update : array_field(t, "Updates")) {
        event.updates.push_back({string_field(update, "ID"), amount_field(update, "RA"), amount_field(update, "RB")});
    }
    return event;
}

void emit_offline(const Engine& engine, const Result& result) {
    Json::Value row(Json::objectValue);
    row["seq"] = Json::UInt64(result.seq);
    row["routes_evaluated"] = Json::UInt64(result.evaluated);
    row["positive_routes"] = Json::UInt64(result.positive);
    row["compute_ns"] = Json::Int64(result.ns);
    row["execution_enabled"] = false;
    if (result.best) {
        const auto& best = *result.best;
        const auto& route = engine.routes()[best.route];
        Json::Value entry(Json::objectValue);
        entry["strategy"] = route.n == 2 ? "two_pool" : route.n == 3 ? "triangle" : "four_hop";
        entry["pools"] = Json::Value(Json::arrayValue);
        for (unsigned index = 0; index < route.n; ++index) {
            entry["pools"].append(engine.pools()[route.legs[index].pool].id);
        }
        // Keep v0.3.0 numeric JSON for values representable as uint64.
        const auto raw = [](Amount amount) {
            return amount <= std::numeric_limits<U>::max()
                ? Json::Value(Json::UInt64(amount)) : Json::Value(to_decimal(amount));
        };
        entry["input_raw"] = raw(best.input);
        entry["output_raw"] = raw(best.output);
        entry["net_raw"] = raw(best.net);
        entry["executable"] = false;
        row["best_affected_route"] = std::move(entry);
    }
    std::cout << json::serialize(row) << '\n';
}

struct Options {
    std::string mode = "demo";
    std::string config;
    std::string rpc_url;
    std::string ws_url;
    std::string archive;
    std::string resume_archive;
    U tokens = 100;
    U events = 10000;
    U hops = 3;
    U blocks = 10;
    U poll_ms = 500;
    U timeout_ms = 120000;
    U max_backfill = 0;
    U rpc_retries = 0;
    StressOptions stress;
    std::vector<U> horizons{1, 2, 4};
    std::vector<U> slippages{50, 200};
    std::vector<U> latencies{0, 250, 15000};
};

U option_integer(std::string_view text, U minimum, U maximum) {
    const auto value = parse_amount(text);
    if (value < minimum || value > maximum) throw std::runtime_error("number outside option range");
    return static_cast<U>(value);
}

std::vector<U> option_numbers(std::string_view text, U minimum, U maximum) {
    std::vector<U> values;
    while (true) {
        const auto comma = text.find(',');
        const auto number = option_integer(text.substr(0, comma), minimum, maximum);
        if (values.size() == 64 || std::find(values.begin(), values.end(), number) != values.end()) {
            throw std::runtime_error("invalid or duplicate scenario value");
        }
        values.push_back(number);
        if (comma == std::string_view::npos) return values;
        text.remove_prefix(comma + 1);
    }
}

Options parse_options(std::span<char*> args) {
    Options options;
    std::unordered_set<std::string_view> seen;
    for (std::size_t i = 0; i < args.size(); ++i) {
        std::string_view key(args[i]);
        if (key == "--replay") key = "--archive";
        if (!seen.insert(key).second) throw std::runtime_error("duplicate option");
        if (++i == args.size()) throw std::runtime_error("missing option value");
        const std::string_view value(args[i]);
        if (key == "--mode") options.mode = value;
        else if (key == "--config") options.config = value;
        else if (key == "--rpc-url") options.rpc_url = value;
        else if (key == "--ws-url") options.ws_url = value;
        else if (key == "--archive") options.archive = value;
        else if (key == "--resume-archive") options.resume_archive = value;
        else if (key == "--tokens") options.tokens = option_integer(value, 1, 1000);
        else if (key == "--events") options.events = option_integer(value, 1, 1000000);
        else if (key == "--hops") options.hops = option_integer(value, 2, 4);
        else if (key == "--blocks") options.blocks = option_integer(value, 1, 10000);
        else if (key == "--poll-ms") options.poll_ms = option_integer(value, 10, 10000);
        else if (key == "--timeout-ms") options.timeout_ms = option_integer(value, 100, 86400000);
        else if (key == "--max-backfill") options.max_backfill = option_integer(value, 0, 32);
        else if (key == "--rpc-retries") options.rpc_retries = option_integer(value, 0, 10);
        else if (key == "--horizon-blocks") options.stress.horizon_blocks = static_cast<unsigned>(option_integer(value, 1, 16));
        else if (key == "--slippage-bps") options.stress.slippage_bps = static_cast<unsigned>(option_integer(value, 0, 10000));
        else if (key == "--decision-latency-ms") options.stress.decision_latency_ms = static_cast<I>(option_integer(value, 0, 300000));
        else if (key == "--horizons") options.horizons = option_numbers(value, 1, 16);
        else if (key == "--slippages") options.slippages = option_numbers(value, 0, 10000);
        else if (key == "--latencies") options.latencies = option_numbers(value, 0, 300000);
        else throw std::runtime_error("unknown argument");
    }
    const bool batch = options.mode == "stress-batch";
    const bool stress = options.mode == "stress" || batch;
    if (seen.contains("--resume-archive") &&
        (options.mode != "shadow" || seen.contains("--archive") || options.resume_archive.empty())) {
        throw std::runtime_error("--resume-archive requires shadow mode, a path and no --archive");
    }
    if ((options.mode == "shadow" || options.mode == "replay" || stress) &&
        (options.config.empty() || (options.archive.empty() && options.resume_archive.empty()))) {
        throw std::runtime_error("shadow, replay and stress require configuration and archive");
    }
    if (options.mode != "stress" && (seen.contains("--horizon-blocks") || seen.contains("--slippage-bps") ||
                                     seen.contains("--decision-latency-ms"))) {
        throw std::runtime_error("stress options require stress mode");
    }
    if (!batch && (seen.contains("--horizons") || seen.contains("--slippages") || seen.contains("--latencies"))) {
        throw std::runtime_error("scenario matrix options require stress-batch mode");
    }
    if (batch && options.horizons.size() * options.slippages.size() * options.latencies.size() > 64) {
        throw std::runtime_error("stress-batch permits up to 64 scenarios");
    }
    if (stress && seen.contains("--rpc-url")) {
        throw std::runtime_error("stress reads an archive and does not use an RPC endpoint");
    }
    if (options.mode != "shadow" && (seen.contains("--ws-url") || seen.contains("--max-backfill") ||
                                     seen.contains("--rpc-retries"))) {
        throw std::runtime_error("recovery options require shadow mode");
    }
    return options;
}

ssize_t read_at(int fd, char* data, std::size_t count, off_t offset) {
    ssize_t result;
    do {
        result = ::pread(fd, data, count, offset);
    } while (result < 0 && errno == EINTR);
    return result;
}

class ArchiveReadBuffer final : public std::streambuf {
public:
    ArchiveReadBuffer(int fd, off_t size) : fd_(fd), size_(size) {}

protected:
    int_type underflow() override {
        if (offset_ == size_) return traits_type::eof();
        const auto count = static_cast<std::size_t>(
            std::min<off_t>(static_cast<off_t>(buffer_.size()), size_ - offset_));
        const auto read = read_at(fd_, buffer_.data(), count, offset_);
        if (read <= 0) throw std::runtime_error("resume archive read failed or file changed");
        offset_ += read;
        setg(buffer_.data(), buffer_.data(), buffer_.data() + read);
        return traits_type::to_int_type(*gptr());
    }

private:
    int fd_;
    off_t size_;
    off_t offset_ = 0;
    std::array<char, 64 * 1024> buffer_;
};

class ArchiveBuffer final : public std::streambuf {
public:
    ArchiveBuffer(const std::string& path, bool resume) : file_(open_archive(path, resume)) {}

    U restore(ShadowSession& session, Clock::time_point deadline) {
        const int fd = ::fileno(file_.get());
        struct stat before{};
        if (::fstat(fd, &before) != 0) throw std::runtime_error("cannot inspect resume archive");
        if (!before.st_size) throw std::runtime_error("empty resume archive");
        char tail = '\0';
        if (read_at(fd, &tail, 1, before.st_size - 1) != 1 || tail != '\n') {
            throw std::runtime_error("resume archive has an incomplete final line");
        }
        ArchiveReadBuffer reader(fd, before.st_size);
        std::istream input(&reader);
        const auto restored = session.restore_archive(input, deadline);
        struct stat after{};
        if (::fstat(fd, &after) != 0 || after.st_size != before.st_size) {
            throw std::runtime_error("resume archive changed during validation");
        }
        return restored;
    }

    void finish() {
        if (std::fclose(file_.release()) != 0) throw std::runtime_error("cannot finalize archive");
    }

protected:
    std::streamsize xsputn(const char* data, std::streamsize size) override {
        return static_cast<std::streamsize>(std::fwrite(data, 1, static_cast<std::size_t>(size), file_.get()));
    }

    int_type overflow(int_type value) override {
        if (traits_type::eq_int_type(value, traits_type::eof())) return traits_type::not_eof(value);
        return std::fputc(traits_type::to_char_type(value), file_.get()) == EOF ? traits_type::eof() : value;
    }

    int sync() override { return std::fflush(file_.get()) == 0 ? 0 : -1; }

private:
    struct CloseFile {
        void operator()(std::FILE* file) const noexcept { std::fclose(file); }
    };
    using File = std::unique_ptr<std::FILE, CloseFile>;

    static File open_archive(const std::string& path, bool resume) {
        const int access = resume ? O_RDWR | O_NONBLOCK : O_WRONLY | O_CREAT | O_EXCL;
        const int fd = ::open(path.c_str(), access | O_APPEND | O_CLOEXEC | O_NOFOLLOW, 0600);
        if (fd < 0) {
            throw std::runtime_error(resume ? "cannot open existing resume archive" : "cannot exclusively create archive");
        }
        File file(::fdopen(fd, "ab"));
        if (!file) {
            ::close(fd);
            throw std::runtime_error("cannot initialize archive");
        }
        struct stat status{};
        if (::fstat(fd, &status) != 0 || !S_ISREG(status.st_mode)) {
            throw std::runtime_error("archive must be a regular file");
        }
        if (::flock(fd, LOCK_EX | LOCK_NB) != 0) throw std::runtime_error("cannot lock archive for writing");
        return file;
    }

    File file_;
};

void run_shadow(const Options& options) {
    const auto mode = options.mode == "shadow" ? ShadowMode::live : ShadowMode::replay;
    try {
        const auto config = live_config(options.config);
        if (mode == ShadowMode::replay) {
            std::ifstream input(options.archive, std::ios::binary);
            if (!input) throw std::runtime_error("cannot open replay archive");
            ShadowSession session(config, mode, std::cout);
            bool accepted = false;
            while (auto row = read_snapshot(input)) {
                accepted = session.ingest(std::move(row->snapshot), row->evidence) || accepted;
            }
            if (!accepted) throw std::runtime_error("empty replay archive");
            return;
        }

        const char* endpoint_env = std::getenv("ARBENGINE_RPC_URL");
        const std::string endpoint = options.rpc_url.empty() && endpoint_env ? endpoint_env : options.rpc_url;
        if (endpoint.empty()) throw std::runtime_error("RPC endpoint is required");
        RpcSource rpc(endpoint, config);
        const bool resume = !options.resume_archive.empty();
        ArchiveBuffer archive_buffer(resume ? options.resume_archive : options.archive, resume);
        std::ostream archive(&archive_buffer);
        const auto evidence_class = rpc.loopback_fixture() ? DataEvidence::loopback_fixture
                                                          : DataEvidence::endpoint_snapshot;
        ShadowSession session(config, mode, std::cout, &archive, evidence_class);
        const char* ws_env = std::getenv("ARBENGINE_WS_URL");
        const auto ws_endpoint = options.ws_url.empty() && ws_env ? std::string(ws_env) : options.ws_url;
        const auto deadline = Clock::now() + std::chrono::milliseconds(options.timeout_ms);
        const auto archived_blocks = resume ? archive_buffer.restore(session, deadline) : 0;
        capture_shadow(rpc, session, std::cout,
                       {options.blocks, std::chrono::milliseconds(options.poll_ms), deadline,
                        options.max_backfill, options.rpc_retries, config.max_age_ms, ws_endpoint},
                       archived_blocks);
        archive_buffer.finish();
    } catch (const std::exception& error) {
        write_shadow_failure(std::cout, mode, error.what());
        throw;
    }
}

void run_stress(const Options& options) {
    try {
        const auto config = live_config(options.config);
        std::ifstream input(options.archive, std::ios::binary);
        if (!input) throw std::runtime_error("cannot open stress archive");
        if (options.mode == "stress-batch") {
            std::vector<StressOptions> scenarios;
            for (const auto horizon : options.horizons) {
                for (const auto slippage : options.slippages) {
                    for (const auto latency : options.latencies) {
                        scenarios.push_back({static_cast<unsigned>(horizon), static_cast<unsigned>(slippage),
                                             static_cast<I>(latency)});
                    }
                }
            }
            run_shadow_stress_batch(config, input, std::cout, scenarios);
        } else {
            run_shadow_stress(config, input, std::cout, options.stress);
        }
    } catch (const std::exception& error) {
        write_shadow_failure(std::cout, ShadowMode::stress, error.what());
        throw;
    }
}

void benchmark(const Options& options) {
    Engine engine(fixture(static_cast<int>(options.tokens), static_cast<unsigned>(options.hops)));
    std::vector<I> latency;
    latency.reserve(options.events);
    std::size_t evaluations = 0;
    std::size_t positive = 0;
    const auto start = Clock::now();
    for (U index = 0; index < options.events; ++index) {
        const auto& pool = engine.pools()[index % engine.pools().size()];
        const auto observed = now_ms();
        const auto result = engine.apply({index + 1, observed, false,
                                         {{pool.id, pool.ra + index % 2, pool.rb}}}, observed);
        latency.push_back(result.ns);
        evaluations += result.evaluated;
        positive += result.positive;
    }
    const auto seconds = std::chrono::duration<double>(Clock::now() - start).count();
    std::sort(latency.begin(), latency.end());
    const auto percentile = [&](double p) {
        return latency[static_cast<std::size_t>((latency.size() - 1) * p)] / 1e6;
    };
    std::cout << std::setprecision(10)
              << "{\"mode\":\"synthetic_local_compute_only\",\"pools\":" << engine.pools().size()
              << ",\"registered_routes\":" << engine.routes().size()
              << ",\"events\":" << options.events << ",\"route_evaluations\":" << evaluations
              << ",\"positive_route_evaluations\":" << positive << ",\"p50_ms\":" << percentile(.5)
              << ",\"p95_ms\":" << percentile(.95) << ",\"p99_ms\":" << percentile(.99)
              << ",\"max_ms\":" << percentile(1) << ",\"events_per_second\":" << options.events / seconds
              << ",\"execution_enabled\":false}\n";
}

}  // namespace

int main(int argc, char** argv) {
    try {
        const auto options = parse_options({argv + 1, static_cast<std::size_t>(argc - 1)});
        if (options.mode == "shadow" || options.mode == "replay") {
            run_shadow(options);
        } else if (options.mode == "stress" || options.mode == "stress-batch") {
            run_stress(options);
        } else if (options.mode == "stream") {
            Engine engine(offline_config(options.config));
            while (const auto line = input_line(std::cin)) {
                emit_offline(engine, engine.apply(stream_event(*line), now_ms()));
            }
        } else if (options.mode == "demo") {
            Engine engine(fixture(3, static_cast<unsigned>(options.hops)));
            const auto time = now_ms();
            emit_offline(engine, engine.apply({1, time, false, {{"p0-a", 100000000, 100000000}}}, time));
        } else if (options.mode == "bench") {
            benchmark(options);
        } else {
            throw std::runtime_error("invalid mode");
        }
        return 0;
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
