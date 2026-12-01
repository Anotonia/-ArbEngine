#pragma once

#include "engine.hpp"

#include <memory>
#include <string>

namespace arb::live {

// A single read-only subscription. The only output is a wakeup for canonical HTTP reads.
class WsHeads {
public:
    explicit WsHeads(const std::string& endpoint);
    ~WsHeads();

    WsHeads(const WsHeads&) = delete;
    WsHeads& operator=(const WsHeads&) = delete;

    // Waits for a hint within the supplied time budget. Replace the client after failure.
    bool next(Clock::time_point deadline);

private:
    class Impl;
    std::unique_ptr<Impl> impl_;
};

}  // namespace arb::live
