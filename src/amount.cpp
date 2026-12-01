#include "amount.hpp"

#include <array>
#include <limits>
#include <memory>

#include <openssl/bn.h>

namespace arb {
namespace {

using Bytes = std::array<unsigned char, sizeof(Amount)>;

Bytes encode(Amount value) {
    Bytes bytes{};
    for (auto it = bytes.rbegin(); it != bytes.rend(); ++it) {
        *it = static_cast<unsigned char>(value);
        value >>= 8;
    }
    return bytes;
}

class QuoteScratch {
public:
    QuoteScratch() : context_(BN_CTX_new(), BN_CTX_free) {
        if (!context_) throw std::bad_alloc();
        BN_CTX_start(context_.get());
        input_ = BN_CTX_get(context_.get());
        reserve_in_ = BN_CTX_get(context_.get());
        reserve_out_ = BN_CTX_get(context_.get());
        numerator_ = BN_CTX_get(context_.get());
        denominator_ = BN_CTX_get(context_.get());
        quotient_ = BN_CTX_get(context_.get());
        if (!quotient_) throw std::bad_alloc();
    }

    ~QuoteScratch() { BN_CTX_end(context_.get()); }

    Amount calculate(Amount input, Amount rin, Amount rout, U retained_bps) {
        const auto encoded_input = encode(input);
        const auto encoded_in = encode(rin);
        const auto encoded_out = encode(rout);
        if (!BN_bin2bn(encoded_input.data(), encoded_input.size(), input_) ||
            !BN_bin2bn(encoded_in.data(), encoded_in.size(), reserve_in_) ||
            !BN_bin2bn(encoded_out.data(), encoded_out.size(), reserve_out_) ||
            !BN_mul_word(input_, retained_bps) ||
            !BN_mul_word(reserve_in_, 10000) ||
            !BN_add(denominator_, reserve_in_, input_) ||
            !BN_mul(numerator_, input_, reserve_out_, context_.get()) ||
            !BN_div(quotient_, nullptr, numerator_, denominator_, context_.get())) {
            throw std::runtime_error("wide quote arithmetic failed");
        }
        Bytes bytes{};
        if (BN_bn2binpad(quotient_, bytes.data(), bytes.size()) != static_cast<int>(bytes.size())) {
            throw std::runtime_error("quote result exceeds uint128");
        }
        Amount result = 0;
        for (const auto byte : bytes) result = (result << 8) | byte;
        return result;
    }

private:
    std::unique_ptr<BN_CTX, decltype(&BN_CTX_free)> context_;
    BIGNUM* input_;
    BIGNUM* reserve_in_;
    BIGNUM* reserve_out_;
    BIGNUM* numerator_;
    BIGNUM* denominator_;
    BIGNUM* quotient_;
};

}  // namespace

Amount quote(Amount in, Amount reserve_in, Amount reserve_out, U fee_bps) {
    if (!in || !reserve_in || !reserve_out || fee_bps >= 10000) return 0;
    const U retained_bps = 10000 - fee_bps;
    if ((in | reserve_in | reserve_out) <= std::numeric_limits<U>::max()) {
        U adjusted;
        U scaled_reserve;
        U denominator;
        U numerator;
        if (!__builtin_mul_overflow(static_cast<U>(in), retained_bps, &adjusted) &&
            !__builtin_mul_overflow(static_cast<U>(reserve_in), U{10000}, &scaled_reserve) &&
            !__builtin_add_overflow(adjusted, scaled_reserve, &denominator) &&
            !__builtin_mul_overflow(adjusted, static_cast<U>(reserve_out), &numerator)) {
            return numerator / denominator;
        }
    }
    Amount adjusted;
    Amount scaled_reserve;
    Amount denominator;
    Amount numerator;
    if (!__builtin_mul_overflow(in, Amount(retained_bps), &adjusted) &&
        !__builtin_mul_overflow(reserve_in, Amount{10000}, &scaled_reserve) &&
        !__builtin_add_overflow(adjusted, scaled_reserve, &denominator) &&
        !__builtin_mul_overflow(adjusted, reserve_out, &numerator)) {
        return numerator / denominator;
    }
    thread_local QuoteScratch scratch;
    return scratch.calculate(in, reserve_in, reserve_out, retained_bps);
}

}  // namespace arb
