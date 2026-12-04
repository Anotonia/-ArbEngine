#include "shadow_runtime.hpp"

#include "json.hpp"
#include "shadow_execution.hpp"

#include <algorithm>
#include <array>
#include <initializer_list>
#include <istream>
#include <limits>
#include <ostream>
#include <stdexcept>
#include <string>
#include <unordered_set>
#include <utility>
#include <vector>

namespace arb::live {
namespace {

constexpr std::size_t max_archive_line = 512 * 1024;

const char* mode_name(ShadowMode mode) {
    switch (mode) {
        case ShadowMode::live: return "live";
        case ShadowMode::replay: return "replay";
        case ShadowMode::stress: return "stress";
    }
    throw std::invalid_argument("invalid shadow mode");
}

DataEvidence parse_evidence(const Json::Value& value) {
    if (value.isString()) {
        const auto evidence = value.asString();
        if (evidence == "unclassified") return DataEvidence::unclassified;
        if (evidence == "loopback_fixture") return DataEvidence::loopback_fixture;
        if (evidence == "endpoint_snapshot") return DataEvidence::endpoint_snapshot;
    }
    throw std::runtime_error("invalid archive data evidence class");
}

bool lowercase_hex(std::string_view value, std::size_t bytes) {
    return value.size() == 2 + bytes * 2 && value.starts_with("0x") &&
           std::all_of(value.begin() + 2, value.end(), [](char ch) {
               return (ch >= '0' && ch <= '9') || (ch >= 'a' && ch <= 'f');
           });
}

bool nonzero_hash(std::string_view value) {
    return lowercase_hex(value, 32) && value.find_first_not_of('0', 2) != std::string_view::npos;
}

void emit_line(std::ostream& stream, const Json::Value& record) {
    stream << json::serialize(record) << '\n';
    stream.flush();
    if (!stream) throw std::runtime_error("shadow journal write failed");
}

void require_fields(const Json::Value& object, std::initializer_list<const char*> names) {
    if (!object.isObject() || object.size() != names.size()) {
        throw std::runtime_error("invalid archive object fields");
    }
    for (const char* name : names) {
        if (!object.isMember(name)) throw std::runtime_error("missing archive field");
    }
}

std::string required_string(const Json::Value& object, const char* field) {
    const auto& value = object[field];
    if (!value.isString()) throw std::runtime_error("expected archive string");
    return value.asString();
}

U required_uint(const Json::Value& object, const char* field) {
    const auto& value = object[field];
    if (value.type() != Json::uintValue && value.type() != Json::intValue) {
        throw std::runtime_error("expected archive integer");
    }
    if (!value.isUInt64()) throw std::runtime_error("invalid archive unsigned integer");
    return value.asUInt64();
}

I required_int(const Json::Value& object, const char* field) {
    const auto number = required_uint(object, field);
    if (number > static_cast<U>(std::numeric_limits<I>::max())) {
        throw std::runtime_error("archive integer out of range");
    }
    return static_cast<I>(number);
}

Amount required_amount(const Json::Value& object, const char* field) {
    const auto text = required_string(object, field);
    if (text.empty() || (text.size() > 1 && text.front() == '0')) {
        throw std::runtime_error("non-canonical archive amount");
    }
    return parse_amount(text);
}

Json::Value block_fields(const Snapshot& snapshot) {
    Json::Value result(Json::objectValue);
    result["chain_id"] = Json::UInt64(snapshot.chain_id);
    result["block_height"] = Json::UInt64(snapshot.block.height);
    result["block_hash"] = snapshot.block.hash;
    result["parent_hash"] = snapshot.block.parent_hash;
    result["block_timestamp_ms"] = Json::Int64(snapshot.block.timestamp_ms);
    result["base_fee_raw"] = to_decimal(snapshot.block.base_fee);
    result["gas_limit"] = Json::UInt64(snapshot.block.gas_limit);
    result["observed_ms"] = Json::Int64(snapshot.observed_ms);
    result["acquisition_ns"] = Json::Int64(snapshot.acquisition_ns);
    return result;
}

Json::Value archive_record(const Snapshot& snapshot, DataEvidence evidence) {
    auto result = block_fields(snapshot);
    result["record"] = "arb_snapshot";
    result["version"] = 1;
    result["data_evidence"] = std::string(evidence_label(evidence));
    Json::Value updates(Json::arrayValue);
    for (const auto& reserve : snapshot.updates) {
        Json::Value update(Json::objectValue);
        update["id"] = reserve.id;
        update["ra_raw"] = to_decimal(reserve.ra);
        update["rb_raw"] = to_decimal(reserve.rb);
        updates.append(std::move(update));
    }
    result["updates"] = std::move(updates);
    return result;
}

Json::Value candidate_record(const ShadowIntent& intent) {
    Json::Value result(Json::objectValue);
    result["input_raw"] = to_decimal(intent.input);
    result["output_raw"] = to_decimal(intent.output);
    result["gross_raw"] = to_decimal(intent.gross);
    result["net_raw"] = to_decimal(intent.model_net);
    result["executable"] = false;
    result["evm_simulated"] = false;
    result["realized_pnl"] = Json::Value();
    Json::Value legs(Json::arrayValue);
    for (const auto& leg : intent.legs) {
        Json::Value record(Json::objectValue);
        record["pool"] = leg.pool;
        record["token_in"] = leg.token_in;
        record["token_out"] = leg.token_out;
        record["input_raw"] = to_decimal(leg.input);
        record["output_raw"] = to_decimal(leg.output);
        legs.append(std::move(record));
    }
    result["legs"] = std::move(legs);
    return result;
}

Json::Value tick_record(const Snapshot& snapshot, DataEvidence evidence,
                        ShadowMode mode, CapturePath path, const Result& analysis, const ShadowDecision& decision) {
    auto result = block_fields(snapshot);
    result["record"] = "shadow_tick";
    result["mode"] = mode_name(mode);
    result["source"] = mode == ShadowMode::live ? "rpc" : "archive";
    switch (path) {
        case CapturePath::poll: result["capture_path"] = "poll"; break;
        case CapturePath::websocket_hint: result["capture_path"] = "websocket_hint"; break;
        case CapturePath::backfill: result["capture_path"] = "backfill"; break;
    }
    if (mode == ShadowMode::replay) result["capture_path"] = "archive";
    result["data_evidence"] = std::string(evidence_label(evidence));
    result["observation_age_ms"] = Json::Int64(snapshot.observed_ms - snapshot.block.timestamp_ms);
    result["core_ns"] = Json::Int64(analysis.ns);
    result["routes_evaluated"] = Json::UInt64(analysis.evaluated);
    result["positive_routes"] = Json::UInt64(analysis.positive);
    Json::Value quote_work(Json::objectValue);
    quote_work["grid_probes"] = Json::UInt64(analysis.quote_work.grid_probes);
    quote_work["refinement_probes"] = Json::UInt64(analysis.quote_work.refinement_probes);
    quote_work["leg_quotes"] = Json::UInt64(analysis.quote_work.leg_quotes);
    quote_work["cache_hits"] = Json::UInt64(analysis.quote_work.cache_hits);
    result["quote_work"] = std::move(quote_work);
    result["decision"] = std::string(rejection_name(decision.rejection));
    result["candidate"] = decision.intent ? candidate_record(*decision.intent) : Json::Value();
    result["execution_enabled"] = false;
    result["realized_pnl"] = Json::Value();
    if (decision.cost.rejection == ShadowRejection::none) {
        Json::Value cost(Json::objectValue);
        cost["next_base_fee_upper_raw"] = to_decimal(decision.cost.next_base_fee_upper);
        cost["max_fee_per_gas_raw"] = to_decimal(decision.cost.max_fee_per_gas);
        cost["modeled_gas_cost_raw"] = to_decimal(decision.cost.modeled_gas_cost);
        cost["total_cost_raw"] = to_decimal(decision.cost.total_cost);
        result["cost_model"] = std::move(cost);
    } else {
        result["cost_model"] = Json::Value();
    }
    return result;
}

bool equal_state(const Snapshot& left, const Snapshot& right) {
    return left.block.parent_hash == right.block.parent_hash &&
           left.block.timestamp_ms == right.block.timestamp_ms &&
           left.block.base_fee == right.block.base_fee && left.block.gas_limit == right.block.gas_limit &&
           std::equal(left.updates.begin(), left.updates.end(), right.updates.begin(), right.updates.end(),
                      [](const Update& a, const Update& b) {
                          return a.id == b.id && a.ra == b.ra && a.rb == b.rb;
                      });
}

}  // namespace

std::string_view evidence_label(DataEvidence evidence) {
    switch (evidence) {
        case DataEvidence::unclassified: return "unclassified";
        case DataEvidence::loopback_fixture: return "loopback_fixture";
        case DataEvidence::endpoint_snapshot: return "endpoint_snapshot";
    }
    throw std::invalid_argument("invalid data evidence class");
}

ShadowSession::ShadowSession(const LiveConfig& config, ShadowMode mode, std::ostream& evidence,
                             std::ostream* archive, DataEvidence data_evidence)
    : config_(config), mode_(mode), evidence_(evidence), archive_(archive),
      data_evidence_(data_evidence) {
    if ((mode_ != ShadowMode::live && archive_) || (archive_ && archive_ == &evidence_)) {
        throw std::invalid_argument("invalid shadow streams");
    }
    if (config_.chain_id == 0 || config_.pools.empty() || config_.max_age_ms <= 0) {
        throw std::invalid_argument("invalid shadow market configuration");
    }
    for (std::size_t i = 0; i < config_.pools.size(); ++i) {
        const auto& pool = config_.pools[i];
        if (!lowercase_hex(pool.address, 20) || !pool_indices_.emplace(pool.address, i).second) {
            throw std::invalid_argument("invalid or duplicate shadow pool address");
        }
    }
}

void ShadowSession::validate_and_order(Snapshot& snapshot, bool check_live_age) const {
    const auto& block = snapshot.block;
    if (snapshot.chain_id != config_.chain_id) throw std::runtime_error("unexpected shadow chain ID");
    if (block.height == 0 || !nonzero_hash(block.hash) || !nonzero_hash(block.parent_hash) ||
        block.hash == block.parent_hash || block.timestamp_ms <= 0 || block.gas_limit == 0) {
        throw std::runtime_error("malformed shadow block header");
    }
    if (snapshot.acquisition_ns < 0 || snapshot.observed_ms < block.timestamp_ms ||
        snapshot.observed_ms - block.timestamp_ms > config_.max_age_ms) {
        throw std::runtime_error("stale or future shadow block");
    }
    if (check_live_age) {
        const auto now = now_ms();
        if (now < snapshot.observed_ms || now - block.timestamp_ms > config_.max_age_ms) {
            throw std::runtime_error("stale or future live shadow observation");
        }
    }
    if (snapshot.updates.size() != config_.pools.size()) {
        throw std::runtime_error("incomplete shadow pool snapshot");
    }
    std::vector<Update> ordered(snapshot.updates.size());
    for (auto& update : snapshot.updates) {
        const auto pool = pool_indices_.find(update.id);
        if (pool == pool_indices_.end() || !ordered[pool->second].id.empty() ||
            update.ra == 0 || update.rb == 0 ||
            update.ra > max_pool_reserve || update.rb > max_pool_reserve) {
            throw std::runtime_error("invalid, duplicate or unconfigured shadow pool reserve");
        }
        ordered[pool->second] = std::move(update);
    }
    snapshot.updates = std::move(ordered);
}

bool ShadowSession::check_continuity(const Snapshot& snapshot, bool allow_duplicate) const {
    if (!previous_) return true;
    const auto& previous = *previous_;
    const auto& block = snapshot.block;
    if (block.height == previous.block.height && block.hash == previous.block.hash) {
        if (!equal_state(snapshot, previous)) throw std::runtime_error("conflicting duplicate shadow snapshot");
        if (!allow_duplicate) throw std::runtime_error("duplicate shadow archive block");
        return false;
    }
    if (block.height <= previous.block.height || block.hash == previous.block.hash) {
        throw std::runtime_error("shadow chain reorg");
    }
    if (block.height - previous.block.height != 1) throw std::runtime_error("shadow chain height gap");
    if (block.parent_hash != previous.block.hash) throw std::runtime_error("shadow chain reorg: parent mismatch");
    if (block.timestamp_ms <= previous.block.timestamp_ms || snapshot.observed_ms < previous.observed_ms) {
        throw std::runtime_error("shadow clock regression");
    }
    return true;
}

void ShadowSession::seed_engine(const Snapshot& snapshot) {
    Config engine_config{config_.base, {}, config_.sizes, 0, config_.min_net, config_.max_age_ms,
                         config_.max_routes, config_.max_hops, config_.size_refinements, config_.reuse_quotes};
    engine_config.pools.reserve(config_.pools.size());
    for (std::size_t i = 0; i < config_.pools.size(); ++i) {
        const auto& pool = config_.pools[i];
        const auto& reserve = snapshot.updates[i];
        engine_config.pools.push_back({pool.address, pool.token0, pool.token1,
                                       reserve.ra, reserve.rb, pool.fee_bps});
    }
    engine_.emplace(std::move(engine_config));
}

U ShadowSession::restore_archive(std::istream& archive, Clock::time_point deadline) {
    if (mode_ != ShadowMode::live || halted_ || previous_) {
        throw std::logic_error("archive restore requires a fresh live session");
    }
    try {
        U count = 0;
        std::unordered_set<std::string> hashes;
        for (;;) {
            if (Clock::now() >= deadline) throw std::runtime_error("shadow deadline reached during archive validation");
            auto row = read_snapshot(archive);
            if (!row) break;
            if (row->evidence != data_evidence_) {
                throw std::runtime_error("resume archive evidence class differs from RPC source");
            }
            auto& snapshot = row->snapshot;
            validate_and_order(snapshot, false);
            check_continuity(snapshot, false);
            if (!hashes.insert(snapshot.block.hash).second) {
                throw std::runtime_error("duplicate hash in resume archive");
            }
            previous_ = std::move(snapshot);
            ++count;
        }
        if (!count) throw std::runtime_error("empty resume archive");
        if (previous_->observed_ms > now_ms()) throw std::runtime_error("future resume archive observation");
        return count;
    } catch (...) {
        halted_ = true;
        throw;
    }
}

bool ShadowSession::ingest(Snapshot snapshot, std::optional<DataEvidence> archived_evidence,
                           CapturePath capture_path, ShadowDecision* decision_out, QuoteWork* work_out) {
    if (halted_) throw std::runtime_error("shadow session halted; restart from a fresh snapshot");
    try {
        if (mode_ == ShadowMode::live && archived_evidence) {
            throw std::runtime_error("archived evidence supplied to live shadow session");
        }
        const auto effective_evidence = archived_evidence.value_or(data_evidence_);
        if (previous_ && effective_evidence != data_evidence_) {
            throw std::runtime_error("shadow archive evidence class changed");
        }
        const bool live = mode_ == ShadowMode::live;
        validate_and_order(snapshot, live);
        if (!check_continuity(snapshot, live)) return false;

        const auto cost = estimate_shadow_cost(config_, snapshot);
        Result analysis{};
        ShadowDecision decision{cost.rejection, cost, std::nullopt};
        if (cost.rejection == ShadowRejection::none) {
            if (!engine_) seed_engine(snapshot);
            analysis = engine_->apply({engine_sequence_ + 1, snapshot.block.timestamp_ms, false, snapshot.updates},
                                      snapshot.observed_ms, cost.total_cost);
            ++engine_sequence_;
            decision = make_shadow_decision(config_, snapshot, *engine_, analysis);
            if (decision.rejection != ShadowRejection::none &&
                decision.rejection != ShadowRejection::no_candidate) {
                throw std::runtime_error(std::string(rejection_name(decision.rejection)));
            }
        } else {
            // Keep a valid archived block available as a stress target when the local
            // gas budget cannot fit in it. The block cannot originate a candidate.
            const bool stress_target = mode_ == ShadowMode::stress &&
                                       cost.rejection == ShadowRejection::invalid_gas_policy;
            if (!stress_target && cost.rejection != ShadowRejection::unsupported_chain_or_base) {
                throw std::runtime_error(std::string(rejection_name(cost.rejection)));
            }
        }

        if (archive_) emit_line(*archive_, archive_record(snapshot, effective_evidence));
        if (mode_ != ShadowMode::stress) {
            emit_line(evidence_, tick_record(snapshot, effective_evidence, mode_, capture_path, analysis, decision));
        }
        if (decision_out) *decision_out = std::move(decision);
        if (work_out) *work_out = analysis.quote_work;
        data_evidence_ = effective_evidence;
        previous_ = std::move(snapshot);
        return true;
    } catch (...) {
        halted_ = true;
        throw;
    }
}

std::optional<ArchivedSnapshot> read_snapshot(std::istream& archive) {
    std::array<char, max_archive_line + 1> buffer;
    archive.getline(buffer.data(), static_cast<std::streamsize>(buffer.size()));
    const auto extracted = archive.gcount();
    if (archive.bad()) throw std::runtime_error("shadow archive read failed");
    if (archive.eof() && extracted == 0) return std::nullopt;
    if (archive.fail()) throw std::runtime_error("shadow archive line too long or unreadable");
    const auto count = static_cast<std::size_t>(extracted - (archive.eof() ? 0 : 1));
    auto record = json::parse(std::string_view(buffer.data(), count));
    require_fields(record, {"record", "version", "data_evidence", "chain_id", "block_height",
                            "block_hash", "parent_hash", "block_timestamp_ms", "base_fee_raw",
                            "gas_limit", "observed_ms", "acquisition_ns", "updates"});
    if (required_string(record, "record") != "arb_snapshot" || required_uint(record, "version") != 1 ||
        !record["updates"].isArray()) {
        throw std::runtime_error("invalid shadow archive schema");
    }
    BlockHeader block{required_uint(record, "block_height"), required_string(record, "block_hash"),
                      required_string(record, "parent_hash"), required_int(record, "block_timestamp_ms"),
                      required_amount(record, "base_fee_raw"), required_uint(record, "gas_limit")};
    Snapshot snapshot{required_uint(record, "chain_id"), std::move(block), {},
                      required_int(record, "observed_ms"), required_int(record, "acquisition_ns")};
    snapshot.updates.reserve(record["updates"].size());
    for (const auto& row : record["updates"]) {
        require_fields(row, {"id", "ra_raw", "rb_raw"});
        snapshot.updates.push_back({required_string(row, "id"), required_amount(row, "ra_raw"),
                                    required_amount(row, "rb_raw")});
    }
    return ArchivedSnapshot{std::move(snapshot), parse_evidence(record["data_evidence"])};
}

void write_shadow_failure(std::ostream& evidence, ShadowMode mode, std::string_view reason) {
    Json::Value record(Json::objectValue);
    record["record"] = "shadow_failure";
    record["mode"] = mode_name(mode);
    record["reason"] = std::string(reason);
    record["execution_enabled"] = false;
    record["realized_pnl"] = Json::Value();
    emit_line(evidence, record);
}

}  // namespace arb::live
