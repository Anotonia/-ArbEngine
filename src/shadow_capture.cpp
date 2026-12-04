#include "shadow_capture.hpp"

#include "json.hpp"
#include "rpc.hpp"
#include "ws_heads.hpp"

#include <algorithm>
#include <memory>
#include <ostream>
#include <stdexcept>
#include <thread>
#include <unordered_set>
#include <vector>

namespace arb::live {
namespace {

using Ms = std::chrono::milliseconds;

void check_deadline(Clock::time_point deadline) {
    if (Clock::now() >= deadline) throw std::runtime_error("shadow deadline reached");
}

void emit_feed(std::ostream& out, const char* event, Json::Value fields = Json::Value(Json::objectValue)) {
    fields["record"] = "shadow_feed";
    fields["event"] = event;
    fields["observed_ms"] = Json::Int64(now_ms());
    fields["execution_enabled"] = false;
    fields["realized_pnl"] = Json::Value();
    out << json::serialize(fields) << '\n';
    out.flush();
    if (!out) throw std::runtime_error("shadow feed journal write failed");
}

bool same_header(const BlockHeader& a, const BlockHeader& b) {
    return a.height == b.height && a.hash == b.hash && a.parent_hash == b.parent_hash &&
           a.timestamp_ms == b.timestamp_ms && a.base_fee == b.base_fee && a.gas_limit == b.gas_limit;
}

void verify_archive_anchor(RpcSource& source, const Snapshot& anchor, Clock::time_point deadline) {
    const auto header = source.header_at(anchor.block.height, deadline);
    if (!same_header(anchor.block, header)) throw std::runtime_error("resume archive canonical anchor changed");
    const auto verified = source.snapshot(header, deadline);
    if (verified.chain_id != anchor.chain_id ||
        !std::equal(verified.updates.begin(), verified.updates.end(), anchor.updates.begin(), anchor.updates.end(),
                    [](const Update& a, const Update& b) {
                        return a.id == b.id && a.ra == b.ra && a.rb == b.rb;
                    })) {
        throw std::runtime_error("resume archive pool reserves differ from canonical anchor");
    }
}

void validate_link(const BlockHeader& a, const BlockHeader& b) {
    if (b.height <= a.height || b.height - a.height != 1 || b.parent_hash != a.hash || b.hash == a.hash) {
        throw std::runtime_error("shadow chain reorg: parent mismatch");
    }
    if (b.timestamp_ms <= a.timestamp_ms) throw std::runtime_error("shadow chain clock regression");
}

bool zero_hash(const std::string& value) {
    return value.find_first_not_of('0', 2) == std::string::npos;
}

void validate_header(const BlockHeader& block, I now, I maximum_age) {
    if (block.height == 0 || block.hash == block.parent_hash || zero_hash(block.hash) || zero_hash(block.parent_hash)) {
        throw std::runtime_error("malformed shadow block header");
    }
    if (block.timestamp_ms <= 0 || block.timestamp_ms > now || now - block.timestamp_ms > maximum_age) {
        throw std::runtime_error("stale or future shadow block");
    }
}

void preflight_snapshot(const Snapshot& snapshot, I now, I maximum_age) {
    validate_header(snapshot.block, now, maximum_age);
    if (snapshot.observed_ms < snapshot.block.timestamp_ms || snapshot.observed_ms > now) {
        throw std::runtime_error("stale or future shadow observation");
    }
}

struct Pending {
    U missing = 0;
    U tip = 0;
    std::vector<Snapshot> snapshots;
};

Pending collect(RpcSource& source, const std::optional<BlockHeader>& previous,
                U remaining, const CaptureOptions& options) {
    const auto started = Clock::now();
    const auto tip = source.latest(options.deadline);
    Pending pending;
    pending.tip = tip.height;
    if (previous) {
        if (tip.height == previous->height && tip.hash == previous->hash) {
            if (!same_header(tip, *previous)) {
                throw std::runtime_error("RPC returned inconsistent metadata for an unchanged block hash");
            }
            return pending;
        }
        if (tip.height <= previous->height || tip.hash == previous->hash) {
            throw std::runtime_error("shadow chain reorg");
        }
        pending.missing = tip.height - previous->height - 1;
        if (pending.missing > options.max_backfill) throw std::runtime_error("shadow chain height gap exceeds backfill limit");
    }

    validate_header(tip, now_ms(), options.max_age_ms);
    std::vector<BlockHeader> headers;
    headers.reserve(pending.missing + 1);
    std::unordered_set<std::string> hashes;
    if (previous) {
        hashes.insert(previous->hash);
        for (U height = previous->height + 1; height < tip.height; ++height) {
            auto header = source.header_at(height, options.deadline);
            validate_header(header, now_ms(), options.max_age_ms);
            validate_link(headers.empty() ? *previous : headers.back(), header);
            if (!hashes.insert(header.hash).second) throw std::runtime_error("duplicate hash in shadow chain range");
            headers.push_back(std::move(header));
        }
        validate_link(headers.empty() ? *previous : headers.back(), tip);
        if (!hashes.insert(tip.hash).second) throw std::runtime_error("duplicate hash in shadow chain range");
    }
    headers.push_back(tip);

    // Check ancestry through the tip even when the requested block count ends in the recovered range.
    const std::size_t selection = static_cast<std::size_t>(std::min<U>(remaining, headers.size()));
    pending.snapshots.reserve(selection);
    for (std::size_t i = 0; i < selection; ++i) {
        pending.snapshots.push_back(source.snapshot(headers[i], options.deadline));
    }
    if (pending.missing && !same_header(tip, source.header_at(tip.height, options.deadline))) {
        throw std::runtime_error("RPC canonical tip changed during backfill");
    }

    check_deadline(options.deadline);
    const auto now = now_ms();
    for (const auto& snapshot : pending.snapshots) preflight_snapshot(snapshot, now, options.max_age_ms);
    // Keep the baseline timing scope for single-block capture. In a recovery batch each row
    // retains its individual acquisition time and the feed event carries the aggregate.
    if (!pending.missing) {
        pending.snapshots.front().acquisition_ns =
            std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now() - started).count();
    }
    return pending;
}

class HeadWakeup {
public:
    HeadWakeup(const CaptureOptions& options, std::ostream& evidence)
        : options_(options), evidence_(evidence) {
        if (!options.ws_endpoint.empty()) client_ = std::make_unique<WsHeads>(options.ws_endpoint);
    }

