#pragma once

#include "shadow_types.hpp"

#include <optional>
#include <string>
#include <string_view>
#include <vector>

namespace arb::live {

enum class ShadowRejection {
    none,
    unsupported_chain_or_base,
    invalid_gas_policy,
    invalid_gas_limit,
    fee_overflow,
    no_candidate,
    invalid_candidate,
};

std::string_view rejection_name(ShadowRejection rejection) noexcept;

struct ShadowCost {
    ShadowRejection rejection = ShadowRejection::none;
    Amount next_base_fee_upper = 0;
    Amount max_fee_per_gas = 0;
    Amount modeled_gas_cost = 0;
    Amount total_cost = 0;
};

struct ShadowLeg {
    std::string pool;
    std::string token_in;
    std::string token_out;
    Amount input;
    Amount output;
};

// Analytic description tied to observed reserves. It contains no transaction bytes.
struct ShadowIntent {
    U chain_id;
    U height;
    std::string block_hash;
    Amount input;
    Amount output;
    Amount gross;
    Amount model_net;
    std::vector<ShadowLeg> legs;
};

struct ShadowDecision {
    ShadowRejection rejection;
    ShadowCost cost;
    std::optional<ShadowIntent> intent;
};

// Gas units are a configured budget. The fee-per-gas upper bound covers one block.
ShadowCost estimate_shadow_cost(const LiveConfig& config, const Snapshot& snapshot) noexcept;

ShadowDecision make_shadow_decision(const LiveConfig& config, const Snapshot& snapshot,
                                    const Engine& engine, const Result& result);

} // namespace arb::live
