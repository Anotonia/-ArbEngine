# ArbEngine v0.3.8

C++20 read-only Ethereum V2 arbitrage research engine. The runtime captures block-hash-anchored snapshots with bounded HTTP recovery and WebSocket newHeads wakeups. A separate worker evaluates newly completed research windows as the archive grows. Stress replay reprices frozen shadow candidates against later canonical snapshots. The repository preserves the imported C++ baseline at tag `v0.3.0`.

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

Each capture creates a new archive with owner-only permissions. Each accepted row anchors pool token ordering and V2 reserves to the same header hash. The adapter rereads the canonical header before admission. The default capture stops on gaps and RPC errors. Conflicting heads, stale data, chain ID mismatches and invalid RPC payloads also stop recovery-enabled runs. Existing rows remain available for diagnosis and replay.

### Recover from a short interruption

Configure `ARBENGINE_WS_URL` to an optional WSS Ethereum newHeads endpoint. HTTP continues to establish chain identity, canonical headers and coherent reserves. A notification wakes the HTTP reader. A quiet or interrupted WebSocket falls back to HTTP polling while the client reconnects. WebSocket support requires libcurl headers ≥ 7.86 and a WebSocket-enabled runtime.

```sh
./build/arbengine --mode shadow --config fixtures/ethereum-weth-usdc-v2.json \
  --archive recovered-market.jsonl --blocks 100 --poll-ms 500 --timeout-ms 1800000 \
  --max-backfill 2 --rpc-retries 3 > recovered-shadow.jsonl
```

- `--max-backfill` allows 0–32 missing heights. The reader verifies parent hashes through the current tip, obtains selected reserves at their block hashes, and rechecks the tip before publishing the recovered rows. Capture still enforces the configured `MaxAgeMS`.
- `--rpc-retries` allows 0–10 consecutive retries for temporary HTTP or transport errors. The next attempt revalidates the chain ID and repeats the read from the last accepted block. The archive never receives an incomplete range from a failed RPC attempt.
- Live output adds `capture_path` and `shadow_feed` records for backfill, retry, fallback and reconnection. Replay keeps the v1 archive and recomputes the same decision from admitted snapshots. The default capture creates a new archive. Explicit `--resume-archive` continues an existing one within the configured age and gap limits.

`core_ns` measures route evaluation and reserve application. `acquisition_ns` measures RPC polling and validation for the admitted block. `observation_age_ms` is measured from the reported block timestamp. Replay uses the original observation time and recomputes the decision. It does not recompute the remote acquisition latency.

Candidate output is a typed unsigned analysis plan. Each leg is requoted from the same snapshot. The estimate uses the EIP-1559 next-block base fee upper bound, a configured tip, gas units and optional extra cost. Quote exactness covers the V2 constant-product formula and configured pool fee. EVM simulation, inclusion, failed-transaction costs and realized P&L remain separate acceptance gates. All candidates have `executable=false`, and the CLI emits `execution_enabled=false`.

The endpoint-snapshot label describes the transport. Independently comparing canonical headers and states against a second provider is required for a stronger mainnet evidence claim. The loopback fixture runs with synthetic values and is labeled `loopback_fixture`.

## Compare search cost and modeled value

`SizeRefinements` allows 0–32 extra integer size probes per route. It retains the best grid quote and searches within the configured `Sizes` envelope. Local refinement is a heuristic under integer rounding. `ReuseQuotes` reuses a route's gross quote when every reserve on the route is unchanged. Current block cost and minimum net are applied to every reused quote. Both options default to off.

```sh
python3 tools/compare_policies.py --engine build/arbengine --config market.json --archive market-blocks.jsonl --refinements 1 --runs 5
```

The comparer runs fixed and refined policies with the cache both off and on. It verifies all four used the same archive, independently requotes reported candidates and checks that cache settings preserve economic decisions. It reports leg quotes, cache hits, core latency percentiles and modeled net, including the first block of each unchanged-reserve episode. This episode measure limits repeat counting. A modeled opportunity has no implied fill or realized P&L.

```sh
python3 tests/run_quant_fixture.py build/arbengine build/quant-fixture
python3 tools/compare_policies.py --engine build/arbengine --config build/quant-fixture/market.json --archive build/quant-fixture/snapshots.jsonl --refinements 1 --runs 5
```

