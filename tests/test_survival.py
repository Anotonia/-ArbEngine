#!/usr/bin/env python3
"""Independent exact-integer acceptance for frozen-intent shadow repricing."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from rpc_fixture import BASE_FEE, POOL_A, POOL_B, USDC, WEI, WETH, Block, block_hash
from run_quant_fixture import START, snapshot
from run_recovery_fixture import write_jsonl
from test_live import make_config, quote, read_jsonl


FIRST = 4101
STATUSES = {
    "survives", "slippage_rejected", "below_min_net", "fee_cap_exceeded", "too_late",
    "gas_limit_exceeded", "censored_end",
}
REPRICE_FIELDS = ("target_output_raw", "target_cost_raw", "target_fee_per_gas_raw", "target_net_raw")
TARGET_FIELDS = ("target_height", "target_hash", "target_timestamp_ms", "time_budget_ms", "reprice_ns")


def route_output(block, amount, outgoing=POOL_B):
    returning = POOL_A if outgoing == POOL_B else POOL_B
    outgoing_usdc, outgoing_weth = block.reserves(outgoing)
    returning_usdc, returning_weth = block.reserves(returning)
    intermediate = quote(amount, outgoing_weth, outgoing_usdc)
    return quote(intermediate, returning_usdc, returning_weth)


class SurvivalAcceptance(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="arbengine-survival-acceptance-")
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name)
        self.config_path = folder / "market.json"
        self.archive_path = folder / "snapshots.jsonl"
        self.config = make_config()
        self.amount = int(self.config["Sizes"][0])
        self.gas_units = self.config["GasUnits"]
        self.extra_cost = int(self.config["ExtraCost"])
        self.tip = int(self.config["PriorityFee"])
        self.frozen_cap = BASE_FEE + BASE_FEE // 8 + self.tip
        self.origin = Block(FIRST, START)

    def target(self, *, index=1, **fields):
        return Block(FIRST + index, START + 12 * index, **fields)

    def launch(self, rows, *, slippage=100, latency=0, horizon=1):
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")
        write_jsonl(self.archive_path, rows)
        result = subprocess.run(
            [str(BINARY), "--mode", "stress", "--config", str(self.config_path), "--archive",
             str(self.archive_path), "--horizon-blocks", str(horizon), "--slippage-bps", str(slippage),
             "--decision-latency-ms", str(latency)],
            capture_output=True, text=True, timeout=12, check=False,
        )
        records = read_jsonl(result.stdout)
        self.assertTrue(all(row["execution_enabled"] is False for row in records), records)
        self.assertTrue(all(row.get("realized_pnl") is None for row in records), records)
        return result, records

    def stress(self, blocks, **options):
        return self.stress_rows([snapshot(block) for block in blocks], **options)

    def stress_rows(self, rows, **options):
        result, records = self.launch(rows, **options)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        ticks = [row for row in records if row["record"] == "shadow_stress_tick"]
        self.assertTrue(all(row["data_evidence"] == "loopback_fixture" for row in ticks), ticks)
        summary, = [row for row in records if row["record"] == "shadow_stress_summary"]
        self.assertEqual(summary["evidence_scope"], "end_of_target_block_shadow")
        self.assertEqual(summary["data_evidence"], "loopback_fixture")
        self.assertEqual(summary["blocks"], len(rows))
        self.assertEqual(summary["candidate_blocks"], len(ticks))
        self.assertEqual(summary["horizon_blocks"], options.get("horizon", 1))
        self.assertEqual(summary["slippage_bps"], options.get("slippage", 100))
        self.assertEqual(summary["decision_latency_ms"], options.get("latency", 0))
        self.assertEqual(summary["assessed"], sum(row["decision"] != "censored_end" for row in ticks))
        self.assertEqual(summary["counts"], {status: sum(row["decision"] == status for row in ticks)
                                              for status in STATUSES})
        self.assertEqual(summary["episode_counts"],
                         {status: sum(row["decision"] == status and row["starts_reserve_episode"]
                                      for row in ticks) for status in STATUSES})
        self.assertEqual(records[-1], summary)
        return ticks, summary

    def verify_frozen(self, row, slippage):
        expected_quote = route_output(self.origin, self.amount)
        expected_min_out = (expected_quote * (10_000 - slippage) + 9999) // 10_000
        expected_origin_cost = self.gas_units * self.frozen_cap + self.extra_cost
        self.assertEqual(row["origin_height"], self.origin.height)
        self.assertEqual(row["origin_hash"], self.origin.hash)
        self.assertEqual(row["origin_observed_ms"], self.origin.timestamp * 1000 + 500)
        self.assertEqual(row["origin_net_raw"], str(expected_quote - self.amount - expected_origin_cost))
        self.assertEqual(row["input_raw"], str(self.amount))
        self.assertEqual(row["quoted_output_raw"], str(expected_quote))
        self.assertEqual(row["frozen_min_out_raw"], str(expected_min_out))
        self.assertEqual(row["frozen_max_fee_per_gas_raw"], str(self.frozen_cap))
        self.assertEqual(row["path"], [
            {"pool": POOL_B, "token_in": WETH, "token_out": USDC},
            {"pool": POOL_A, "token_in": USDC, "token_out": WETH},
        ])

    def verify_target(self, row, target, latency=0):
        self.assertEqual(row["target_height"], target.height)
        self.assertEqual(row["target_hash"], target.hash)
        self.assertEqual(row["target_timestamp_ms"], target.timestamp * 1000)
        expected_budget = (target.timestamp - self.origin.timestamp) * 1000 - 500 - latency
        self.assertEqual(row["time_budget_ms"], expected_budget)
        self.assertGreaterEqual(row["reprice_ns"], 0)

    def verify_reprice(self, row, target):
        expected_output = route_output(target, self.amount)
        effective_tip = min(self.tip, self.frozen_cap - target.base_fee)
        expected_fee = target.base_fee + effective_tip
        expected_cost = expected_fee * self.gas_units + self.extra_cost
        self.assertEqual(row["target_output_raw"], str(expected_output))
        self.assertEqual(row["target_fee_per_gas_raw"], str(expected_fee))
        self.assertEqual(row["target_cost_raw"], str(expected_cost))
        self.assertEqual(row["target_net_raw"], str(expected_output - self.amount - expected_cost))

    def test_exact_frozen_path_price_fee_and_episode_counts(self):
        target = self.target()
        assessed, censored = self.stress([self.origin, target])[0]
        self.assertEqual(assessed["decision"], "survives")
        self.verify_frozen(assessed, 100)
        self.verify_target(assessed, target)
        self.verify_reprice(assessed, target)
        self.assertTrue(assessed["starts_reserve_episode"])
        self.assertFalse(censored["starts_reserve_episode"])
        self.assertEqual(censored["origin_height"], target.height)
        self.assertEqual(censored["decision"], "censored_end")
        self.assertTrue(all(censored[key] is None for key in (*TARGET_FIELDS, *REPRICE_FIELDS)))

    def test_slippage_rejects_origin_path_despite_reversed_target_opportunity(self):
        target = self.target(ratio=770)
        assessed, reversed_origin = self.stress([self.origin, target])[0]
        self.verify_frozen(assessed, 100)
        self.verify_target(assessed, target)
        self.verify_reprice(assessed, target)
        self.assertEqual(assessed["decision"], "slippage_rejected")
        self.assertGreater(route_output(target, self.amount, POOL_A), self.amount + WEI)
        self.assertLess(int(assessed["target_output_raw"]), int(assessed["frozen_min_out_raw"]))
        self.assertEqual(reversed_origin["path"][0]["pool"], POOL_A)
        self.assertEqual(reversed_origin["decision"], "censored_end")

    def test_frozen_path_passes_slippage_but_fails_current_min_net(self):
        target = self.target(ratio=1299)
        self.config["MinNet"] = str(29_150_000_000_000_000_000)
        assessed, = self.stress([self.origin, target])[0]
        self.verify_frozen(assessed, 100)
        self.verify_target(assessed, target)
        self.verify_reprice(assessed, target)
        self.assertEqual(assessed["decision"], "below_min_net")
        self.assertGreater(int(assessed["target_output_raw"]), int(assessed["frozen_min_out_raw"]))
        self.assertLess(int(assessed["target_net_raw"]), int(self.config["MinNet"]))

    def test_negative_net_preserved_when_slippage_envelope_allows(self):
        target = self.target(ratio=1000)
        assessed, = self.stress([self.origin, target], slippage=5000)[0]
        self.verify_frozen(assessed, 5000)
        self.verify_reprice(assessed, target)
        self.assertEqual(assessed["decision"], "below_min_net")
        self.assertLess(int(assessed["target_net_raw"]), 0)

    def test_target_fee_consumes_frozen_tip_without_increasing_cap(self):
        target = self.target(base_fee=self.frozen_cap)
        assessed = self.stress([self.origin, target])[0][0]
        self.verify_frozen(assessed, 100)
        self.verify_reprice(assessed, target)
        self.assertEqual(assessed["decision"], "survives")
        self.assertEqual(int(assessed["target_fee_per_gas_raw"]), self.frozen_cap)

    def test_fee_cap_exceeded_with_null_reprice(self):
        target = self.target(base_fee=self.frozen_cap + 1)
        assessed = self.stress([self.origin, target])[0][0]
        self.verify_target(assessed, target)
        self.assertEqual(assessed["decision"], "fee_cap_exceeded")
        self.assertTrue(all(assessed[key] is None for key in REPRICE_FIELDS))

    def test_zero_time_budget_is_late_before_gas_and_fee_checks(self):
        target = self.target(base_fee=self.frozen_cap + 1)
        target_row = snapshot(target)
        target_row["gas_limit"] = self.gas_units - 1
        assessed, = self.stress_rows([snapshot(self.origin), target_row], latency=11500)[0]
        self.verify_target(assessed, target, 11500)
        self.assertEqual(assessed["time_budget_ms"], 0)
        self.assertEqual(assessed["decision"], "too_late")
        self.assertTrue(all(assessed[key] is None for key in REPRICE_FIELDS))

        just_in_time = self.stress([self.origin, self.target()], latency=11499)[0][0]
        self.assertEqual(just_in_time["time_budget_ms"], 1)
        self.assertEqual(just_in_time["decision"], "survives")

    def test_target_gas_limit_exceeded_is_counted_before_fee_cap(self):
        target = self.target(base_fee=self.frozen_cap + 1)
        target_row = snapshot(target)
        target_row["gas_limit"] = self.gas_units - 1
        assessed, = self.stress_rows([snapshot(self.origin), target_row])[0]
        self.verify_target(assessed, target)
        self.assertEqual(assessed["decision"], "gas_limit_exceeded")
        self.assertTrue(all(assessed[key] is None for key in REPRICE_FIELDS))

    def test_configured_horizon_matches_exact_successor_and_censors_tail(self):
        blocks = [self.origin, *(self.target(index=index, ratio=ratio)
                                for index, ratio in enumerate((1298, 1303, 1297, 1300), 1))]
        rows, _ = self.stress(blocks, horizon=2)
        self.assertEqual([row["origin_hash"] for row in rows], [block.hash for block in blocks])
        self.verify_target(rows[0], blocks[2])
        for row, block in zip(rows[:3], blocks[2:]):
            self.assertEqual(row["target_hash"], block.hash)
            self.verify_reprice(row, block)
            self.assertEqual(row["decision"], "survives")
        for row, block in zip(rows[-2:], blocks[-2:]):
            self.assertEqual(row["decision"], "censored_end")
            self.assertEqual(row["origin_hash"], block.hash)
            self.assertTrue(all(row[key] is None for key in (*TARGET_FIELDS, *REPRICE_FIELDS)))

    def test_stale_reorg_and_internal_gap_do_not_assess_or_censor_a_target(self):
        stale = snapshot(self.target())
        stale["observed_ms"] += 120_000
        invalid_rows = [(stale, "stale"), (snapshot(self.target(parent=block_hash(999))), "reorg"),
                        (snapshot(self.target(index=2)), "gap")]
        for target, reason in invalid_rows:
            with self.subTest(reason=reason):
                result, rows = self.launch([snapshot(self.origin), target])
                self.assertNotEqual(result.returncode, 0, (result.stdout, result.stderr))
                self.assertNotIn("shadow_stress_tick", [row["record"] for row in rows])
                self.assertNotIn("shadow_stress_summary", [row["record"] for row in rows])
                self.assertIn(reason, result.stdout + result.stderr)


    def test_paired_study_uses_common_observable_denominator(self):
        blocks = [self.origin, self.target(), self.target(index=2), self.target(index=3, ratio=1000)]
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")
        write_jsonl(self.archive_path, map(snapshot, blocks))
        script = Path(__file__).resolve().parents[1] / "tools" / "compare_survival.py"
        run = subprocess.run(
            [sys.executable, str(script), "--engine", str(BINARY), "--config", str(self.config_path),
             "--archive", str(self.archive_path), "--horizons", "1,2", "--slippage-bps", "50",
             "--decision-latency-ms", "0,15000"],
            capture_output=True, text=True, timeout=12, check=True,
        )
        report = json.loads(run.stdout)
        self.assertEqual(report["quoted_origins"], 3)
        self.assertEqual(report["data_evidence"], "loopback_fixture")
        self.assertFalse(report["execution_enabled"])
        self.assertIsNone(report["realized_pnl"])
        studies = {(row["horizon_blocks"], row["decision_latency_ms"]): row for row in report["scenarios"]}
        for study in studies.values():
            self.assertEqual(study["common_target_window"]["assessed_targets"], 2)
            self.assertEqual(study["common_target_window"]["right_censored"], 0)
        self.assertEqual(studies[1, 0]["common_target_window"]["survives"], 2)
        self.assertEqual(studies[1, 15000]["common_target_window"]["by_decision"]["too_late"], 2)
        self.assertEqual(studies[2, 0]["common_target_window"]["survives"], 1)
        self.assertEqual(studies[2, 0]["all_origins"]["right_censored"], 1)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python3 tests/test_survival.py /path/to/arbengine")
    BINARY = Path(sys.argv[1]).resolve(strict=True)
    unittest.main(argv=[sys.argv[0]], verbosity=2)
