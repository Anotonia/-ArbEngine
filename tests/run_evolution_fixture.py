"""Reproduce regular evolution, idempotent restart and synthetic liquidity regime shift."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from time import perf_counter_ns

from rpc_fixture import Block
from run_quant_fixture import snapshot


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "evidence" / "v0.3.4" / "survival"
SCRIPT = ROOT / "tools" / "evolution_loop.py"


def run(engine, archive, state):
    started = perf_counter_ns()
    report = subprocess.check_output([
        sys.executable, str(SCRIPT), "--engine", str(engine), "--config", str(FIXTURE / "market.json"),
        "--archive", str(archive), "--state", str(state),
    ], timeout=60)
    return json.loads(report), perf_counter_ns() - started


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def drift_archive(path, history, preserved):
    lines = history.read_bytes().splitlines(keepends=True)
    tail = json.loads(lines[preserved - 1])
    target = lines[:preserved]
    for offset in range(1, 73):
        row = snapshot(Block(tail["block_height"] + offset, tail["block_timestamp_ms"] // 1000 + 12 * offset,
                             ratio=1080, base_fee=25_000_000_000))
        for pool in row["updates"]:
            for key in ("ra_raw", "rb_raw"):
                pool[key] = str(int(pool[key]) // 10_000)
        target.append(json.dumps(row).encode() + b"\n")
    path.write_bytes(b"".join(target))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("engine", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    engine = args.engine.resolve(strict=True)
    history = FIXTURE / "snapshots.jsonl"
    with tempfile.TemporaryDirectory(prefix="arb-evolution-fixture-") as directory:
        root = Path(directory)
        state = root / "state.json"
        report, first_ns = run(engine, history, state)
        before = state.read_bytes()
        same, unchanged_ns = run(engine, history, state)
        if same["new_epochs"] or before != state.read_bytes():
            raise RuntimeError("unchanged archive repeated an evolution round")
        preserved = report["identity"]["train_blocks"] + len(report["epochs"]) * report["identity"]["holdout_blocks"]
        drift = root / "drift.jsonl"
        drift_archive(drift, history, preserved)
        resumed, drift_ns = run(engine, drift, state)
        e = resumed["epochs"]
        if e[:4] != report["epochs"] or e[4]["decision"] != "fallback_baseline" or e[5]["exploration"] != "broaden":
            raise RuntimeError("unexpected holdout or drift decision")
        ledger = json.loads(state.read_bytes())
        recipes = {row["policy"]["recipe"] for row in ledger["epochs"][5]["report"]["training"]}
        if not {"incumbent_wide_size_quartiles", "incumbent_alternate_route_depth"} & recipes:
            raise RuntimeError("feedback did not change explored candidates")
        write_json(args.output / "walk-forward-report.json", report)
        write_json(args.output / "drift-report.json", resumed)
        write_json(args.output / "evolution-timing.json", {
            "initial_4_rounds_ns": first_ns, "unchanged_resume_ns": unchanged_ns,
            "resume_2_drift_rounds_ns": drift_ns, "unchanged_rounds_recomputed": same["new_epochs"],
            "preserved_blocks_before_drift": preserved, "scope": "local_cli_wall_including_replay_and_validation",
        })
        print("PASS 4 rounds, idempotent restart, rollback on liquidity shift and broadened exploration")


if __name__ == "__main__":
    main()
