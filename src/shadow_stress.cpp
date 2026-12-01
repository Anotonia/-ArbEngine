#include "shadow_stress.hpp"

#include "json.hpp"
#include "shadow_runtime.hpp"
#include "survival.hpp"

#include <array>
#include <deque>
#include <istream>
#include <ostream>
#include <stdexcept>
#include <utility>
#include <vector>

namespace arb::live {
namespace {

constexpr std::array statuses{
    "survives", "slippage_rejected", "below_min_net", "fee_cap_exceeded",
    "too_late", "gas_limit_exceeded", "censored_end",
};

void emit(std::ostream& out, const Json::Value& row) {
    out << json::serialize(row) << '\n';
    if (!out) throw std::runtime_error("shadow stress journal write failed");
}

Json::Value common_fields(DataEvidence evidence) {
    Json::Value row(Json::objectValue);
    row["data_evidence"] = std::string(evidence_label(evidence));
    row["evidence_scope"] = "end_of_target_block_shadow";
    row["execution_enabled"] = false;
    row["realized_pnl"] = Json::Value();
    return row;
}

std::string signed_net(Amount output, Amount input, Amount cost) {
    if (cost > max_amount - input) throw std::runtime_error("stress target cost plus input overflow");
    const auto basis = input + cost;
    return output >= basis ? to_decimal(output - basis) : "-" + to_decimal(basis - output);
}

Json::Value amount_json(const std::optional<Amount>& amount) {
    return amount ? Json::Value(to_decimal(*amount)) : Json::Value();
}

struct Pending {
    FrozenQuote frozen;
    bool starts_reserve_episode;
};

class StressStudy {
public:
    StressStudy(const LiveConfig& config, const StressOptions& options, std::ostream& output)
        : config_(config), options_(options), output_(output) {
        for (const char* status : statuses) {
            counts_[status] = Json::UInt64(0);
            episode_counts_[status] = Json::UInt64(0);
        }
    }

    void observe(const Snapshot& snapshot, const ShadowDecision& decision, DataEvidence evidence) {
        evidence_ = evidence;
        ++blocks_;
        if (!pending_.empty()) {
            const auto elapsed = snapshot.block.height - pending_.front().frozen.intent.height;
            if (elapsed > options_.horizon_blocks) throw std::logic_error("missed stress target block");
            if (elapsed == options_.horizon_blocks) {
                record(pending_.front(), &snapshot);
                pending_.pop_front();
                ++assessed_;
            }
        }

        bool starts_episode = previous_reserves_.empty();
        if (starts_episode) previous_reserves_.resize(snapshot.updates.size());
        for (std::size_t i = 0; i < snapshot.updates.size(); ++i) {
            const auto& update = snapshot.updates[i];
            const auto current = std::pair{update.ra, update.rb};
            starts_episode = starts_episode || current != previous_reserves_[i];
            previous_reserves_[i] = current;
        }
        if (decision.intent) {
            pending_.push_back({freeze_quote(snapshot, decision, options_.slippage_bps), starts_episode});
            ++candidate_blocks_;
        }
    }

