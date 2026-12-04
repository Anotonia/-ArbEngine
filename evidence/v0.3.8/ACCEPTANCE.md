# ArbEngine v0.3.8 shadow capture and automatic research

The Release build used GCC 14.2, C++20 and `-O3 -DNDEBUG -Werror`. The Make test suite passed, including 80 Python tests, C++ core and execution tests, and 12,509 deterministic quote checks against the independent integer reference. A separate undefined-behavior sanitizer build passed all eight new end-to-end loopback tests.

## End-to-end result

The continuously running research worker polled its source every 50 ms. The C++ process acquired 15 blocks through a localhost Ethereum JSON-RPC fixture, closed, and resumed twice. The fixture used 12 training blocks, four holdout blocks and up to eight candidates.

| Complete archive | Worker action | Holdout | Snapshot and dispatch | Evaluation |
|---|---|---|---:|---:|
| 15 blocks | Wait | — | — | — |
| 16 blocks | Automatically record round 1 | 8213–8216 | 0.548 ms | 78.9 ms |
| 20 blocks | Automatically record round 2 | 8217–8220 | 0.350 ms | 81.2 ms |

Over 20 captured blocks, the median C++ core calculation was 11.1 µs and the maximum was 71.1 µs. Core timing excludes network acquisition. Snapshot and dispatch timing starts at the worker poll that observes the completed window. Evaluation includes strategy replay, integer verification and checkpoint I/O. Both holdouts had no qualifying signal on the compressed-time fixture. The worker preserved the baseline, and an unchanged restart wrote no new rounds.

The tests cover exact continuity on resume, the second-writer lock, anchor reorganization, reserve mismatch, duplicate or incomplete records, bounded backfill, and detection of a changed archive prefix. RPC assertions allow only chain ID, block lookup and block-hash-anchored pool calls. Strategy activation and transaction submission stayed disabled.

The data came from a synthetic RPC fixture. Mainnet acquisition, live latency and economic performance still require a configured Ethereum RPC endpoint. The worker inherits the rolling study limits of 64 MiB per archive, 10,000 blocks and a 48 MiB checkpoint reader. Local CMake execution was unavailable. The test target is included in the repository's existing CMake CI matrix.

## Reproduce

```sh
make -j4 all
make check
python3 tests/test_shadow_evolution.py build/arbengine
```

- [Release build](build-release.txt)
- [Full Release test output](tests-release.txt)
- [Continuous worker and timing JSON](loopback-run.json)
- [UBSan build and loopback output](ubsan.txt)
