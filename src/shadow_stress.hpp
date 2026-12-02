#pragma once

#include "shadow_types.hpp"

#include <iosfwd>
#include <span>

namespace arb::live {

struct StressOptions {
    unsigned horizon_blocks = 1;
    unsigned slippage_bps = 50;
    I decision_latency_ms = 0;
};

void run_shadow_stress(const LiveConfig& config, std::istream& archive, std::ostream& evidence,
                       const StressOptions& options);

void run_shadow_stress_batch(const LiveConfig& config, std::istream& archive, std::ostream& evidence,
                             std::span<const StressOptions> scenarios);

}  // namespace arb::live
