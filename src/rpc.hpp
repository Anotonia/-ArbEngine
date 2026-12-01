#pragma once

#include "shadow_types.hpp"

#include <memory>
#include <optional>
#include <string>

namespace arb::live {

class RpcSource {
public:
    RpcSource(const std::string& endpoint, const LiveConfig& config);
    ~RpcSource();

    RpcSource(const RpcSource&) = delete;
    RpcSource& operator=(const RpcSource&) = delete;

    bool loopback_fixture() const;

    // Return a complete block-hash-anchored snapshot, or no value for an unchanged head.
    // Errors never publish a partial snapshot.
    std::optional<Snapshot> poll(Clock::time_point deadline = Clock::time_point::max());

private:
    class Impl;
    std::unique_ptr<Impl> impl_;
};

} // namespace arb::live
