#!/usr/bin/env python3
"""Capture a reproducible synthetic shadow/replay run and request evidence."""

import argparse
from collections import Counter
import json
from pathlib import Path
import statistics
import subprocess
import time

from rpc_fixture import Block, RpcFixture
from test_live import make_config, read_jsonl


BLOCKS = 20
POLL_MS = 20
SHADOW_TIMEOUT_MS = 12_000


def measure(command, output_path):
    start = time.monotonic_ns()
    run = subprocess.run(command, capture_output=True, text=True, timeout=16, check=False)
    elapsed = time.monotonic_ns() - start
    output_path.write_text(run.stdout, encoding="utf-8")
    if run.returncode:
        raise RuntimeError(f"fixture engine exited with {run.returncode}: {run.stderr.strip()}")
    return read_jsonl(run.stdout), elapsed


def observations(rows, field):
    values = [row[field] for row in rows]
    return {"min": min(values), "median": statistics.median(values), "max": max(values)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("output", type=Path, help="a new or empty output directory")
    args = parser.parse_args()
    engine = args.binary.resolve(strict=True)
    dest = args.output.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    if any(dest.iterdir()):
        parser.error("output directory must be empty")
    market = dest / "fixture-market.json"
    market.write_text(json.dumps(make_config(), indent=2) + "\n", encoding="utf-8")
    archive = dest / "fixture-snapshots.jsonl"
    command = [str(engine), "--config", str(market), "--archive", str(archive)]
    now = int(time.time())
    blocks = [Block(1001 + index, now - BLOCKS + index, ratio=1300 if index % 2 == 0 else 1000)
              for index in range(BLOCKS)]
    # Include a repeated head to make deduplication visible alongside normal polling.
    with RpcFixture([blocks[0], *blocks]) as provider:
        shadow, shadow_ns = measure(
            [*command, "--mode", "shadow", "--rpc-url", provider.url,
             "--blocks", str(BLOCKS), "--poll-ms", str(POLL_MS),
             "--timeout-ms", str(SHADOW_TIMEOUT_MS)],
            dest / "fixture-shadow.jsonl",
        )
    if provider.violations:
        raise RuntimeError(f"fixture received invalid RPC requests: {provider.violations}")
    replay, replay_ns = measure([*command, "--mode", "replay"], dest / "fixture-replay.jsonl")
    with (dest / "fixture-rpc-requests.jsonl").open("w", encoding="utf-8") as handle:
        for item in provider.observations:
            handle.write(json.dumps(item, separators=(",", ":")) + "\n")

    expected_hashes = [block.hash for block in blocks]
    if [row["block_hash"] for row in shadow] != expected_hashes:
        raise RuntimeError("shadow output did not contain every unique fixture block in order")
    fields = ("block_height", "block_hash", "candidate", "cost_model", "decision",
              "execution_enabled", "realized_pnl", "data_evidence")
    if [tuple(row[k] for k in fields) for row in shadow] != [tuple(row[k] for k in fields) for row in replay]:
        raise RuntimeError("archive replay changed the decision evidence")
    expected_decisions = ["none" if i % 2 == 0 else "no_candidate" for i in range(BLOCKS)]
    if [row["decision"] for row in shadow] != expected_decisions:
        raise RuntimeError("shadow did not produce the expected alternating outcome")
    if any(row["execution_enabled"] or row["realized_pnl"] is not None or
           row["data_evidence"] != "loopback_fixture" for row in shadow):
        raise RuntimeError("shadow reported unsupported execution or provenance")
    result = {
        "fixture": "synthetic_loopback",
        "blocks": len(shadow),
        "heads_polled": provider.head_polls,
        "replay_decisions_equal": True,
        "candidates": sum(row["candidate"] is not None for row in shadow),
        "first_modeled_candidate": shadow[0]["candidate"],
        "rpc_requests_by_method": dict(Counter(method for method, _ in provider.calls)),
        "rpc_provider_handling_ns": observations(provider.observations, "provider_handling_ns"),
        "snapshot_acquisition_ns": observations(shadow, "acquisition_ns"),
        "observation_age_ms": observations(shadow, "observation_age_ms"),
        "shadow_core_ns": observations(shadow, "core_ns"),
        "replay_core_ns": observations(replay, "core_ns"),
        "shadow_wall_ns": shadow_ns,
        "replay_wall_ns": replay_ns,
        "execution_enabled": False,
        "realized_pnl": None,
    }
    encoded = json.dumps(result, indent=2) + "\n"
    (dest / "fixture-run.json").write_text(encoded, encoding="utf-8")
    print(encoded, end="")


if __name__ == "__main__":
    main()
