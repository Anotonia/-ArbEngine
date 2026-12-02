#pragma once

#include "shadow_execution.hpp"

namespace arb::live {

enum class SurvivalStatus {
    survives,
    slippage_rejected,
    below_min_net,
    fee_cap_exceeded,
    too_late,
    gas_limit_exceeded,
};

struct FrozenQuote {
    ShadowIntent intent;
    I observed_ms;
    Amount max_fee_per_gas;
    Amount min_output;
};

struct SurvivalResult {
    SurvivalStatus status;
    std::optional<Amount> output;
    // Hypothetical modeled total, including the configured extra cost.
    std::optional<Amount> gas_cost;
    std::optional<Amount> effective_fee_per_gas;
    I time_budget_ms;
};

Amount slippage_minimum(Amount output, unsigned slippage_bps);
FrozenQuote freeze_quote(const Snapshot& snapshot, const ShadowDecision& decision, unsigned slippage_bps);

// Reprices a frozen route against the target's end-of-block reserves. This is an
// analytic scenario, independent of transaction inclusion and EVM execution.
SurvivalResult assess_quote(const LiveConfig& config, const FrozenQuote& frozen,
                            const Snapshot& target, I decision_latency_ms);

std::string_view survival_status_name(SurvivalStatus status) noexcept;

} // namespace arb::live
