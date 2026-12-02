#include "shadow_stress.hpp"

#include "json.hpp"
#include "shadow_runtime.hpp"
#include "survival.hpp"

#include <algorithm>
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

Json::Value work_json(const QuoteWork& work) {
    Json::Value row(Json::objectValue);
    row["grid_probes"] = Json::UInt64(work.grid_probes);
    row["refinement_probes"] = Json::UInt64(work.refinement_probes);
    row["leg_quotes"] = Json::UInt64(work.leg_quotes);
    row["cache_hits"] = Json::UInt64(work.cache_hits);
    return row;
}

class StressStudy {
public:
    StressStudy(const StressOptions& scenario, std::ostream& evidence) : options(scenario), output(evidence) {
        for (const auto* status : statuses) {
            counts[status] = Json::UInt64(0);
            episode_counts[status] = Json::UInt64(0);
        }
    }

    void set_scenario(Json::Value& row) const {
        row["horizon_blocks"] = options.horizon_blocks;
        row["slippage_bps"] = options.slippage_bps;
        row["decision_latency_ms"] = Json::Int64(options.decision_latency_ms);
    }

    void summarize(U blocks, U candidates, DataEvidence evidence, const QuoteWork& work) const {
        auto row = common_fields(evidence);
        row["record"] = "shadow_stress_summary";
        row["blocks"] = Json::UInt64(blocks);
        row["candidate_blocks"] = Json::UInt64(candidates);
        row["assessed"] = Json::UInt64(assessed);
        row["counts"] = counts;
        row["episode_counts"] = episode_counts;
        row["quote_work"] = work_json(work);
        set_scenario(row);
        emit(output, row);
    }

    void record(const Pending& pending, const Snapshot* target, const SurvivalResult* assessment,
                I elapsed_ns, I shared_latency, DataEvidence evidence, bool batch) {
        const auto& frozen = pending.frozen;
        const auto& intent = frozen.intent;
        auto row = common_fields(evidence);
        if (batch) set_scenario(row);
        const auto minimum = slippage_minimum(intent.output, options.slippage_bps);
        row["record"] = "shadow_stress_tick";
        row["origin_height"] = Json::UInt64(intent.height);
        row["origin_hash"] = intent.block_hash;
        row["origin_observed_ms"] = Json::Int64(frozen.observed_ms);
        row["origin_net_raw"] = to_decimal(intent.model_net);
        row["input_raw"] = to_decimal(intent.input);
        row["quoted_output_raw"] = to_decimal(intent.output);
        row["frozen_min_out_raw"] = to_decimal(minimum);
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
            ++assessed;
            auto observation = *assessment;
            const auto latency_delta = options.decision_latency_ms - shared_latency;
            if (observation.time_budget_ms <= latency_delta) {
                observation = {SurvivalStatus::too_late, {}, {}, {}, observation.time_budget_ms - latency_delta};
            } else {
                observation.time_budget_ms -= latency_delta;
                if (observation.output && *observation.output < minimum) {
                    observation.status = SurvivalStatus::slippage_rejected;
                }
            }
            if (observation.output) ++repriced;
            row["reprice_ns"] = Json::Int64(elapsed_ns);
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
        counts[decision] = Json::UInt64(counts[decision].asUInt64() + 1);
        if (pending.starts_reserve_episode) {
            episode_counts[decision] = Json::UInt64(episode_counts[decision].asUInt64() + 1);
        }
        emit(output, row);
    }


    StressOptions options;
    U assessed = 0;
    U repriced = 0;

private:
    std::ostream& output;
    Json::Value counts{Json::objectValue};
    Json::Value episode_counts{Json::objectValue};
};

struct HorizonGroup {
    std::vector<std::size_t> studies;
    I shared_latency = 300000;
};

class StressBatch {
public:
    StressBatch(const LiveConfig& config, std::span<const StressOptions> options, std::ostream& output, bool batch)
        : config_(config), output_(output), batch_(batch) {
        if (options.empty() || options.size() > 64) throw std::invalid_argument("invalid scenario count");
        for (const auto& option : options) {
            const auto horizon = option.horizon_blocks;
            if (!horizon || horizon >= groups_.size() || option.slippage_bps > 10000 ||
                option.decision_latency_ms < 0 || option.decision_latency_ms > 300000) {
                throw std::invalid_argument("invalid stress study options");
            }
            auto& group = groups_[horizon];
            group.studies.push_back(studies_.size());
            group.shared_latency = std::min(group.shared_latency, option.decision_latency_ms);
            studies_.emplace_back(option, output_);
            max_horizon_ = std::max(max_horizon_, horizon);
        }
    }

