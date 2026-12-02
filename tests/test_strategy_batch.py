"""Verify autonomous strategy generation and chronological isolation."""
import argparse
import json
from pathlib import Path
import tempfile
import unittest
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools import strategy_batch


FIXTURE = ROOT / "evidence" / "v0.3.4" / "survival"


class StrategyBatchAcceptance(unittest.TestCase):
    def tournament(self, archive=FIXTURE / "snapshots.jsonl", workers=2):
        return strategy_batch.run(argparse.Namespace(
            engine=ENGINE, config=FIXTURE / "market.json", archive=archive,
            max_candidates=18, workers=workers, max_blocks=240, train_percent=65, timeout=15,
        ))

    def test_second_generation_retains_modeled_net_with_less_actual_work(self):
        report = self.tournament()
        self.assertEqual(report["generation"]["training_candidates"], 18)
        self.assertGreater(report["generation"]["outcome_driven_candidates"], 0)
        self.assertEqual(report["champion"]["policy"]["generation"], 2)
        self.assertEqual(report["batch"]["holdout_processes"], 2)
        holdout = report["holdout"]
        self.assertEqual(holdout["verdict"], "fixture_shortlist_for_review")
        a, b = [holdout[name]["metrics"] for name in ("baseline", "champion")]
        self.assertEqual((a["observed_origin_blocks"], b["observed_origin_blocks"]), (83, 83))
        self.assertEqual(a["target_net_per_100_origin_blocks_raw"], b["target_net_per_100_origin_blocks_raw"])
        self.assertEqual(a["survives"], b["survives"])
        self.assertEqual((a["quote_work"]["leg_quotes"], b["quote_work"]["leg_quotes"]), (1400, 280))
        self.assertFalse(report["activation_enabled"])
        self.assertFalse(report["execution_enabled"])

    def test_holdout_only_perturbation_preserves_training_and_changes_holdout_result(self):
        original = self.tournament()
        split = original["split"]["training_blocks"]
        rows = [json.loads(line) for line in (FIXTURE / "snapshots.jsonl").read_text().splitlines()]
        for row in rows[split:]:
            first = row["updates"][0]
            for update in row["updates"][1:]:
                update["ra_raw"] = first["ra_raw"]
                update["rb_raw"] = first["rb_raw"]
        with tempfile.TemporaryDirectory() as folder:
            altered = Path(folder) / "holdout-change.jsonl"
            altered.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            report = self.tournament(altered, workers=1)
        self.assertEqual(original["champion"]["policy"], report["champion"]["policy"])
        self.assertEqual([row["policy"] for row in original["training"]],
                         [row["policy"] for row in report["training"]])
        self.assertEqual(report["holdout"]["champion"]["metrics"]["survives"], 0)
        self.assertEqual(report["holdout"]["verdict"], "reject_insufficient_holdout_survivors")


if __name__ == "__main__":
    ENGINE = Path(sys.argv.pop(1)).resolve(strict=True)
    unittest.main(verbosity=2)
