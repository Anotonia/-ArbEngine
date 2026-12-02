"""Measure equal 18-scenario outputs with one C++ pass versus 18 C++ passes."""
import argparse
import itertools
import json
from pathlib import Path
import statistics
import subprocess
from time import perf_counter_ns


def measure(commands):
    start = perf_counter_ns()
    for command in commands:
        subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       check=True, timeout=30)
    return perf_counter_ns() - start


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=9, choices=range(3, 21))
    args = parser.parse_args()
    base = [str(args.engine.resolve()), "--config", str(args.config), "--archive", str(args.archive)]
    matrix = ([1, 2, 4], [50, 200], [0, 250, 15000])
    singles = [
        base + ["--mode", "stress", "--horizon-blocks", str(h), "--slippage-bps", str(s),
                "--decision-latency-ms", str(d)] for h, s, d in itertools.product(*matrix)
    ]
    batch = base + ["--mode", "stress-batch"]
    runs = {"sequential_ns": [], "batched_ns": []}
    measure(singles)
    measure([batch])
    for iteration in range(args.rounds):
        order = [("sequential_ns", singles), ("batched_ns", [batch])]
        if iteration % 2:
            order.reverse()
        for name, commands in order:
            runs[name].append(measure(commands))
    lines = subprocess.check_output(batch, timeout=30).splitlines()
    result = json.loads(lines[-1])
    if result["record"] != "shadow_stress_batch_summary" or result["scenarios"] != len(singles):
        raise ValueError("unverified batch summary")
    print(json.dumps({
        "method": "interleaved_wall_measurements_including_process_start_and_serialization",
        "runs": runs, "medians_ns": {key: int(statistics.median(values)) for key, values in runs.items()},
        "subprocesses_per_matrix": {"sequential": len(singles), "batched": 1},
        "batch_summary": result,
    }, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
