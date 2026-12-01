#!/usr/bin/env python3
"""Capture reproducible, synthetic HTTP gap recovery and WebSocket fallback evidence."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import time

from rpc_fixture import Block, RpcFixture
from run_fixture import measure, observations
from test_live import make_config
from ws_fixture import Script, WsFixture, head_hint


def write_jsonl(path, records):
    with path.open("w", encoding="utf-8") as output:
        for record in records:
            output.write(json.dumps(record, sort_keys=True) + "\n")


def decisions(rows):
    comparable = ("block_height", "block_hash", "candidate", "cost_model", "decision",
                  "execution_enabled", "realized_pnl", "data_evidence")
    return [tuple(row[key] for key in comparable) for row in rows]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("output", type=Path, help="a new or empty output directory")
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        parser.error("output directory must be empty")

    config = output / "market.json"
    config.write_text(json.dumps(make_config(), indent=2) + "\n", encoding="utf-8")
    archive = output / "snapshots.jsonl"

    count = 20
    now = int(time.time())
    blocks = [Block(1201 + index, now - count - 2 + index, ratio=1300 if index % 2 == 0 else 1000)
              for index in range(count)]
    # Force two missing ranges, at least one repeated head, and a transient failure
    # after the recovery range has been planned but before it is safe to publish.
    polled = [blocks[0], blocks[0], blocks[3], *blocks[4:11], *blocks[13:]]
    withheld = [*blocks[1:3], *blocks[11:13]]
    failures = {("batch", blocks[2].hash): [503]}
    unrelated_hint = head_hint(Block(9900, now - 1))
    command = [str(binary), "--config", str(config), "--archive", str(archive)]
    with RpcFixture(polled, pinned_blocks=withheld, http_failures=failures) as http, \
            WsFixture([Script(close=True), Script(hints=(unrelated_hint,), split=True)]) as websocket:
        live, duration = measure(
            [
                *command, "--mode", "shadow", "--rpc-url", http.url, "--ws-url", websocket.url,
                "--blocks", str(count), "--poll-ms", "35", "--timeout-ms", "12000",
                "--max-backfill", "5", "--rpc-retries", "2",
            ],
            output / "shadow.jsonl",
        )
    replay, replay_duration = measure([*command, "--mode", "replay"], output / "replay.jsonl")
    ticks = [row for row in live if row["record"] == "shadow_tick"]
    events = [row for row in live if row["record"] == "shadow_feed"]
    event_counts = Counter(row["event"] for row in events)
    expected_events = Counter(rpc_retry=1, backfill=2, ws_fallback=1, ws_reconnected=1)
    if event_counts != expected_events:
        raise RuntimeError(f"unexpected recovery evidence {event_counts}")
    if [row["block_hash"] for row in ticks] != [block.hash for block in blocks]:
        raise RuntimeError("shadow contained missing, duplicate, or unrelated block hashes")
    if decisions(ticks) != decisions(replay):
        raise RuntimeError("archive replay changed the decision evidence")
    if http.violations or websocket.violations:
        raise RuntimeError(f"fixture protocol violation: {http.violations + websocket.violations}")
    if any(row["execution_enabled"] is not False or row["realized_pnl"] is not None for row in live + replay):
        raise RuntimeError("unsupported execution reported by a shadow run")
    if any(row["data_evidence"] != "loopback_fixture" for row in ticks):
        raise RuntimeError("fixture provenance mismatch")

    write_jsonl(output / "http-requests.jsonl", http.observations)
    write_jsonl(output / "ws-subscriptions.jsonl", websocket.subscriptions)
    summary = {
        "evidence": "synthetic_loopback",
        "binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
        "blocks": len(ticks),
        "replay_decisions_equal": True,
        "head_polls": http.head_polls,
        "http_methods": dict(Counter(method for method, _ in http.calls)),
        "http_rejections": http.http_rejections,
        "ws_subscriptions": len(websocket.subscriptions),
        "feed_events": dict(event_counts),
        "capture_paths": dict(Counter(row["capture_path"] for row in ticks)),
        "candidates": sum(row["candidate"] is not None for row in ticks),
        "recovery_ns": [row["recovery_ns"] for row in events if row["event"] == "backfill"],
        "shadow_core_ns": observations(ticks, "core_ns"),
        "snapshot_acquisition_ns": observations(ticks, "acquisition_ns"),
        "shadow_wall_ns": duration,
        "replay_wall_ns": replay_duration,
        "execution_enabled": False,
        "realized_pnl": None,
    }
    encoded = json.dumps(summary, indent=2, sort_keys=True) + "\n"
    (output / "summary.json").write_text(encoded, encoding="utf-8")
    print(encoded, end="")


if __name__ == "__main__":
    main()
