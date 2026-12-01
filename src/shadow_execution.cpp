#include "shadow_execution.hpp"

#include <algorithm>
#include <array>
#include <utility>

namespace arb::live {
namespace {

constexpr U min_gas_limit = 5'000;
constexpr U intrinsic_gas = 21'000;

// If the parent gas limit is odd, the largest gas-used delta is target + 1.
// Decomposing the quotient avoids an overflowing intermediate at uint128 limits.
Amount max_base_fee_increase(Amount base_fee, U gas_limit) noexcept {
    const Amount extra = gas_limit % 2 == 0 ? 0 : base_fee / (gas_limit / 2);
    const Amount increase = base_fee / 8 + extra / 8 + (base_fee % 8 + extra % 8) / 8;
    return std::max(Amount{1}, increase);
}

bool accepts_input(const LiveConfig& config, Amount input) {
    if (config.sizes.empty() || !input) return false;
    if (config.size_refinements == 0) {
        return std::find(config.sizes.begin(), config.sizes.end(), input) != config.sizes.end();
    }
    const auto [minimum, maximum] = std::minmax_element(config.sizes.begin(), config.sizes.end());
    return input >= *minimum && input <= *maximum;
}

std::optional<ShadowIntent> verified_intent(const LiveConfig& config, const Snapshot& snapshot,
                                           const Engine& engine, const Candidate& candidate,
                                           const ShadowCost& cost) {
    if (candidate.route >= engine.routes().size() || candidate.output <= candidate.input ||
        snapshot.block.hash.empty() || !accepts_input(config, candidate.input)) {
        return std::nullopt;
    }
    const auto& route = engine.routes()[candidate.route];
    if (route.n < 2 || route.n > route.legs.size() || route.n > config.max_hops) {
        return std::nullopt;
    }

    const Amount gross = candidate.output - candidate.input;
    if (gross <= cost.total_cost || gross - cost.total_cost < config.min_net ||
        candidate.net != gross - cost.total_cost) {
        return std::nullopt;
    }
    ShadowIntent intent{snapshot.chain_id, snapshot.block.height, snapshot.block.hash,
                        candidate.input, candidate.output, gross, candidate.net, {}};
    intent.legs.reserve(route.n);

    std::string_view token = config.base;
    Amount amount = candidate.input;
    std::array<std::size_t, 4> visited{};
    for (unsigned index = 0; index < route.n; ++index) {
        const auto leg = route.legs[index];
        const auto visited_end = visited.begin() + index;
        if (leg.pool >= engine.pools().size() ||
            std::find(visited.begin(), visited_end, leg.pool) != visited_end) {
            return std::nullopt;
        }
        visited[index] = leg.pool;
        const auto& pool = engine.pools()[leg.pool];
        const auto spec = std::find_if(config.pools.begin(), config.pools.end(),
                                       [&](const auto& entry) { return entry.address == pool.id; });
        const auto reserves = std::find_if(snapshot.updates.begin(), snapshot.updates.end(),
                                           [&](const auto& update) { return update.id == pool.id; });
        const auto& token_in = leg.forward ? pool.a : pool.b;
        const auto& token_out = leg.forward ? pool.b : pool.a;
        if (spec == config.pools.end() || reserves == snapshot.updates.end() ||
            token_in != token || pool.a != spec->token0 || pool.b != spec->token1 ||
            pool.fee != spec->fee_bps || pool.ra != reserves->ra || pool.rb != reserves->rb) {
            return std::nullopt;
        }

        const Amount output = quote(amount, leg.forward ? reserves->ra : reserves->rb,
                                    leg.forward ? reserves->rb : reserves->ra, spec->fee_bps);
        if (output == 0) {
            return std::nullopt;
        }
        intent.legs.push_back({pool.id, token_in, token_out, amount, output});
        token = token_out;
        amount = output;
    }
    if (token != config.base || amount != candidate.output) {
        return std::nullopt;
    }
    return intent;
}

} // namespace

std::string_view rejection_name(ShadowRejection rejection) noexcept {
    switch (rejection) {
    case ShadowRejection::none: return "none";
    case ShadowRejection::unsupported_chain_or_base: return "unsupported_chain_or_base";
    case ShadowRejection::invalid_gas_policy: return "invalid_gas_policy";
    case ShadowRejection::invalid_gas_limit: return "invalid_gas_limit";
    case ShadowRejection::fee_overflow: return "fee_overflow";
    case ShadowRejection::no_candidate: return "no_candidate";
    case ShadowRejection::invalid_candidate: return "invalid_candidate";
    }
    return "invalid_rejection_code";
}

ShadowCost estimate_shadow_cost(const LiveConfig& config, const Snapshot& snapshot) noexcept {
    if (config.chain_id != 1 || snapshot.chain_id != 1 || config.base != weth_mainnet) {
        return {ShadowRejection::unsupported_chain_or_base};
    }
    if (snapshot.block.gas_limit < min_gas_limit) {
        return {ShadowRejection::invalid_gas_limit};
    }
    if (config.gas_units < intrinsic_gas || config.gas_units > snapshot.block.gas_limit) {
        return {ShadowRejection::invalid_gas_policy};
    }

    const Amount base = snapshot.block.base_fee;
    const Amount increase = max_base_fee_increase(base, snapshot.block.gas_limit);
    if (increase > max_amount - base) {
        return {ShadowRejection::fee_overflow};
    }
    const Amount next_base_fee_upper = base + increase;
    if (config.priority_fee > max_amount - next_base_fee_upper) {
        return {ShadowRejection::fee_overflow};
    }
    const Amount max_fee_per_gas = next_base_fee_upper + config.priority_fee;
    if (max_fee_per_gas > (max_amount - config.extra_cost) / config.gas_units) {
        return {ShadowRejection::fee_overflow};
    }
    const Amount modeled_gas_cost = max_fee_per_gas * config.gas_units;
    return {ShadowRejection::none, next_base_fee_upper, max_fee_per_gas, modeled_gas_cost,
            modeled_gas_cost + config.extra_cost};
}

ShadowDecision make_shadow_decision(const LiveConfig& config, const Snapshot& snapshot,
                                    const Engine& engine, const Result& result) {
    const auto cost = estimate_shadow_cost(config, snapshot);
    if (cost.rejection != ShadowRejection::none) {
        return {cost.rejection, cost, std::nullopt};
    }
    if (engine.halted()) {
        return {ShadowRejection::invalid_candidate, cost, std::nullopt};
    }
    if (!result.best) {
        return {ShadowRejection::no_candidate, cost, std::nullopt};
    }
    auto intent = verified_intent(config, snapshot, engine, *result.best, cost);
    const auto rejection = intent ? ShadowRejection::none : ShadowRejection::invalid_candidate;
    return {rejection, cost, std::move(intent)};
}

} // namespace arb::live
