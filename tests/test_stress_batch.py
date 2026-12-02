#!/usr/bin/env python3
"""Check packed C++ stress scenarios against independent single-scenario runs."""

import json
from itertools import product
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from rpc_fixture import BASE_FEE, Block, block_hash
from run_quant_fixture import START, snapshot
from run_recovery_fixture import write_jsonl
from test_live import make_config, read_jsonl


FIRST = 5101
DIMENSIONS = ("horizon_blocks", "slippage_bps", "decision_latency_ms")
HORIZONS = (1, 2, 4)
SLIPPAGES = (50, 200)
LATENCIES = (0, 250, 15_000)
ALL_CASES = set(product(HORIZONS, SLIPPAGES, LATENCIES))


def case_key(row):
    return tuple(row[name] for name in DIMENSIONS)


def normalize_tick(row):
    return {key: value for key, value in row.items()
            if key not in (*DIMENSIONS, "reprice_ns")}


class StressBatchAcceptance(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="arbengine-stress-batch-")
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name)
        self.config = make_config()
        self.market = folder / "market.json"
        self.market.write_text(json.dumps(self.config), encoding="utf-8")
        self.archive = folder / "snapshots.jsonl"

    def run_engine(self, mode, *flags):
        result = subprocess.run(
            [str(BINARY), "--mode", mode, "--config", str(self.market), "--archive",
             str(self.archive), *flags],
            capture_output=True, text=True, timeout=15, check=False,
        )
        rows = read_jsonl(result.stdout)
        self.assertTrue(all(row["execution_enabled"] is False for row in rows), rows)
        self.assertTrue(all(row["realized_pnl"] is None for row in rows), rows)
        return result, rows

    def batch(self, horizons="1,2,4", slippages="50,200", latencies="0,250,15000"):
        return self.run_engine("stress-batch", "--horizons", horizons, "--slippages", slippages,
                               "--latencies", latencies)

    def partition(self, rows, expected=ALL_CASES):
        ticks = {case: [] for case in expected}
        summaries = {}
        global_summary = []
        for row in rows:
            if row["record"] == "shadow_stress_tick":
                ticks[case_key(row)].append(row)
            elif row["record"] == "shadow_stress_summary":
                case = case_key(row)
                self.assertNotIn(case, summaries)
                summaries[case] = row
            else:
                self.assertEqual(row["record"], "shadow_stress_batch_summary")
                global_summary.append(row)
        self.assertEqual(set(summaries), expected)
        self.assertEqual(len(global_summary), 1)
        self.assertEqual(rows[-1], global_summary[0])
        return ticks, summaries, global_summary[0]

    def assert_counters(self, ticks, summary):
        all_rows = [row for rows in ticks.values() for row in rows]
        observed = [row for row in all_rows if row["target_height"] is not None]
        repriced = [row for row in observed if row["target_output_raw"] is not None]
        unique = lambda rows: {(row["origin_hash"], row["target_hash"]) for row in rows}
        candidates = {row["origin_hash"] for row in all_rows}
        self.assertEqual(summary["scenarios"], len(ticks))
        self.assertEqual(summary["candidate_blocks"], len(candidates))
        self.assertEqual(summary["assessments"], len(observed))
        self.assertEqual(summary["assessment_evaluations"], len(unique(observed)))
        self.assertEqual(summary["reused_assessments"], len(observed) - len(unique(observed)))
        self.assertEqual(summary["reprice_evaluations"], len(unique(repriced)))
        self.assertEqual(summary["reused_reprices"], len(repriced) - len(unique(repriced)))

    def test_batch_is_semantically_identical_to_18_single_runs(self):
        blocks = [
            Block(FIRST + i, START + i * 12, ratio=ratio, base_fee=base_fee)
            for i, (ratio, base_fee) in enumerate((
                (1300, BASE_FEE), (1300, BASE_FEE), (1000, BASE_FEE),
                (770, BASE_FEE), (1300, BASE_FEE + BASE_FEE // 4),
                (1300, BASE_FEE), (1297, BASE_FEE), (1300, BASE_FEE),
            ))
        ]
        rows = [snapshot(block) for block in blocks]
        rows[5]["gas_limit"] = self.config["GasUnits"] - 1
        write_jsonl(self.archive, rows)
        result, rows = self.batch()
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        ticks, summaries, summary = self.partition(rows)
        self.assertEqual(summary["blocks"], len(blocks))
        self.assert_counters(ticks, summary)
        statuses = set()
        for case in sorted(ALL_CASES):
            with self.subTest(case=case):
                h, s, latency = map(str, case)
                result, rows = self.run_engine("stress", "--horizon-blocks", h,
                                               "--slippage-bps", s, "--decision-latency-ms", latency)
                self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
                self.assertEqual([normalize_tick(row) for row in ticks[case]],
                                 [normalize_tick(row) for row in rows[:-1]])
                self.assertEqual(summaries[case], rows[-1])
                statuses.update(row["decision"] for row in ticks[case])
        self.assertGreaterEqual(statuses, {"survives", "slippage_rejected", "gas_limit_exceeded",
                                           "fee_cap_exceeded", "too_late", "censored_end"})

    def test_short_archive_has_known_work_and_right_censor_counts(self):
        write_jsonl(self.archive, (snapshot(Block(FIRST + i, START + i * 12)) for i in range(5)))
        result, rows = self.batch()
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        ticks, summaries, summary = self.partition(rows)
        self.assert_counters(ticks, summary)
        self.assertEqual(summary["blocks"], 5)
        self.assertEqual(summary["candidate_blocks"], 5)
        self.assertEqual(summary["assessments"], 48)
        self.assertEqual(summary["assessment_evaluations"], 8)
        self.assertEqual(summary["reprice_evaluations"], 8)
        self.assertEqual(summary["reused_assessments"], 40)
        self.assertEqual(summary["reused_reprices"], 32)
        for case, rows in ticks.items():
            h, _, _ = case
            self.assertEqual(summaries[case]["counts"]["censored_end"], h)
            for row in rows[-h:]:
                self.assertEqual(row["decision"], "censored_end")
                self.assertIsNone(row["target_height"])
                self.assertIsNone(row["target_output_raw"])
                self.assertIsNone(row["reprice_ns"])

    def test_invalid_archive_cannot_assess_or_right_censor(self):
        origin = snapshot(Block(FIRST, START))
        gap = snapshot(Block(FIRST + 2, START + 24))
        reorg = snapshot(Block(FIRST + 1, START + 12, parent=block_hash(999)))
        for target, reason in ((gap, "gap"), (reorg, "reorg")):
            with self.subTest(reason=reason):
                write_jsonl(self.archive, (origin, target))
                result, rows = self.batch()
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(all(row["record"] == "shadow_failure" for row in rows))
                self.assertIn(reason, result.stdout + result.stderr)

    def test_rejects_malformed_out_of_range_duplicate_and_excessive_lists(self):
        write_jsonl(self.archive, (snapshot(Block(FIRST, START)),))
        lists = (
            ("", "50", "0"),
            ("1,", "50", "0"),
            ("1,1", "50", "0"),
            ("1", "50,50", "0"),
            ("1", "50", "0,0"),
            ("17", "50", "0"),
            ("1", "10001", "0"),
            ("1", "50", "300001"),
            ("1,2,3,4,5", "0,1,2,3,4", "0,1,2,3,4"),
        )
        for h, s, d in lists:
            with self.subTest(h=h, s=s, d=d):
                result, rows = self.batch(h, s, d)
                self.assertNotEqual(result.returncode, 0, (result.stdout, result.stderr))
                self.assertTrue(all(row["record"] == "shadow_failure" for row in rows))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python3 tests/test_stress_batch.py /path/to/arbengine")
    BINARY = Path(sys.argv[1]).resolve(strict=True)
    unittest.main(argv=[sys.argv[0]], verbosity=2)