    void finish() {
        if (!blocks_) throw std::runtime_error("empty stress archive");
        for (const auto& pending : pending_) record(pending, nullptr);
        auto summary = common_fields(evidence_);
        summary["record"] = "shadow_stress_summary";
        summary["blocks"] = Json::UInt64(blocks_);
        summary["candidate_blocks"] = Json::UInt64(candidate_blocks_);
        summary["assessed"] = Json::UInt64(assessed_);
        summary["counts"] = counts_;
        summary["episode_counts"] = episode_counts_;
        summary["horizon_blocks"] = options_.horizon_blocks;
        summary["slippage_bps"] = options_.slippage_bps;
        summary["decision_latency_ms"] = Json::Int64(options_.decision_latency_ms);
        emit(output_, summary);
        output_.flush();
        if (!output_) throw std::runtime_error("shadow stress journal flush failed");
    }

private:
    void record(const Pending& pending, const Snapshot* target) {
        const auto& frozen = pending.frozen;
        const auto& intent = frozen.intent;
        auto row = common_fields(evidence_);
        row["record"] = "shadow_stress_tick";
        row["origin_height"] = Json::UInt64(intent.height);
        row["origin_hash"] = intent.block_hash;
        row["origin_observed_ms"] = Json::Int64(frozen.observed_ms);
        row["origin_net_raw"] = to_decimal(intent.model_net);
        row["input_raw"] = to_decimal(intent.input);
        row["quoted_output_raw"] = to_decimal(intent.output);
        row["frozen_min_out_raw"] = to_decimal(frozen.min_output);
        row["frozen_max_fee_per_gas_raw"] = to_decimal(frozen.max_fee_per_gas);
        row["starts_reserve_episode"] = pending.starts_reserve_episode;

        Json::Value path(Json::arrayValue);
        for (const auto& leg : intent.legs) {
            Json::Value item(Json::objectValue);
            item["pool"] = leg.pool;
            item["token_in"] = leg.token_in;
            item["token_out"] = leg.token_out;
            path.append(std::move(item));
        }
        row["path"] = std::move(path);

        std::string decision = "censored_end";
        row["target_height"] = Json::Value();
        row["target_hash"] = Json::Value();
        row["target_timestamp_ms"] = Json::Value();
        row["time_budget_ms"] = Json::Value();
        row["target_output_raw"] = Json::Value();
        row["target_cost_raw"] = Json::Value();
        row["target_fee_per_gas_raw"] = Json::Value();
        row["target_net_raw"] = Json::Value();
        row["reprice_ns"] = Json::Value();
        if (target) {
            const auto begin = Clock::now();
            const auto observation = assess_quote(config_, frozen, *target, options_.decision_latency_ms);
            row["reprice_ns"] = Json::Int64(
                std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now() - begin).count());
            decision = survival_status_name(observation.status);
            row["target_height"] = Json::UInt64(target->block.height);
            row["target_hash"] = target->block.hash;
            row["target_timestamp_ms"] = Json::Int64(target->block.timestamp_ms);
            row["time_budget_ms"] = Json::Int64(observation.time_budget_ms);
            row["target_output_raw"] = amount_json(observation.output);
            row["target_cost_raw"] = amount_json(observation.gas_cost);
            row["target_fee_per_gas_raw"] = amount_json(observation.effective_fee_per_gas);
            if (observation.output && observation.gas_cost) {
                row["target_net_raw"] = signed_net(*observation.output, intent.input, *observation.gas_cost);
            }
        }
        row["decision"] = decision;
        counts_[decision] = Json::UInt64(counts_[decision].asUInt64() + 1);
        if (pending.starts_reserve_episode) {
            episode_counts_[decision] = Json::UInt64(episode_counts_[decision].asUInt64() + 1);
        }
        emit(output_, row);
    }

    const LiveConfig& config_;
    StressOptions options_;
    std::ostream& output_;
    DataEvidence evidence_ = DataEvidence::unclassified;
    std::deque<Pending> pending_;
    std::vector<std::pair<Amount, Amount>> previous_reserves_;
    U blocks_ = 0;
    U candidate_blocks_ = 0;
    U assessed_ = 0;
    Json::Value counts_{Json::objectValue};
    Json::Value episode_counts_{Json::objectValue};
};

}  // namespace

void run_shadow_stress(const LiveConfig& config, std::istream& archive, std::ostream& evidence,
                       const StressOptions& options) {
    if (!options.horizon_blocks || options.horizon_blocks > 16 || options.slippage_bps > 10000 ||
        options.decision_latency_ms < 0 || options.decision_latency_ms > 300000) {
        throw std::invalid_argument("invalid stress study options");
    }
    ShadowSession session(config, ShadowMode::stress, evidence);
    StressStudy study(config, options, evidence);
    while (auto row = read_snapshot(archive)) {
        ShadowDecision decision{};
        if (!session.ingest(std::move(row->snapshot), row->evidence, CapturePath::poll, &decision)) {
            throw std::logic_error("stress archive did not admit its next snapshot");
        }
        study.observe(session.last_snapshot(), decision, row->evidence);
    }
    study.finish();
}

}  // namespace arb::live
