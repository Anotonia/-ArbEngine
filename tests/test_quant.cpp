#include "engine.hpp"

#include <iostream>
#include <limits>
#include <stdexcept>
#include <utility>
#include <vector>

namespace {
using namespace arb;

#define CHECK(condition) do { if (!(condition)) throw std::runtime_error(#condition); } while (false)

constexpr I sample_time = 1000;

Config two_routes() {
    return {"A", {{"high", "A", "B", 10000, 12000, 30},
                  {"flat", "A", "B", 10000, 10000, 30}},
            {1, 1000}, 0, 1, 1000, 100, 2};
}

Config disjoint_pairs() {
    // The lexically later routes are deliberately registered first.
    return {"A", {{"z-high", "A", "X", 10000, 13000, 30},
                  {"z-flat", "A", "X", 10000, 10000, 30},
                  {"a-high", "A", "Y", 10000, 13000, 30},
                  {"a-flat", "A", "Y", 10000, 10000, 30}},
            {21, 22}, 0, 1, 1000, 100, 2};
}

std::vector<Update> updates(const Config& config) {
    std::vector<Update> result;
    for (const auto& pool : config.pools) result.push_back({pool.id, pool.ra, pool.rb});
    return result;
}

Result evaluate(Engine& engine, U sequence, const std::vector<Update>& state, Amount cost = 0) {
    return engine.apply({sequence, sample_time, false, state}, sample_time, cost);
}

void same_outcome(const Result& left, const Result& right) {
    CHECK(left.seq == right.seq);
    CHECK(left.evaluated == right.evaluated);
    CHECK(left.positive == right.positive);
    CHECK(left.best.has_value() == right.best.has_value());
    if (left.best) {
        CHECK(left.best->route == right.best->route);
        CHECK(left.best->input == right.best->input);
        CHECK(left.best->output == right.best->output);
        CHECK(left.best->net == right.best->net);
    }
}

const std::string& first_pool(const Engine& engine, const Candidate& candidate) {
    return engine.pools()[engine.routes()[candidate.route].legs[0].pool].id;
}

void check_grid_misses_profitable_interior() {
    auto config = two_routes();
    const auto state = updates(config);
    Engine grid(config);
    const auto baseline = evaluate(grid, 1, state);
    CHECK(!baseline.best);
    CHECK(baseline.quote_work.grid_probes == 4);
    CHECK(baseline.quote_work.refinement_probes == 0);

    config.size_refinements = 1;
    Engine refined(config);
    const auto result = evaluate(refined, 1, state);
    CHECK(result.best.has_value());
    CHECK(result.best->input == 500);
    CHECK(result.best->output == 536);
    CHECK(result.best->net == 36);
    CHECK(result.quote_work.grid_probes == 4);
    CHECK(result.quote_work.refinement_probes == 2);
    CHECK(result.quote_work.cache_hits == 0);
}

void check_cache_reprices_without_requoting() {
    auto config = two_routes();
    config.size_refinements = 8;
    auto state = updates(config);
    Engine uncached(config);
    config.reuse_quotes = true;
    Engine cached(config);
    const auto cold = evaluate(cached, 1, state, 1);
    same_outcome(cold, evaluate(uncached, 1, state, 1));
    CHECK(cold.best.has_value());
    CHECK(cold.quote_work.cache_hits == 0);
    CHECK(cold.quote_work.leg_quotes > 0);

    const auto too_expensive = evaluate(cached, 2, state, 10000);
    same_outcome(too_expensive, evaluate(uncached, 2, state, 10000));
    CHECK(!too_expensive.best);
    CHECK(too_expensive.quote_work.cache_hits == too_expensive.evaluated);
    CHECK(too_expensive.quote_work.grid_probes == 0);
    CHECK(too_expensive.quote_work.refinement_probes == 0);
    CHECK(too_expensive.quote_work.leg_quotes == 0);

    const auto economical = evaluate(cached, 3, state, 4);
    same_outcome(economical, evaluate(uncached, 3, state, 4));
    CHECK(economical.best.has_value());
    CHECK(economical.best->net + 3 == cold.best->net);
    CHECK(economical.quote_work.cache_hits == economical.evaluated);
}

void check_partial_seed_and_full_batch_invalidation() {
    auto config = disjoint_pairs();
    auto state = updates(config);
    Engine uncached(config);
    config.reuse_quotes = true;
    Engine cached(config);

    const std::vector<Update> initial{state[0]};
    const auto partial = evaluate(cached, 1, initial);
    same_outcome(partial, evaluate(uncached, 1, initial));
    CHECK(partial.evaluated == 2);
    CHECK(partial.quote_work.cache_hits == 0);
    CHECK(partial.best.has_value());
    CHECK(first_pool(cached, *partial.best) == "z-high");

    const auto full = evaluate(cached, 2, state);
    same_outcome(full, evaluate(uncached, 2, state));
    CHECK(full.evaluated == 4);
    CHECK(full.quote_work.cache_hits == 2);
    CHECK(full.quote_work.grid_probes == 4);
    CHECK(full.best.has_value());
    CHECK(first_pool(cached, *full.best) == "a-high");
    CHECK(full.best->input == 21);
    CHECK(full.best->output == 26);
    CHECK(full.best->net == 5);

    state[0].rb = 14000;
    const auto changed = evaluate(cached, 3, state);
    same_outcome(changed, evaluate(uncached, 3, state));
    CHECK(changed.quote_work.cache_hits == 2);
    CHECK(changed.quote_work.grid_probes == 4);
    CHECK(changed.best.has_value());
    CHECK(first_pool(cached, *changed.best) == "z-high");

    const auto unchanged = evaluate(cached, 4, state);
    same_outcome(unchanged, evaluate(uncached, 4, state));
    CHECK(unchanged.quote_work.cache_hits == 4);
    CHECK(unchanged.quote_work.leg_quotes == 0);

    const std::vector<Update> just_y{state[2], state[3]};
    const auto affected = evaluate(cached, 5, just_y);
    same_outcome(affected, evaluate(uncached, 5, just_y));
    CHECK(affected.evaluated == 2);
    CHECK(affected.quote_work.cache_hits == 2);
    CHECK(affected.best.has_value());
    CHECK(first_pool(cached, *affected.best) == "a-high");
}

void check_refinement_bounds_and_wide_amounts() {
    auto config = two_routes();
    const Amount scale = Amount{1} << 96;
    for (auto& pool : config.pools) {
        pool.ra *= scale;
        pool.rb *= scale;
    }
    config.sizes = {scale, 1000 * scale, scale};
    config.size_refinements = 32;
    Engine refined(config);
    const auto result = evaluate(refined, 1, updates(config));
    CHECK(result.best.has_value());
    CHECK(result.best->input >= scale && result.best->input <= 1000 * scale);
    CHECK(result.best->input > std::numeric_limits<U>::max());
    CHECK(result.best->output > result.best->input);
    const auto intermediate = quote(result.best->input, config.pools[0].ra, config.pools[0].rb, 30);
    CHECK(result.best->output == quote(intermediate, config.pools[1].rb, config.pools[1].ra, 30));
    CHECK(result.quote_work.grid_probes == 4);
    CHECK(result.quote_work.refinement_probes > 0);
    CHECK(result.quote_work.refinement_probes <= result.evaluated * 32);

    config.sizes = {max_amount - 1000, max_amount - 50};
    Engine near_max(config);
    const auto extreme = evaluate(near_max, 1, updates(config));
    CHECK(!extreme.best);
    CHECK(extreme.quote_work.refinement_probes > 0);
    CHECK(extreme.quote_work.refinement_probes <= extreme.evaluated * 32);

    config.sizes = {500 * scale};
    Engine singleton(config);
    const auto single = evaluate(singleton, 1, updates(config));
    CHECK(single.best.has_value());
    CHECK(single.best->input == config.sizes.front());
    CHECK(single.quote_work.refinement_probes == 0);

    config.size_refinements = 33;
    bool rejected = false;
    try {
        const Engine invalid(config);
    } catch (const std::invalid_argument&) {
        rejected = true;
    }
    CHECK(rejected);
}
}  // namespace

int main() {
    const std::pair<const char*, void (*)()> tests[] = {
        {"bounded size search discovers known V2 interior", check_grid_misses_profitable_interior},
        {"cached outputs re-filter against current cost", check_cache_reprices_without_requoting},
        {"lazy seed, selective invalidation and affected-only tie-break", check_partial_seed_and_full_batch_invalidation},
        {"strict probe caps and uint128 bounds", check_refinement_bounds_and_wide_amounts},
    };
    for (const auto& [name, run] : tests) {
        try {
            run();
            std::cout << "PASS " << name << '\n';
        } catch (const std::exception& error) {
            std::cerr << "FAIL " << name << ": " << error.what() << '\n';
            return 1;
        }
    }
}