    bool wait() {
        const auto until = std::min(options_.deadline, Clock::now() + options_.poll_interval);
        if (options_.ws_endpoint.empty() || Clock::now() < reconnect_after_) {
            std::this_thread::sleep_until(until);
            return false;
        }
        bool hinted = false;
        try {
            if (!client_) client_ = std::make_unique<WsHeads>(options_.ws_endpoint);
            hinted = client_->next(until);
        } catch (const std::runtime_error& error) {
            client_.reset();
            if (!recovering_) {
                Json::Value details(Json::objectValue);
                details["reason"] = error.what();
                emit_feed(evidence_, "ws_fallback", std::move(details));
            }
            recovering_ = true;
            const auto backoff = std::clamp(options_.poll_interval, Ms{100}, Ms{2000});
            reconnect_after_ = Clock::now() + backoff;
            return false;
        }
        if (hinted && recovering_) {
            emit_feed(evidence_, "ws_reconnected");
            recovering_ = false;
        }
        return hinted;
    }

private:
    const CaptureOptions& options_;
    std::ostream& evidence_;
    std::unique_ptr<WsHeads> client_;
    Clock::time_point reconnect_after_ = Clock::time_point::min();
    bool recovering_ = false;
};

}  // namespace

void capture_shadow(RpcSource& source, ShadowSession& session, std::ostream& evidence,
                    const CaptureOptions& options, U archived_blocks) {
    if (!options.blocks || options.poll_interval < Ms{10} || options.max_backfill > 32 ||
        options.rpc_retries > 10 || options.max_age_ms <= 0) {
        throw std::invalid_argument("invalid shadow capture options");
    }
    HeadWakeup wakeup(options, evidence);
    std::optional<BlockHeader> previous;
    if (archived_blocks) previous = session.last_snapshot().block;
    bool verify_anchor = archived_blocks != 0;
    U accepted = 0;
    U consecutive_failures = 0;
    bool hinted = false;
    while (accepted < options.blocks) {
        check_deadline(options.deadline);
        const auto started = Clock::now();
        Pending pending;
        try {
            if (verify_anchor) {
                verify_archive_anchor(source, session.last_snapshot(), options.deadline);
                check_deadline(options.deadline);
                Json::Value details(Json::objectValue);
                details["existing_blocks"] = Json::UInt64(archived_blocks);
                details["last_height"] = Json::UInt64(previous->height);
                details["last_hash"] = previous->hash;
                emit_feed(evidence, "archive_resumed", std::move(details));
                verify_anchor = false;
                consecutive_failures = 0;
            }
            pending = collect(source, previous, options.blocks - accepted, options);
        } catch (const RpcRetryable& error) {
            if (consecutive_failures >= options.rpc_retries) throw;
            check_deadline(options.deadline);
            source.require_chain_verification();
            ++consecutive_failures;
            Json::Value retry(Json::objectValue);
            retry["attempt"] = Json::UInt64(consecutive_failures);
            retry["reason"] = error.what();
            emit_feed(evidence, "rpc_retry", std::move(retry));
            const auto multiplier = U{1} << std::min<U>(consecutive_failures - 1, 7);
            const auto backoff = std::min(Ms{2000}, options.poll_interval * static_cast<I>(multiplier));
            std::this_thread::sleep_until(std::min(options.deadline, Clock::now() + backoff));
            hinted = false;
            continue;
        }
        consecutive_failures = 0;
        if (pending.missing) {
            Json::Value details(Json::objectValue);
            details["missing_blocks"] = Json::UInt64(pending.missing);
            details["first_height"] = Json::UInt64(pending.snapshots.front().block.height);
            details["tip_height"] = Json::UInt64(pending.tip);
            details["recovery_ns"] = Json::Int64(
                std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now() - started).count());
            emit_feed(evidence, "backfill", std::move(details));
        }
        for (auto& snapshot : pending.snapshots) {
            const auto path = snapshot.block.height < pending.tip ? CapturePath::backfill
                              : hinted ? CapturePath::websocket_hint : CapturePath::poll;
            auto next = snapshot.block;
            if (session.ingest(std::move(snapshot), std::nullopt, path)) {
                ++accepted;
                previous = std::move(next);
            }
        }
        if (accepted < options.blocks) hinted = wakeup.wait();
    }
}

}  // namespace arb::live
