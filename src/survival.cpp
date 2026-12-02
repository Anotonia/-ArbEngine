#include "survival.hpp"

#include <algorithm>
#include <array>
#include <iterator>
#include <limits>
#include <stdexcept>

namespace arb::live {
namespace {

constexpr U bps_scale = 10'000;
constexpr U intrinsic_gas = 21'000;
constexpr U minimum_block_gas = 5'000;
constexpr std::size_t maximum_hops = 4;

void validate_intent(const ShadowIntent& intent) {
    if (intent.chain_id != 1 || intent.height == 0 || intent.block_hash.empty() || intent.input == 0 ||
        intent.output <= intent.input || intent.gross != intent.output - intent.input ||
        intent.model_net == 0 || intent.model_net > intent.gross ||
        intent.legs.size() < 2 || intent.legs.size() > maximum_hops) {
        throw std::invalid_argument("invalid frozen shadow intent");
    }

    std::string_view token = weth_mainnet;
    Amount amount = intent.input;
    for (std::size_t i = 0; i < intent.legs.size(); ++i) {
        const auto& leg = intent.legs[i];
        const bool last = i + 1 == intent.legs.size();
        if (leg.pool.empty() || leg.token_in != token || leg.token_out.empty() || leg.token_out == token ||
            (leg.token_out == weth_mainnet) != last || leg.input != amount ||
            leg.output == 0 || leg.output > max_pool_reserve) {
            throw std::invalid_argument("invalid frozen route leg");
        }
        for (std::size_t j = 0; j < i; ++j) {
            if (intent.legs[j].pool == leg.pool || intent.legs[j].token_out == leg.token_out) {
                throw std::invalid_argument("repeated pool or token in frozen route");
            }
        }
        token = leg.token_out;
        amount = leg.output;
    }
    if (amount != intent.output) throw std::invalid_argument("inconsistent frozen route output");
}

Amount cost_at(const LiveConfig& config, Amount fee_per_gas) {
    if (fee_per_gas > (max_amount - config.extra_cost) / config.gas_units) {
        throw std::overflow_error("frozen quote cost overflow");
    }
    return fee_per_gas * config.gas_units + config.extra_cost;
}

struct LegMarket {
    Amount reserve_in;
    Amount reserve_out;
    U fee_bps;
};

LegMarket target_market(const LiveConfig& config, const Snapshot& target, const ShadowLeg& leg) {
    const auto market_matches = [&](const PoolSpec& market) { return market.address == leg.pool; };
    const auto reserves_match = [&](const Update& update) { return update.id == leg.pool; };
    const auto market = std::find_if(config.pools.begin(), config.pools.end(), market_matches);
    const auto reserves = std::find_if(target.updates.begin(), target.updates.end(), reserves_match);
    if (market == config.pools.end() || reserves == target.updates.end() ||
        std::find_if(std::next(market), config.pools.end(), market_matches) != config.pools.end() ||
        std::find_if(std::next(reserves), target.updates.end(), reserves_match) != target.updates.end() ||
        reserves->ra == 0 || reserves->ra > max_pool_reserve ||
        reserves->rb == 0 || reserves->rb > max_pool_reserve || market->fee_bps >= bps_scale) {
        throw std::invalid_argument("invalid target pool or reserves for frozen route");
    }
    if (market->token0 == leg.token_in && market->token1 == leg.token_out) {
        return {reserves->ra, reserves->rb, market->fee_bps};
    }
    if (market->token1 == leg.token_in && market->token0 == leg.token_out) {
        return {reserves->rb, reserves->ra, market->fee_bps};
    }
    throw std::invalid_argument("target pool tokens differ from frozen route");
}

I decision_budget(I timestamp_ms, I observed_ms, I decision_latency_ms) {
    const I remaining = timestamp_ms - observed_ms;
    const I minimum = std::numeric_limits<I>::min();
    if (remaining < minimum + decision_latency_ms) return minimum;
    return remaining - decision_latency_ms;
}

} // namespace

Amount slippage_minimum(Amount output, unsigned slippage_bps) {
    if (slippage_bps > bps_scale) throw std::invalid_argument("slippage exceeds 10000 bps");
    // output - floor(output * slippage) keeps the rounded-up minimum output exact.
    const Amount allowance = output / bps_scale * slippage_bps +
                             output % bps_scale * slippage_bps / bps_scale;
    return output - allowance;
}

FrozenQuote freeze_quote(const Snapshot& snapshot, const ShadowDecision& decision, unsigned slippage_bps) {
    if (slippage_bps > bps_scale || decision.rejection != ShadowRejection::none ||
        decision.cost.rejection != ShadowRejection::none || !decision.intent ||
        snapshot.block.timestamp_ms <= 0 || snapshot.observed_ms < snapshot.block.timestamp_ms) {
        throw std::invalid_argument("cannot freeze rejected shadow quote");
    }
    const auto& intent = *decision.intent;
    validate_intent(intent);
    if (intent.chain_id != snapshot.chain_id || intent.height != snapshot.block.height ||
        intent.block_hash != snapshot.block.hash || intent.gross - intent.model_net != decision.cost.total_cost ||
        decision.cost.modeled_gas_cost > decision.cost.total_cost ||
        decision.cost.next_base_fee_upper <= snapshot.block.base_fee ||
        decision.cost.max_fee_per_gas < decision.cost.next_base_fee_upper) {
        throw std::invalid_argument("shadow quote differs from origin block or cost");
    }

    return {intent, snapshot.observed_ms, decision.cost.max_fee_per_gas,
            slippage_minimum(intent.output, slippage_bps)};
}

SurvivalResult assess_quote(const LiveConfig& config, const FrozenQuote& frozen,
                            const Snapshot& target, I decision_latency_ms) {
    const auto& intent = frozen.intent;
    validate_intent(intent);
    if (config.chain_id != intent.chain_id || config.base != weth_mainnet || target.chain_id != intent.chain_id ||
        target.block.height <= intent.height || target.block.hash.empty() || target.block.hash == intent.block_hash ||
        (target.block.height - intent.height == 1 && target.block.parent_hash != intent.block_hash) ||
        target.block.timestamp_ms <= 0 || target.observed_ms < target.block.timestamp_ms ||
        target.block.gas_limit < minimum_block_gas || frozen.observed_ms <= 0 || decision_latency_ms < 0 ||
        config.gas_units < intrinsic_gas || config.min_net == 0 || intent.model_net < config.min_net ||
        intent.legs.size() > config.max_hops || frozen.min_output > intent.output || frozen.max_fee_per_gas == 0) {
        throw std::invalid_argument("invalid target or frozen quote policy");
    }
    if (cost_at(config, frozen.max_fee_per_gas) != intent.gross - intent.model_net) {
        throw std::invalid_argument("frozen fee cap is inconsistent with origin cost");
    }

    std::array<LegMarket, maximum_hops> markets{};
    for (std::size_t i = 0; i < intent.legs.size(); ++i) {
        markets[i] = target_market(config, target, intent.legs[i]);
    }

    const I budget = decision_budget(target.block.timestamp_ms, frozen.observed_ms, decision_latency_ms);
    if (budget <= 0) return {SurvivalStatus::too_late, {}, {}, {}, budget};
    if (config.gas_units > target.block.gas_limit) return {SurvivalStatus::gas_limit_exceeded, {}, {}, {}, budget};
    if (target.block.base_fee > frozen.max_fee_per_gas) return {SurvivalStatus::fee_cap_exceeded, {}, {}, {}, budget};

    Amount output = intent.input;
    for (std::size_t i = 0; i < intent.legs.size() && output; ++i) {
        const auto& market = markets[i];
        output = quote(output, market.reserve_in, market.reserve_out, market.fee_bps);
    }
    const Amount tip = std::min(config.priority_fee, frozen.max_fee_per_gas - target.block.base_fee);
    const Amount fee_per_gas = target.block.base_fee + tip;
    const Amount cost = cost_at(config, fee_per_gas);
    SurvivalStatus status = SurvivalStatus::survives;
    if (output < frozen.min_output) {
        status = SurvivalStatus::slippage_rejected;
    } else if (output <= intent.input || output - intent.input <= cost ||
               output - intent.input - cost < config.min_net) {
        status = SurvivalStatus::below_min_net;
    }
    return {status, output, cost, fee_per_gas, budget};
}

std::string_view survival_status_name(SurvivalStatus status) noexcept {
    switch (status) {
    case SurvivalStatus::survives: return "survives";
    case SurvivalStatus::slippage_rejected: return "slippage_rejected";
    case SurvivalStatus::below_min_net: return "below_min_net";
    case SurvivalStatus::fee_cap_exceeded: return "fee_cap_exceeded";
    case SurvivalStatus::too_late: return "too_late";
    case SurvivalStatus::gas_limit_exceeded: return "gas_limit_exceeded";
    }
    return "invalid_survival_status";
}

} // namespace arb::live
