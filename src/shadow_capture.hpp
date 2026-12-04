#pragma once

#include "shadow_runtime.hpp"

#include <chrono>
#include <iosfwd>
#include <string>

namespace arb::live {

class RpcSource;

struct CaptureOptions {
    U blocks;
    std::chrono::milliseconds poll_interval;
    Clock::time_point deadline;
    U max_backfill;
    U rpc_retries;
    I max_age_ms;
    std::string ws_endpoint;
};

void capture_shadow(RpcSource& source, ShadowSession& session, std::ostream& evidence,
                    const CaptureOptions& options, U archived_blocks = 0);

}  // namespace arb::live