    void observe(const Snapshot& snapshot, const ShadowDecision& decision, DataEvidence evidence, const QuoteWork& work) {
        evidence_ = evidence;
        ++blocks_;
        total_work_.grid_probes += work.grid_probes;
        total_work_.refinement_probes += work.refinement_probes;
        total_work_.leg_quotes += work.leg_quotes;
        total_work_.cache_hits += work.cache_hits;
        for (const auto& pending : pending_) {
            const auto horizon = snapshot.block.height - pending.frozen.intent.height;
            if (horizon > max_horizon_) throw std::logic_error("missed stress target block");
            const auto& group = groups_[horizon];
            if (group.studies.empty()) continue;
            const auto start = Clock::now();
            const auto assessment = assess_quote(config_, pending.frozen, snapshot, group.shared_latency);
            const auto elapsed = std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now()-start).count();
            ++evaluations_;
            if (assessment.output) ++reprices_;
            for (const auto index : group.studies) {
                studies_[index].record(pending, &snapshot, &assessment, elapsed, group.shared_latency, evidence_, batch_);
            }
        }
        if (!pending_.empty() && snapshot.block.height - pending_.front().frozen.intent.height == max_horizon_) {
            pending_.pop_front();
        }
        const bool starts_episode = changed_reserves(snapshot);
        if (decision.intent) {
            pending_.push_back({freeze_quote(snapshot, decision, 10000), starts_episode});
            ++candidate_blocks_;
        }
        last_height_ = snapshot.block.height;
    }

    void finish() {
        if (!blocks_) throw std::runtime_error("empty stress archive");
        U assessments = 0;
        U logical_reprices = 0;
        for (auto& study : studies_) {
            for (const auto& pending : pending_) {
                if (last_height_ - pending.frozen.intent.height < study.options.horizon_blocks) {
                    study.record(pending, nullptr, nullptr, 0, 0, evidence_, batch_);
                }
            }
            assessments += study.assessed;
            logical_reprices += study.repriced;
            study.summarize(blocks_, candidate_blocks_, evidence_, total_work_);
        }
        if (batch_) {
            auto row = common_fields(evidence_);
            row["record"] = "shadow_stress_batch_summary";
            row["blocks"] = Json::UInt64(blocks_);
            row["scenarios"] = Json::UInt64(studies_.size());
            row["candidate_blocks"] = Json::UInt64(candidate_blocks_);
            row["assessments"] = Json::UInt64(assessments);
            row["assessment_evaluations"] = Json::UInt64(evaluations_);
            row["reprice_evaluations"] = Json::UInt64(reprices_);
            row["reused_assessments"] = Json::UInt64(assessments - evaluations_);
            row["reused_reprices"] = Json::UInt64(logical_reprices - reprices_);
            row["quote_work"] = work_json(total_work_);
            emit(output_, row);
        }
        output_.flush();
        if (!output_) throw std::runtime_error("shadow stress journal flush failed");
    }

private:
    bool changed_reserves(const Snapshot& snapshot) {
        bool changed = previous_reserves_.empty();
        if (changed) previous_reserves_.resize(snapshot.updates.size());
        for (std::size_t i = 0; i < snapshot.updates.size(); ++i) {
            const auto& update = snapshot.updates[i];
            const auto current = std::pair{update.ra, update.rb};
            changed = changed || current != previous_reserves_[i];
            previous_reserves_[i] = current;
        }
        return changed;
    }

    const LiveConfig& config_;
    std::ostream& output_;
    bool batch_;
    DataEvidence evidence_ = DataEvidence::unclassified;
    unsigned max_horizon_ = 0;
    std::array<HorizonGroup, 17> groups_;
    std::vector<StressStudy> studies_;
    std::deque<Pending> pending_;
    std::vector<std::pair<Amount, Amount>> previous_reserves_;
    QuoteWork total_work_;
    U blocks_ = 0;
    U last_height_ = 0;
    U candidate_blocks_ = 0;
    U evaluations_ = 0;
    U reprices_ = 0;
};

void run(const LiveConfig& config, std::istream& archive, std::ostream& evidence,
         std::span<const StressOptions> options, bool batch) {
    ShadowSession session(config, ShadowMode::stress, evidence);
    StressBatch study(config, options, evidence, batch);
    while (auto row = read_snapshot(archive)) {
        ShadowDecision decision{};
        QuoteWork work;
        if (!session.ingest(std::move(row->snapshot), row->evidence, CapturePath::poll, &decision, &work)) {
            throw std::logic_error("stress archive did not admit its next snapshot");
        }
        study.observe(session.last_snapshot(), decision, row->evidence, work);
    }
    study.finish();
}

}  // namespace

void run_shadow_stress(const LiveConfig& config, std::istream& archive, std::ostream& evidence,
                       const StressOptions& options) {
    run(config, archive, evidence, std::span(&options, 1), false);
}

void run_shadow_stress_batch(const LiveConfig& config, std::istream& archive, std::ostream& evidence,
                             std::span<const StressOptions> options) {
    run(config, archive, evidence, options, true);
}

}  // namespace arb::live
