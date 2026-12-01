#!/usr/bin/env python3
"""Independent acceptance tests against a local provider and archive replay."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from rpc_fixture import BASE_FEE, CHAIN_ID, POOL_A, POOL_B, USDC, WEI, WETH
from rpc_fixture import Block, RpcFixture, block_hash


INPUT = 100 * WEI
MIN_NET = WEI
EXTRA_COST = 123
TIP = 10**9
GAS_UNITS = 250_000


def make_config():
    return {
        "ChainID": CHAIN_ID,
        "Base": WETH,
        "Pools": [
            {"Address": pool, "Token0": USDC, "Token1": WETH, "FeeBPS": 30}
            for pool in (POOL_A, POOL_B)
        ],
        "Sizes": [str(INPUT)],
        "MinNet": str(MIN_NET),
        "ExtraCost": str(EXTRA_COST),
        "PriorityFee": str(TIP),
        "GasUnits": GAS_UNITS,
        "MaxAgeMS": 30_000,
        "MaxRoutes": 1000,
        "MaxHops": 3,
    }


def read_jsonl(text):
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def quote(amount, reserve_in, reserve_out):
    adjusted = amount * 997
    return adjusted * reserve_out // (1000 * reserve_in + adjusted)


class ShadowAcceptance(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="arbengine-shadow-acceptance-")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.config = self.directory / "market.json"
        self.archive = self.directory / "blocks.jsonl"
        self.config.write_text(json.dumps(make_config()), encoding="utf-8")
        self.now = int(time.time())

    def run_engine(self, mode, *options):
        result = subprocess.run(
            [str(BINARY), "--mode", mode, "--config", str(self.config),
             "--archive", str(self.archive), *options],
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )
        return result, read_jsonl(result.stdout)

    def run_shadow(self, provider, count):
        with provider:
            result, records = self.run_engine(
                "shadow", "--rpc-url", provider.url,
                "--blocks", str(count), "--poll-ms", "20", "--timeout-ms", "3000",
            )
        self.assertEqual(provider.violations, [], provider.calls)
        self.assertTrue(provider.calls, result.stderr)
        self.assertTrue({m for m, _ in provider.calls} <= RpcFixture.METHODS, provider.calls)
        return result, records

    def snapshots(self):
        return read_jsonl(self.archive.read_text(encoding="utf-8")) if self.archive.exists() else []

    def assert_rejected(self, result, records, *, reason=None, accepted=0):
        self.assertNotEqual(result.returncode, 0, (result.stdout, result.stderr))
        ticks = [row for row in records if row.get("record") == "shadow_tick"]
        self.assertEqual(len(ticks), accepted, (result.stdout, result.stderr))
        self.assertTrue(all(row.get("execution_enabled") is False for row in records), records)
        failures = [row for row in records if row.get("record") == "shadow_failure"]
        self.assertEqual(len(failures), 1, (result.stdout, result.stderr))
        if reason is not None:
            self.assertIn(reason, failures[0]["reason"])
        return failures[0]

    def test_pinned_live_shadow_exact_quote_and_replay(self):
        first = Block(101, self.now - 4)
        second = Block(102, self.now - 2, ratio=1000)
        provider = RpcFixture([first, first, second])
        result, rows = self.run_shadow(provider, 2)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        ticks = [row for row in rows if row.get("record") == "shadow_tick"]
        self.assertEqual([tick["block_height"] for tick in ticks], [101, 102])
        self.assertEqual([tick["block_hash"] for tick in ticks], [first.hash, second.hash])
        self.assertTrue(all(tick["execution_enabled"] is False for tick in ticks), rows)
        self.assertTrue(all(tick["data_evidence"] == "loopback_fixture" for tick in ticks), rows)
        self.assertTrue(all(tick["realized_pnl"] is None for tick in ticks), rows)
        self.assertGreaterEqual(provider.head_polls, 3)
        self.assertEqual(sum(m == "eth_chainId" for m, _ in provider.calls), 1)
        self.assertEqual(sum(m == "eth_call" for m, _ in provider.calls), 12)
        self.assertEqual(sum(m == "eth_getBlockByNumber" and p[0] != "latest"
                             for m, p in provider.calls), 2)

        snapshot_a, snapshot_b = self.snapshots()
        self.assertEqual([snapshot_a["block_hash"], snapshot_b["block_hash"]], [first.hash, second.hash])
        self.assertEqual(snapshot_b["parent_hash"], first.hash)
        reserve_a_usdc, reserve_a_weth = first.reserves(POOL_A)
        reserve_b_usdc, reserve_b_weth = first.reserves(POOL_B)
        by_pool = {u["id"]: u for u in snapshot_a["updates"]}
        self.assertGreater(reserve_a_weth, 2**64 - 1)
        self.assertGreater(INPUT * 9970 * reserve_b_usdc, 2**128 - 1)
        self.assertEqual(int(by_pool[POOL_A]["rb_raw"]), reserve_a_weth)
        self.assertEqual(int(by_pool[POOL_B]["ra_raw"]), reserve_b_usdc)
        expected_usdc = quote(INPUT, reserve_b_weth, reserve_b_usdc)
        expected_weth = quote(expected_usdc, reserve_a_usdc, reserve_a_weth)
        candidate = ticks[0]["candidate"]
        self.assertIsNotNone(candidate, ticks[0])
        self.assertEqual(int(candidate["input_raw"]), INPUT)
        self.assertEqual(int(candidate["output_raw"]), expected_weth)
        # A full next block at an even gas limit allows a 12.5% base-fee increase.
        expected_cost = (BASE_FEE + BASE_FEE // 8 + TIP) * GAS_UNITS + EXTRA_COST
        self.assertEqual(int(ticks[0]["cost_model"]["total_cost_raw"]), expected_cost)
        self.assertEqual(int(candidate["net_raw"]), expected_weth - INPUT - expected_cost)
        self.assertFalse(candidate["executable"])
        self.assertFalse(candidate["evm_simulated"])
        self.assertIsNone(candidate["realized_pnl"])
        self.assertEqual([leg["pool"] for leg in candidate["legs"]], [POOL_B, POOL_A])
        self.assertEqual(ticks[1]["decision"], "no_candidate")
        self.assertIsNone(ticks[1]["candidate"], ticks[1])

        replay, replay_rows = self.run_engine("replay")
        self.assertEqual(replay.returncode, 0, (replay.stdout, replay.stderr))
        replay_ticks = [row for row in replay_rows if row.get("record") == "shadow_tick"]
        comparable = ("block_height", "block_hash", "data_evidence", "routes_evaluated",
                      "decision", "cost_model", "candidate", "execution_enabled", "realized_pnl")
        live_evidence = [{key: row[key] for key in comparable} for row in ticks]
        replay_evidence = [{key: row[key] for key in comparable} for row in replay_ticks]
        self.assertEqual(live_evidence, replay_evidence)

    def test_adjacent_parent_mismatch_halts(self):
        first = Block(101, self.now - 3)
        next_block = Block(102, self.now - 1, parent=block_hash(999))
        result, rows = self.run_shadow(RpcFixture([first, next_block]), 2)
        self.assert_rejected(result, rows, accepted=1, reason="parent mismatch")
        self.assertEqual(len(self.snapshots()), 1)

    def test_same_height_reorg_halts(self):
        first = Block(101, self.now - 3)
        replacement = Block(101, self.now - 1, branch=1)
        result, rows = self.run_shadow(RpcFixture([first, replacement]), 2)
        self.assert_rejected(result, rows, accepted=1, reason="chain reorg")
        self.assertEqual(len(self.snapshots()), 1)

    def test_conflicting_header_for_same_hash_halts(self):
        first = Block(101, self.now - 3)
        conflicting = Block(101, self.now - 3, base_fee=BASE_FEE + 1)
        result, rows = self.run_shadow(RpcFixture([first, conflicting]), 2)
        self.assert_rejected(result, rows, accepted=1, reason="inconsistent metadata")
        self.assertEqual(len(self.snapshots()), 1)

    def test_height_gap_halts(self):
        first = Block(101, self.now - 3)
        skipped = Block(103, self.now - 1)
        result, rows = self.run_shadow(RpcFixture([first, skipped]), 2)
        self.assert_rejected(result, rows, accepted=1, reason="height gap")
        self.assertEqual(len(self.snapshots()), 1)

    def test_wrong_chain_halts(self):
        result, rows = self.run_shadow(RpcFixture([Block(101, self.now - 3)], chain_id=2), 1)
        self.assert_rejected(result, rows, reason="chain ID differs")
        self.assertEqual(self.snapshots(), [])

    def test_existing_archive_is_never_replaced(self):
        original = b"existing evidence must survive\n"
        self.archive.write_bytes(original)
        with RpcFixture([Block(101, self.now - 3)]) as provider:
            result, rows = self.run_engine("shadow", "--rpc-url", provider.url, "--blocks", "1")
        self.assert_rejected(result, rows, reason="archive")
        self.assertEqual(self.archive.read_bytes(), original)
        self.assertFalse(provider.request_started.is_set())

    def test_slow_provider_cannot_extend_shadow_deadline(self):
        with RpcFixture([Block(101, self.now - 3)], response_delay=2) as provider:
            started = time.monotonic()
            result, rows = self.run_engine(
                "shadow", "--rpc-url", provider.url, "--blocks", "1", "--timeout-ms", "500",
            )
            elapsed = time.monotonic() - started
        self.assertTrue(provider.request_started.is_set())
        failure = self.assert_rejected(result, rows)
        self.assertRegex(failure["reason"].lower(), r"deadline|timeout")
        self.assertLess(elapsed, 1.5)
        self.assertEqual(self.snapshots(), [])

    def test_invalid_or_unstable_canonical_data_halts(self):
        faults = {
            "wrong_token": "token order differs",
            "rpc_error": "result unavailable",
            "reserve_overflow": "ABI padding or value width",
            "abi_truncated": "RPC data width",
            "canonical_changed": "canonical header changed",
            "duplicate_batch_id": "unexpected or duplicate IDs",
        }
        for fault, reason in faults.items():
            with self.subTest(fault=fault):
                self.archive.unlink(missing_ok=True)
                result, rows = self.run_shadow(RpcFixture([Block(101, self.now - 3)], fault=fault), 1)
                self.assert_rejected(result, rows, reason=reason)
                self.assertEqual(self.snapshots(), [])

    def test_stale_and_future_heads_halt(self):
        for difference in (-3600, 3600):
            with self.subTest(difference=difference):
                self.archive.unlink(missing_ok=True)
                result, rows = self.run_shadow(RpcFixture([Block(101, self.now + difference)]), 1)
                self.assert_rejected(result, rows, reason="stale or future")
                self.assertEqual(self.snapshots(), [])

    def test_replay_rejects_duplicate_pool_in_archive(self):
        initial = Block(101, self.now - 3)
        result, _ = self.run_shadow(RpcFixture([initial]), 1)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        snapshot, = self.snapshots()
        snapshot["updates"][1] = snapshot["updates"][0]
        self.archive.write_text(json.dumps(snapshot) + "\n", encoding="utf-8")
        replay, rows = self.run_engine("replay")
        self.assert_rejected(replay, rows, reason="duplicate or unconfigured shadow pool reserve")

    def test_replay_orders_pools_and_rejects_duplicate_block(self):
        initial = Block(101, self.now - 3)
        result, rows = self.run_shadow(RpcFixture([initial]), 1)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        expected_candidate = rows[0]["candidate"]
        snapshot, = self.snapshots()
        snapshot["updates"].reverse()
        line = json.dumps(snapshot) + "\n"
        self.archive.write_text(line * 2, encoding="utf-8")
        replay, rows = self.run_engine("replay")
        self.assert_rejected(replay, rows, accepted=1, reason="duplicate shadow archive block")
        self.assertEqual(rows[0]["candidate"], expected_candidate)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python3 tests/test_live.py /path/to/arbengine")
    BINARY = Path(sys.argv[1]).resolve(strict=True)
    unittest.main(argv=[sys.argv[0]], verbosity=2)
