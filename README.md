# ArbEngine v0.3.1-rc.1

C++20 read-only Ethereum V2 arbitrage research engine. This iteration adds block-hash-anchored pool snapshots, exact integer quotes, deterministic shadow intents, snapshot replay, and chronological policy evaluation. The repository history preserves the imported C++ v0.3.0 at tag `v0.3.0`.

## Build and verify

Requirements are GCC or Clang on a 64-bit platform with `unsigned __int128`, libcurl ≥ 7.85, libcrypto ≥ 1.1, JsonCpp ≥ 1.9.4 and Python 3 for verification. The local evidence was recorded on Linux with GCC 14.2.

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build --parallel
ctest --test-dir build --output-on-failure
```

The Makefile builds the same targets on workspaces without CMake.

```sh
make -j4
make check
make evidence
./build/arbengine --mode demo
./build/arbengine --mode bench --tokens 100 --events 10000 --hops 3
./build/arbengine --mode stream --config fixtures/config.json
```

The original stream format takes one JSON object per line. Configured amounts and legacy event reserve amounts can use unsigned decimal strings. The legacy output keeps numeric JSON for values up to uint64 and uses decimal strings for larger values. The benchmark measures the legacy incremental synthetic path, excluding RPC, EVM, network and submission.

## Ethereum shadow capture

Use an Ethereum mainnet HTTPS RPC endpoint supporting JSON-RPC batches and EIP-1898 block-hash `eth_call`. Configure `ARBENGINE_RPC_URL` in the operator environment. The sample config contains the Uniswap V2 and SushiSwap V2 USDC/WETH pair contracts. Size, cost and minimum net are configured in raw WETH units. The sample inputs and gas assumptions are research parameters.

```sh
./build/arbengine --mode shadow --config fixtures/ethereum-weth-usdc-v2.json \
  --archive market-blocks.jsonl --blocks 10 --poll-ms 500 --timeout-ms 180000 \
  > shadow-decisions.jsonl

./build/arbengine --mode replay --config fixtures/ethereum-weth-usdc-v2.json \
  --archive market-blocks.jsonl > replay-decisions.jsonl

python3 tools/evolve.py --engine build/arbengine \
  --config fixtures/ethereum-weth-usdc-v2.json --archive market-blocks.jsonl
```

Each capture creates a new archive with owner-only permissions. Each accepted row anchors pool token ordering and V2 reserves to the same header hash. The adapter rereads the canonical header before admission. Gaps, conflicting heads, stale data and unusable RPC responses terminate the run with a nonzero exit. Existing archive rows remain available for diagnosis and replay. A new run starts from a newly verified snapshot. The current feed polls the head and reads full snapshots. WebSocket logs, automated backfill and resynchronization are tracked separately.

`core_ns` measures route evaluation and reserve application. `acquisition_ns` measures RPC polling and validation for the admitted block. `observation_age_ms` is measured from the reported block timestamp. Replay uses the original observation time and recomputes the decision. It does not recompute the remote acquisition latency.

Candidate output is a typed unsigned analysis plan. Each leg is requoted from the same snapshot. The estimate uses the EIP-1559 next-block base fee upper bound, a configured tip, gas units and optional extra cost. Quote exactness covers the V2 constant-product formula and configured pool fee. EVM simulation, inclusion, failed-transaction costs and realized P&L remain separate acceptance gates. All candidates have `executable=false`, and the CLI emits `execution_enabled=false`.

The endpoint-snapshot label describes the transport. Independently comparing canonical headers and states against a second provider is required for a stronger mainnet evidence claim. The loopback fixture runs with synthetic values and is labeled `loopback_fixture`.

## Delivery evidence

- [Engineering dependencies and gates](docs/DELIVERY.md)
- [v0.3.1-rc.1 acceptance](evidence/v0.3.1/ACCEPTANCE.md)
- [Ethereum JSON-RPC](https://ethereum.org/en/developers/docs/apis/json-rpc/)
- [EIP-1898 canonical block references](https://eips.ethereum.org/EIPS/eip-1898)
- [EIP-1559 fee formula](https://eips.ethereum.org/EIPS/eip-1559)
- [Uniswap V2 pricing](https://developers.uniswap.org/docs/protocols/v2/concepts/pricing)
- [Uniswap V2 sample pair](https://etherscan.io/address/0xb4e16d0168e52d35cacd2c6185b44281ec28c9dc)
- [SushiSwap V2 sample pair](https://www.sushi.com/ethereum/pool/v2/0x397ff1542f962076d0bfe58ea045ffa2d347aca0)
