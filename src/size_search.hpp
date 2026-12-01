#pragma once

#include "amount.hpp"

#include <algorithm>
#include <cstddef>
#include <span>
#include <stdexcept>

namespace arb {

inline constexpr unsigned max_size_refinements = 32;

struct SizeQuote {
    Amount input;
    Amount output;
};

// Compare signed output minus input across the entire uint128 domain.
constexpr bool better_size_quote(SizeQuote candidate, SizeQuote incumbent) noexcept {
    const bool candidate_loss = candidate.output < candidate.input;
    const bool incumbent_loss = incumbent.output < incumbent.input;
    if (candidate_loss != incumbent_loss) return incumbent_loss;

    if (candidate_loss) {
        const Amount candidate_loss_amount = candidate.input - candidate.output;
        const Amount incumbent_loss_amount = incumbent.input - incumbent.output;
        if (candidate_loss_amount != incumbent_loss_amount) return candidate_loss_amount < incumbent_loss_amount;
    } else {
        const Amount candidate_gain = candidate.output - candidate.input;
        const Amount incumbent_gain = incumbent.output - incumbent.input;
        if (candidate_gain != incumbent_gain) return candidate_gain > incumbent_gain;
    }
    return candidate.input < incumbent.input;
}

// The incumbent must be the best quote on the sorted, unique input grid.
// Retain the nearest sampled bounds on each side and split the wider open interval.
// Protocol integer rounding can introduce local peaks, so this is a bounded heuristic.
template<class QuoteFn>
SizeQuote refine_size(std::span<const Amount> sorted_unique_sizes, std::size_t best_grid_index,
                      SizeQuote best_grid, unsigned budget, QuoteFn&& output_at) {
    if (budget == 0 || sorted_unique_sizes.size() < 2) return best_grid;
    if (best_grid_index >= sorted_unique_sizes.size() || sorted_unique_sizes[best_grid_index] != best_grid.input) {
        throw std::invalid_argument("invalid size-search incumbent");
    }

    SizeQuote best = best_grid;
    Amount lower = best_grid_index == 0 ? best.input : sorted_unique_sizes[best_grid_index - 1];
    Amount upper = best_grid_index + 1 == sorted_unique_sizes.size() ? best.input : sorted_unique_sizes[best_grid_index + 1];
    const unsigned limit = std::min(budget, max_size_refinements);
    for (unsigned index = 0; index < limit; ++index) {
        const Amount left_width = best.input - lower;
        const Amount right_width = upper - best.input;
        if (left_width <= 1 && right_width <= 1) break;

        const bool probe_left = left_width >= right_width;
        const Amount input = probe_left ? lower + left_width / 2 : best.input + right_width / 2;
        const SizeQuote candidate{input, output_at(input)};
        if (better_size_quote(candidate, best)) {
            if (probe_left) upper = best.input;
            else lower = best.input;
            best = candidate;
        } else if (probe_left) {
            lower = input;
        } else {
            upper = input;
        }
    }
    return best;
}

}  // namespace arb
