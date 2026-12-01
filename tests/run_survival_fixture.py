#!/usr/bin/env python3
"""Generate a deterministic block-end archive for shadow quote survival studies."""

import argparse
import hashlib
import json
from pathlib import Path

from rpc_fixture import Block
from run_quant_fixture import snapshot
from run_recovery_fixture import write_jsonl
from test_live import make_config


BLOCKS = 240
FIRST_TIMESTAMP = 1_800_000_000
POOL_RATIO = (1010, 1010, 1008, 999, 987, 987, 986, 1000, 1017, 1014, 1011, 1002)
FEE_CHANGE_BPS = (1000, 1200, 900, 600, 0, -800, -1000, -1000, -1100, -400, 200, 300)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    output = args.output
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        parser.error("output directory must be empty")

    market = make_config()
    market["Sizes"] = [str(n) for n in (10**16, 10**17, 10**18, 5 * 10**18, 25 * 10**18)]
    market["MinNet"] = str(500_000_000_000_000)
    market["ReuseQuotes"] = True
    config_path = output / "market.json"
    config_path.write_text(json.dumps(market, indent=2) + "\n", encoding="utf-8")

    records = []
    fee = 25 * 10**9
    for index in range(BLOCKS):
        step = index % len(POOL_RATIO)
        if index:
            fee += fee * FEE_CHANGE_BPS[step] // 10000
        # Both repeated and disjoint reserve episodes are intentional.
        ratio = POOL_RATIO[step]
        if index // len(POOL_RATIO) % 4 == 2:
            ratio = 2000 - ratio
        block = Block(4001 + index, FIRST_TIMESTAMP + 12 * index, ratio=ratio, base_fee=fee)
        row = snapshot(block)
        observed_delay_ms = (300, 650, 11_920, 700, 450, 11_920)[index % 6]
        row["observed_ms"] = row["block_timestamp_ms"] + observed_delay_ms
        records.append(row)

    archive = output / "snapshots.jsonl"
    write_jsonl(archive, records)
    manifest = {
        "dataset": "generated_synthetic_block_end_snapshots",
        "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "blocks": len(records),
        "block_interval_ms": 12000,
        "max_observation_delay_ms": 11920,
        "max_adjacent_fee_shift_bps": max(map(abs, FEE_CHANGE_BPS)),
        "actual_market_data": False,
        "execution_enabled": False,
        "realized_pnl": None,
    }
    (output / "fixture.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
