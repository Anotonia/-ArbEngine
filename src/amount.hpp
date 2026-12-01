#pragma once

#include <algorithm>
#include <cstdint>
#include <stdexcept>
#include <string>
#include <string_view>

namespace arb {

using U = std::uint64_t;
using I = std::int64_t;
using Amount = unsigned __int128;
inline constexpr Amount max_amount = ~Amount{0};
inline constexpr Amount max_pool_reserve = (Amount{1} << 112) - 1;

inline std::string to_decimal(Amount value) {
    std::string digits;
    do {
        digits.push_back(static_cast<char>('0' + value % 10));
        value /= 10;
    } while (value);
    std::reverse(digits.begin(), digits.end());
    return digits;
}

inline Amount parse_amount(std::string_view text) {
    if (text.empty()) throw std::invalid_argument("missing unsigned amount");
    Amount result = 0;
    for (const char digit : text) {
        if (digit < '0' || digit > '9') throw std::invalid_argument("invalid unsigned amount");
        const auto value = static_cast<unsigned>(digit - '0');
        if (result > (max_amount - value) / 10) throw std::out_of_range("amount exceeds uint128");
        result = result * 10 + value;
    }
    return result;
}

Amount quote(Amount in, Amount reserve_in, Amount reserve_out, U fee_bps);

}  // namespace arb
