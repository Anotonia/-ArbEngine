# ArbEngine v0.3.0 — C++20 research runtime

C++ is the primary language for the event-driven engine. This release migrates the Go v0.2 core, adds optional four-hop simple cycles and preallocated incremental scratch storage. It is an offline/read-only research prototype; no network adapter, signing, wallet, live order submission or autonomous Agent is implemented. All candidates are explicitly non-executable. The v0.1 Python market-discovery client is not yet ported.

## Build and run
Requires CMake >= 3.16, C++20 compiler (GCC or Clang), and Boost headers (Multiprecision and PropertyTree). On macOS, if needed: `xcode-select --install` and `brew install cmake boost`. Apple Silicon not tested in this release.

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build --parallel
ctest --test-dir build --output-on-failure
./build/arbengine --mode demo
./build/arbengine --mode bench --tokens 100 --events 10000
./build/arbengine --mode bench --tokens 100 --events 10000 --hops 4
./build/arbengine --mode stream --config fixtures/config.json
```

Stream input: one JSON object per line, compatible with v0.2 fields: Seq (starts at 1), AsOfMS (current Unix milliseconds), Reorg (boolean), Updates (array of ID, RA, RB). Example shape (replace AsOfMS with current time): `{"Seq":1,"AsOfMS":0,"Reorg":false,"Updates":[{"ID":"p0-a","RA":100000000,"RB":100000000}]}`. Config uses raw integer units, base-token denomination for Sizes, FixedCost and MinNet; MaxHops defaults to 3, can be 2–4. Caller must ensure authoritative coherent initial state and ordered atomic updates. The JSON parser is not hardened for untrusted feeds. No dynamic gas, execution probability or all-in cost model; configured fixed cost is a placeholder. No V3/V4, stable curves, fee-on-transfer or other unusual token behavior. Raw reserves and amounts limited to uint64; intermediates use checked 128-bit arithmetic or uint256 fallback. Many real pools exceed uint64, so this is not yet chain-ready. Strategy search is bounded enumeration of simple cycles, plus a discrete configured size grid, not discovery of new strategy mechanisms or continuous size optimization.

## Evidence
13 test groups, including 10,000 seeded randomized quote comparisons against arbitrary precision reference; AddressSanitizer/UndefinedBehaviorSanitizer test run; local JSONL stream test. See evidence/. Synthetic performance comparison: 299 pools, 992 routes, 10,000 events, five sizes, three runs per implementation in the same container (sequential, uncontrolled scheduling). C++ median P50 0.752 us, P95 0.796 us, P99 1.063 us; Go medians 22.267, 60.455, 195.763 us. C++ median throughput 1,084,448 events/s, Go 33,331. Both report 92,844 route evaluations and 26,556 positive route evaluations per run; this is not proof of equivalence for every possible input. Measurements exclude feed, serialization, network, EVM simulation and real transaction execution. Comparison combines language and algorithm/data structure changes, not a pure language benchmark. Four-hop run separately: 1776 routes, P99 3.469 us. Synthetic benchmark does not establish a profitable strategy or attainable live capture rate.

## Architecture and next gates
- C++ data plane: verified read-only WebSocket/RPC feeds, block-hash anchored snapshots, replay, resync, telemetry; not yet implemented.
- C++ compute plane: protocol-aware quoting, wider EVM amounts, bounded dynamic route registry; current V2 core is implemented.
- Strategy plane: asynchronous research, hypothesis generation, replay, out-of-sample and shadow validation, versioned strategy registry; not yet implemented. LLM out of hot path.
- Risk/execution plane: independent simulator, signed policy approval, constrained capital and kill switch; not implemented. Separate approval and audit before any live trading.

Sequence gap, stale/future timestamp, duplicate pool update, unknown pool, invalid batch or reorg halts core. Rebuild only from a new verified snapshot. No automatic recovery, durable checkpoint, source authentication or chain-consistency verification yet. Results refer to the best affected route, not a globally maintained ranking.
