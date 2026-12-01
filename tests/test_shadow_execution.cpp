#include "shadow_execution.hpp"

#include <iostream>
#include <random>
#include <stdexcept>

using namespace arb;
using namespace arb::live;

namespace {

void check(bool condition, const char* message) {
    if (!condition) throw std::runtime_error(message);
}

LiveConfig model() {
    const std::string weth(weth_mainnet);
    return {1, weth, {{"a", weth, "B", 30}, {"b", weth, "B", 30}},
            {1'000'000}, 1, 23, 3, 21'000, 30'000, 10, 2};
}

Snapshot observed() {
    return {1, {12, "block", "parent", 1'000, 100, 30'001},
            {{"a", 1'000'000'000, 8'000'000'000}, {"b", 1'000'000'000, 1'000'000'000}},
            1'100, 50};
}

void exact_fee_and_overflow() {
    auto config = model();
    auto snapshot = observed();
    const auto cost = estimate_shadow_cost(config, snapshot);
    check(cost.rejection == ShadowRejection::none && cost.next_base_fee_upper == 112 &&
              cost.max_fee_per_gas == 115 && cost.modeled_gas_cost == 2'415'000 &&
              cost.total_cost == 2'415'023,
          "fee breakdown");

    std::mt19937_64 random(42);
    for (unsigned i = 0; i < 10'000; ++i) {
        const Amount base = (Amount{random() & 0x7fff'ffff} << 64) | random();
        const U limit = random() % 100'000 + 21'000;
        snapshot.block.base_fee = base;
        snapshot.block.gas_limit = limit;
        const U target = limit / 2;
        const Amount expected = base + std::max(Amount{1}, base * (limit - target) / target / 8);
        const auto fee = estimate_shadow_cost(config, snapshot);
        check(fee.rejection == ShadowRejection::none && fee.next_base_fee_upper == expected,
              "full next block fee oracle");
    }

    snapshot.block.base_fee = 0;
    check(estimate_shadow_cost(config, snapshot).next_base_fee_upper == 1, "minimum fee increase");
    snapshot.block.base_fee = max_amount;
    check(estimate_shadow_cost(config, snapshot).rejection == ShadowRejection::fee_overflow,
          "fee increase overflow");
    snapshot.block.base_fee = max_amount / 4;
    check(estimate_shadow_cost(config, snapshot).rejection == ShadowRejection::fee_overflow,
          "gas cost overflow");
    snapshot.block.base_fee = 100;
    config.priority_fee = max_amount;
    check(estimate_shadow_cost(config, snapshot).rejection == ShadowRejection::fee_overflow,
          "priority fee overflow");
    config.priority_fee = 3;
    config.extra_cost = max_amount;
    check(estimate_shadow_cost(config, snapshot).rejection == ShadowRejection::fee_overflow,
          "extra cost overflow");
    config.extra_cost = 23;
    snapshot.block.gas_limit = 10'000;
    check(estimate_shadow_cost(config, snapshot).rejection == ShadowRejection::invalid_gas_policy,
          "gas budget exceeds block gas limit");
    snapshot.block.gas_limit = 4'999;
    check(estimate_shadow_cost(config, snapshot).rejection == ShadowRejection::invalid_gas_limit,
          "invalid block gas limit");
}

void deterministic_path_and_integrity() {
    const auto config = model();
    auto snapshot = observed();
    Engine engine({config.base,
                   {{"a", config.base, "B", 1'000'000'000, 8'000'000'000, 30},
                    {"b", config.base, "B", 1'000'000'000, 1'000'000'000, 30}},
                   config.sizes, 0, config.min_net, 30'000, 10, 2});

    const auto budget = estimate_shadow_cost(config, snapshot);
    const auto result = engine.apply({1, 1'000, false, snapshot.updates}, 1'100, budget.total_cost);
    const auto decision = make_shadow_decision(config, snapshot, engine, result);
    check(decision.rejection == ShadowRejection::none && decision.intent.has_value(), "valid intent");
    const auto& intent = *decision.intent;
    check(intent.chain_id == 1 && intent.height == 12 && intent.block_hash == "block", "block anchor");
    check(intent.legs.size() == 2 && intent.legs[0].pool == "a" && intent.legs[1].pool == "b" &&
              intent.legs[0].token_in == config.base && intent.legs[1].token_out == config.base &&
              intent.legs[0].output == intent.legs[1].input,
          "ordered pool and token direction");
    check(intent.gross - decision.cost.total_cost == intent.model_net, "net calculation");
    const auto repeat = make_shadow_decision(config, snapshot, engine, result);
    check(repeat.intent.has_value() && repeat.intent->legs[1].output == intent.legs[1].output,
          "deterministic output");

    auto tampered = result;
    ++tampered.best->net;
    check(make_shadow_decision(config, snapshot, engine, tampered).rejection == ShadowRejection::invalid_candidate,
          "tampered net");
    ++snapshot.updates[0].ra;
    check(make_shadow_decision(config, snapshot, engine, result).rejection == ShadowRejection::invalid_candidate,
          "tampered market state");
    check(make_shadow_decision(config, snapshot, engine, {}).rejection == ShadowRejection::no_candidate,
          "no candidate");
    snapshot.chain_id = 10;
    check(make_shadow_decision(config, snapshot, engine, result).rejection == ShadowRejection::unsupported_chain_or_base,
          "unsupported chain");
}

} // namespace

int main() {
    try {
        exact_fee_and_overflow();
        deterministic_path_and_integrity();
        std::cout << "PASS execution model: 10000 exact fee comparisons, overflow, intent integrity\n";
    } catch (const std::exception& error) {
        std::cerr << "FAIL execution model: " << error.what() << '\n';
        return 1;
    }
}
