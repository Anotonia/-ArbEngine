#!/usr/bin/env python3
"""Generate synthetic V2 archive regimes and verify the coarse C++ replay."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import subprocess

from rpc_fixture import BASE_FEE, BLOCK_GAS_LIMIT, CHAIN_ID, POOL_A, POOL_B, WEI, Block
from run_fixture import measure, observations
from run_recovery_fixture import write_jsonl
from test_live import make_config, quote, read_jsonl


COUNT = 240
START = 1_800_000_000
GRID = (1, 200_000 * WEI)
STRESS_BASE_FEE = 100_000_000_000_000_000
PATTERN = (
    ("interior_gap", 1200, BASE_FEE),
    ("fee_suppression", 1200, STRESS_BASE_FEE),
    ("fee_normalized", 1200, BASE_FEE),
    ("flat", 1000, BASE_FEE),
    ("flat_unchanged", 1000, BASE_FEE),
    ("coarse_gain", 1300, BASE_FEE),
    ("coarse_gain_unchanged", 1300, BASE_FEE),
    ("coarse_fee_suppression", 1300, STRESS_BASE_FEE),
    ("coarse_fee_normalized", 1300, BASE_FEE),
    ("narrow_interior_gap", 1160, BASE_FEE),
    ("narrow_unchanged", 1160, BASE_FEE),
    ("flat_fee_pressure", 1000, STRESS_BASE_FEE),
)


def snapshot(block):
    timestamp_ms = block.timestamp * 1000
    updates = []
    for pool in (POOL_A, POOL_B):
        ra, rb = block.reserves(pool)
        updates.append({"id": pool, "ra_raw": str(ra), "rb_raw": str(rb)})
    return {
        "record": "arb_snapshot",
        "version": 1,
        "data_evidence": "loopback_fixture",
        "chain_id": CHAIN_ID,
        "block_height": block.height,
        "block_hash": block.hash,
        "parent_hash": block.parent_hash,
        "block_timestamp_ms": timestamp_ms,
        "base_fee_raw": str(block.base_fee),
        "gas_limit": BLOCK_GAS_LIMIT,
        "observed_ms": timestamp_ms + 500,
        "acquisition_ns": 0,
        "updates": updates,
    }


def modeled_net(block, inputs, config):
    a_usdc, a_weth = block.reserves(POOL_A)
    b_usdc, b_weth = block.reserves(POOL_B)
    fee_per_gas = block.base_fee + block.base_fee // 8 + int(config["PriorityFee"])
    cost = int(config["GasUnits"]) * fee_per_gas + int(config["ExtraCost"])
    best = None
    for amount in inputs:
        outputs = (
            quote(quote(amount, a_weth, a_usdc), b_usdc, b_weth),
            quote(quote(amount, b_weth, b_usdc), a_usdc, a_weth),
        )
        output = max(outputs)
        gain = output - amount - cost
        if gain >= int(config["MinNet"]) and (best is None or gain > best[2]):
            best = (amount, output, gain)
    return best


def verify_coarse(rows, blocks, config):
    if len(rows) != len(blocks):
        raise RuntimeError("replay record count differs from generated archive")
    for row, block in zip(rows, blocks):
        if (row["block_hash"] != block.hash or row["data_evidence"] != "loopback_fixture" or
                row["execution_enabled"] is not False or row["realized_pnl"] is not None):
            raise RuntimeError(f"unexpected coarse replay record at height {block.height}")
        candidate = row["candidate"]
        observed = (tuple(int(candidate[key]) for key in ("input_raw", "output_raw", "net_raw"))
                    if candidate else None)
        if observed != modeled_net(block, GRID, config):
            raise RuntimeError(f"independent integer oracle differs at height {block.height}")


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

    market = make_config()
    market["Sizes"] = [str(value) for value in GRID]
    market_path = output / "market.json"
    market_path.write_text(json.dumps(market, indent=2) + "\n", encoding="utf-8")
    blocks = []
    regimes = Counter()
    for index in range(COUNT):
        regime, ratio, fee = PATTERN[index % len(PATTERN)]
        regimes[regime] += 1
        blocks.append(Block(3001 + index, START + index * 12, ratio=ratio, base_fee=fee))

    archive = output / "snapshots.jsonl"
    write_jsonl(archive, map(snapshot, blocks))
    command = [str(binary), "--mode", "replay", "--config", str(market_path), "--archive"]
    rows, wall_ns = measure([*command, str(archive)], output / "coarse-replay.jsonl")
    verify_coarse(rows, blocks, market)

    stale_archive = output / "stale-archive.jsonl"
    stale = snapshot(blocks[0])
    stale["observed_ms"] += 120_000
    write_jsonl(stale_archive, (stale,))
    rejected = subprocess.run([*command, str(stale_archive)], capture_output=True, text=True, timeout=16)
    (output / "stale-rejection.jsonl").write_text(rejected.stdout, encoding="utf-8")
    stale_rows = read_jsonl(rejected.stdout)
    if (rejected.returncode == 0 or len(stale_rows) != 1 or
            stale_rows[0]["record"] != "shadow_failure" or "stale" not in stale_rows[0]["reason"]):
        raise RuntimeError("stale synthetic row was not rejected by the C++ replay")

    interior_grid = [GRID[0] + (GRID[1] - GRID[0]) * i // 16 for i in range(1, 16)]
    missed = sum(row["candidate"] is None and modeled_net(block, interior_grid, market) is not None
                 for row, block in zip(rows, blocks))
    if missed == 0:
        raise RuntimeError("fixture no longer contains a positive interior missed by the coarse policy")
    work = Counter()
    for row in rows:
        work.update(row["quote_work"])
    summary = {
        "fixture": "generated_synthetic_archive",
        "data_evidence": "loopback_fixture",
        "snapshot_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
        "blocks": len(blocks),
        "regimes": dict(regimes),
        "grid_raw_weth": [str(value) for value in GRID],
        "unchanged_reserve_transitions": sum(a.ratio == b.ratio for a, b in zip(blocks, blocks[1:])),
        "coarse_candidate_blocks": sum(row["candidate"] is not None for row in rows),
        "coarse_missed_positive_interior_blocks": missed,
        "coarse_integer_oracle_agrees": True,
        "stale_replay_exit": rejected.returncode,
        "quote_work": dict(work),
        "replay_core_ns": observations(rows, "core_ns"),
        "replay_wall_ns": wall_ns,
        "execution_enabled": False,
        "realized_pnl": None,
    }
    encoded = json.dumps(summary, indent=2, sort_keys=True) + "\n"
    (output / "summary.json").write_text(encoded, encoding="utf-8")
    print(encoded, end="")


if __name__ == "__main__":
    main()
