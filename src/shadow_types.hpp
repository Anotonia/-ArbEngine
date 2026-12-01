#pragma once

#include "engine.hpp"

#include <string_view>

namespace arb::live {

inline constexpr std::string_view weth_mainnet = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2";

struct PoolSpec {
    std::string address;
    std::string token0;
    std::string token1;
    U fee_bps;
};

struct BlockHeader {
    U height;
    std::string hash;
    std::string parent_hash;
    I timestamp_ms;
    Amount base_fee;
    U gas_limit;
};

struct Snapshot {
    U chain_id;
    BlockHeader block;
    std::vector<Update> updates;
    I observed_ms;
    I acquisition_ns;
};

struct LiveConfig {
    U chain_id;
    std::string base;
    std::vector<PoolSpec> pools;
    std::vector<Amount> sizes;
    Amount min_net;
    Amount extra_cost;
    Amount priority_fee;
    U gas_units;
    I max_age_ms;
    std::size_t max_routes;
    unsigned max_hops = 3;
    unsigned size_refinements = 0;
    bool reuse_quotes = false;
};

}  // namespace arb::live