The fixture uses extreme synthetic liquidity, spread, grid and gas assumptions to exercise missed opportunities and fee rejection. The acceptance report records the equal-budget fixed grids alongside the adaptive frontier.

## Stress an observed candidate

`stress` freezes the origin path, input, minimum output and fee cap, then prices that same path against the exact target-height snapshot. Configured gas units, the next observed state's base fee, the capped priority fee and extra cost are charged in the model. The recorded origin observation time plus modeled decision latency must precede the target block timestamp. The original one-block fee cap stays frozen for longer horizons.

```sh
./build/arbengine --mode stress --config market.json --archive market-blocks.jsonl \
  --horizon-blocks 1 --slippage-bps 50 --decision-latency-ms 250
python3 tools/compare_survival.py --engine build/arbengine --config market.json \
  --archive market-blocks.jsonl --horizons 1,2,4 --slippage-bps 50,200 --decision-latency-ms 0,250,15000
```

The report matches origin candidates across scenarios and independently checks the exact origin and target quotes. Results include observed targets, end-of-archive censors, failure causes, net retained on the common target window and the first block in each equal-reserve episode. A missing successor within the archive causes a validation error. Valid candidates at the tail are counted as censored.

Target reserves represent the end of the target block. Timing tests compare timestamps and do not infer builder deadlines or knowledge of that block's reserves before it occurred. Slippage-rejected quotes can retain diagnostic net amounts, and the feasible-net aggregate counts only modeled survivors. The study does not simulate transaction ordering, contract execution, reverts, builder competition, gas consumed or fills.

## Quant Workbench

Launch the local workbench after compiling the engine. The overview includes 18 validated scenarios with a shared observable target window, first-of-reserve-episode views, a rejection breakdown and exact raw-amount CSV exports. Quote efficiency shows the matched cache and sizing tests from v0.3.3.

```sh
python3 -m console.workbench --engine build/arbengine
```

