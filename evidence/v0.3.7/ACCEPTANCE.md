# ArbEngine v0.3.7 rolling evolution

The runner evaluates one frozen challenger, the current research policy and the configured baseline on every unseen holdout. The research policy can change after two consecutive confirmations for the same challenger. The runner compares total modeled net, modeled net across reserve episodes, surviving openings and actual leg-quote counts. It records the candidate genealogy and decisions in a local checkpoint whose SHA-256 chain is tied to the input archive prefix and the exact binary and config. The chain is a reproducibility check. Each completed round is written atomically, so a restart continues at the first unprocessed complete window.

## Synthetic observations

The initial 240-block archive yielded four non-overlapping 36-block holdouts. The temporary drift archive retains all 216 consumed blocks and introduces a 72-block lower-liquidity regime in the unconsumed portion. Reserves in that segment are 1/10,000 of the reference fixture block reserves. The replay uses a 1-block target horizon, 50 bps slippage and 250 ms assumed processing latency.

| Round | Holdout | Outcome | Surviving openings and leg quotes |
|---|---|---|---|
| 1 | 4073–4108 | First confirmation | 12 / 35 at 120 leg quotes, versus 12 / 35 at 600 for the baseline |
| 2 | 4109–4144 | Same challenger becomes research policy | 12 / 35 at 120 leg quotes, versus 12 / 35 at 600 for the baseline |
| 3–4 | 4145–4180 and 4181–4216 | Research policy retained | Each holdout preserves 12 / 35, at 120 versus 600 leg quotes |
| 5 | 4217–4252 | Revert to configured baseline | Former policy 0 / 35, baseline 35 / 35 |
| 6 | 4253–4288 | Wider search yields a new challenger, awaiting confirmation | Both at 35 / 35. Challenger 8 versus 20 leg quotes and 4.137377 versus 3.394164 WETH modeled net |

In the first four windows the exact aggregate modeled net and the reserve-episode modeled net match the baseline in each window. Round 6 improves modeled net by 21.90%, with 60% fewer leg quotes. These are replay observations on synthetic V2 snapshots. The last two windows have just one distinct reserve episode each. The run provides no realized PnL. Transaction submission and strategy activation are disabled.

On Linux x86-64, GCC 14.2 and AMD EPYC 9V74, a local Release run completed the initial four windows in 1.001 s and the two drift windows in 0.520 s. A restart against unchanged inputs took 95.8 ms and recomputed zero windows. The clock includes process launch, C++ replay, the independent integer verifier and checkpoint I/O.

## Reproduce

```sh
make -j4 all
make check
python3 tests/run_evolution_fixture.py build/arbengine build/evidence/evolution
python3 -m console.workbench --engine build/arbengine --export ArbEngine-Evolution-Workbench.html
```

The Release build with `-O3 -DNDEBUG -Werror` and full Make test suite passed. Eight dedicated evolution tests cover confirmations, leakage boundaries, byte-identical resume versus batch evaluation, idempotency, fallback, unclassified data, tampering and lock contention. Five workbench tests include real local HTTP and checkpoint reload. A Node DOM harness exercised navigation, six-row evolution rendering and the JSON export. Browser visual verification and local CMake verification were unavailable in this environment.

- [Release build](build-release.txt) and [full test output](tests-release.txt)
- [Four-window checkpoint summary](walk-forward-report.json)
- [Six-window liquidity shift summary](drift-report.json)
- [Local timings](evolution-timing.json)