Open [the local workbench](http://127.0.0.1:8765) on the same machine. Recompute runs the C++ stress command and the independent integer verifier. The default source is the included synthetic archive. To use your own v1 snapshots, supply both `--config market.json` and `--archive market-blocks.jsonl`. Each session verifies the archive and config at startup and checks them again before each run. Source labels describe the archive's declared provenance.

Add `--export ArbEngine-Quant-Workbench.html` to generate a single offline file with current verified results. An exported file supports scenario comparisons, filters, drill-down and CSV. Treat the export as a copy of the archived evidence it contains.

The server binds to loopback. Its read-only replay endpoint is limited to the scenario parameters and trusted paths selected at launch.

## Strategy batches

The workbench's strategy page runs a two-generation tournament. The first generation varies grids, route depth and minimum net inside the configured market envelope. The second uses survivor sizes or margins observed in training. Each candidate is ranked by target-block modeled net per 100 observable training origins, reserve-episode modeled net, and exact leg quotes. Only the frozen champion and the configured baseline see the separate holdout archive. Results enter a review shortlist.

```sh
python3 tools/strategy_batch.py --engine build/arbengine --config market.json --archive market-blocks.jsonl --max-candidates 18 --workers 2
./build/arbengine --mode stress-batch --config market.json --archive market-blocks.jsonl --horizons 1,2,4 --slippages 50,200 --latencies 0,250,15000
```

The native batch streams all scenarios through one archive read and one origin selection. It shares target repricing across slippage and latency settings for the same origin and target. Work counters separate logical assessments, physical assessments and net quote reuse. The last JSONL record is the batch summary. Batch repricing latency on individual scenario rows refers to the shared calculation. The workbench uses the batched route for its 18-scenario catalog and verifies every scenario independently. Strategy jobs use one stress process per strategy and bound the number of concurrent jobs.

See [v0.3.6 acceptance](evidence/v0.3.6/ACCEPTANCE.md) for reproduction and limits.

## Rolling strategy evolution

The evolution runner preserves the current research policy and generates challengers from earlier outcomes. The default windows use 72 blocks for candidate generation followed by 36 unseen blocks. Each new holdout starts after the previous holdout. The configured baseline, current research policy, and frozen challenger all run on the same holdout.

The same challenger must improve twice in consecutive holdouts. It must preserve modeled net both across all observable origins and across distinct reserve episodes, preserve the number of surviving opportunities, and stay within the current policy's measured quote work. When the current policy's economic results deteriorate against the configured baseline, research reverts to that baseline and the next round explores wider sizes and alternative route depths within the configured envelope.

```sh
python3 tools/evolution_loop.py --engine build/arbengine --config market.json --archive market-blocks.jsonl --state research-state.json
python3 -m console.workbench --engine build/arbengine --config market.json --archive market-blocks.jsonl --evolution-state research-state.json
```

Rerun the CLI after appending a complete window. The runner checks the archived prefix, config, engine, and settings against its local ledger before continuing. Use a fresh checkpoint for a different engine or config. The workbench uses the inputs present at launch, so restart it after the archive grows. Its default evolution tab shows the synthetic regression fixture. Providing a local checkpoint enables the advance button. Order submission and strategy activation are disabled.

### Run evolution alongside shadow capture

Start the research worker in a separate process. It waits for the archive to appear and starts evaluation when a full train and holdout window is available. It copies a verified complete prefix at evaluation time, so capture can keep appending while research runs. The worker resumes its checkpoint on restart and emits JSONL transitions and elapsed times. Use `--once` to process at most one bounded batch.

```sh
python3 tools/shadow_evolution.py --engine build/arbengine \
  --config fixtures/ethereum-weth-usdc-v2.json --archive market-blocks.jsonl \
  --state research-state.json --poll-ms 250
```

In the capture process, use the normal `--archive` command for a new file and the following form for an existing file. Run both capture commands with the same market configuration. `--blocks` counts newly admitted blocks.

```sh
./build/arbengine --mode shadow --config fixtures/ethereum-weth-usdc-v2.json \
  --resume-archive market-blocks.jsonl --blocks 100 --max-backfill 2 --rpc-retries 3 \
  --timeout-ms 1800000 >> shadow-decisions.jsonl
```

Resume holds an exclusive writer lock, validates the stored rows and checks the final header and reserves against the configured RPC endpoint. A partial final row, inconsistent anchor, or out-of-policy gap halts capture. The worker waits for a newline before counting a partial row. Replacing the archive halts research. Sealing the next batch detects rewrites of the observed prefix. Each study inherits the existing archive, block and checkpoint limits.

## Delivery evidence

- [Engineering dependencies and gates](docs/DELIVERY.md)
- [v0.3.8 shadow evolution acceptance](evidence/v0.3.8/ACCEPTANCE.md)
- [v0.3.7 strategy evolution acceptance](evidence/v0.3.7/ACCEPTANCE.md)
- [v0.3.6 strategy batch acceptance](evidence/v0.3.6/ACCEPTANCE.md)
- [v0.3.4-rc.1 acceptance](evidence/v0.3.4/ACCEPTANCE.md)
- [v0.3.3-rc.1 acceptance](evidence/v0.3.3/ACCEPTANCE.md)
- [v0.3.2-rc.1 acceptance](evidence/v0.3.2/ACCEPTANCE.md)
- [v0.3.1-rc.1 acceptance](evidence/v0.3.1/ACCEPTANCE.md)
- [Geth WebSocket heads](https://geth.ethereum.org/docs/interacting-with-geth/rpc/pubsub)
- [Ethereum JSON-RPC](https://ethereum.org/en/developers/docs/apis/json-rpc/)
- [EIP-1898 canonical block references](https://eips.ethereum.org/EIPS/eip-1898)
- [EIP-1559 fee formula](https://eips.ethereum.org/EIPS/eip-1559)
- [Uniswap V2 pricing](https://developers.uniswap.org/docs/protocols/v2/concepts/pricing)
- [Uniswap V2 sample pair](https://etherscan.io/address/0xb4e16d0168e52d35cacd2c6185b44281ec28c9dc)
- [SushiSwap V2 sample pair](https://www.sushi.com/ethereum/pool/v2/0x397ff1542f962076d0bfe58ea045ffa2d347aca0)
