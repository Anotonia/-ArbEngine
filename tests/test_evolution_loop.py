#!/usr/bin/env python3
"""Independent acceptance for the persistent, chronological research loop."""

import fcntl
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from rpc_fixture import Block
from run_quant_fixture import START, snapshot
from run_recovery_fixture import write_jsonl


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.evolution_loop import decision_for

SCRIPT = ROOT / "tools/evolution_loop.py"
FIXTURE = ROOT / "evidence/v0.3.4/survival"
FIRST = 7401
TRAIN_BLOCKS = 72
HOLDOUT_BLOCKS = 36


class EvolutionLoopAcceptance(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="arbengine-evolution-loop-")
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name)
        self.market = folder / "market.json"
        self.market.write_bytes((FIXTURE / "market.json").read_bytes())
        self.archive = folder / "snapshots.jsonl"
        self.state = folder / "loop-state.json"
        self.source = (FIXTURE / "snapshots.jsonl").read_bytes().splitlines(keepends=True)

    def write_fixture(self, blocks):
        self.archive.write_bytes(b"".join(self.source[:blocks]))

    def launch(self, *, max_epochs=4, state=None, train_blocks=TRAIN_BLOCKS, holdout_blocks=HOLDOUT_BLOCKS):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--engine", str(ENGINE), "--config", str(self.market), "--archive",
             str(self.archive), "--state", str(state or self.state), "--train-blocks", str(train_blocks),
             "--holdout-blocks", str(holdout_blocks), "--max-epochs", str(max_epochs),
             "--max-candidates", "18", "--workers", "2"],
            capture_output=True, text=True, timeout=60, check=False,
        )

    def run_loop(self, **kwargs):
        result = self.launch(**kwargs)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        report = json.loads(result.stdout)
        self.assertEqual(report["record"], "arb_evolution_loop")
        self.assertIs(report["execution_enabled"], False)
        self.assertIs(report["activation_enabled"], False)
        self.assertIsInstance(report["incumbent"], dict)
        return report

    def assert_rejected(self, reason=None, **options):
        before = self.state.read_bytes()
        result = self.launch(**options)
        self.assertNotEqual(result.returncode, 0, (result.stdout, result.stderr))
        if reason is not None:
            self.assertRegex(result.stderr + result.stdout, reason)
        self.assertEqual(self.state.read_bytes(), before, "a rejected run must preserve its incoming ledger")

    def test_append_resume_matches_cold_chronology_and_repeated_run_is_idempotent(self):
        self.write_fixture(TRAIN_BLOCKS + HOLDOUT_BLOCKS)
        first = self.run_loop()
        self.assertEqual(first["new_epochs"], 1)
        self.assertEqual(len(first["epochs"]), 1)
        first_state = self.state.read_bytes()
        repeated = self.run_loop()
        self.assertEqual(repeated["new_epochs"], 0)
        self.assertEqual(repeated["epochs"], first["epochs"])
        self.assertEqual(self.state.read_bytes(), first_state)

        self.write_fixture(TRAIN_BLOCKS + 3 * HOLDOUT_BLOCKS)
        resumed = self.run_loop()
        self.assertEqual(resumed["new_epochs"], 2)
        self.assertEqual(len(resumed["epochs"]), 3)
        self.assertEqual(resumed["epochs"][0], first["epochs"][0])
        cold_state = self.state.with_name("cold-state.json")
        cold = self.run_loop(state=cold_state)
        self.assertEqual(cold["new_epochs"], 3)
        self.assertEqual(resumed["epochs"], cold["epochs"])
        self.assertEqual(resumed["incumbent"], cold["incumbent"])
        self.assertEqual(self.state.read_bytes(), cold_state.read_bytes())
        self.assert_chronological(cold["epochs"])

    def assert_chronological(self, epochs):
        previous = None
        for epoch in epochs:
            self.assertEqual(epoch["train_last_height"] - epoch["train_first_height"] + 1, TRAIN_BLOCKS)
            self.assertEqual(epoch["holdout_last_height"] - epoch["holdout_first_height"] + 1, HOLDOUT_BLOCKS)
            self.assertLess(epoch["train_last_height"], epoch["holdout_first_height"])
            self.assertRegex(epoch["digest"], r"^[0-9a-f]{64}$")
            self.assertRegex(epoch["batch_digest"], r"^[0-9a-f]{64}$")
            if previous:
                self.assertGreater(epoch["holdout_first_height"], previous["holdout_last_height"])
                self.assertEqual(epoch["incumbent_before"], previous["incumbent_after"])
            previous = epoch

    def test_canonical_rewrite_and_policy_edit_cannot_reuse_persisted_history(self):
        self.write_fixture(TRAIN_BLOCKS + HOLDOUT_BLOCKS)
        self.run_loop()
        lines = list(self.source[:TRAIN_BLOCKS + HOLDOUT_BLOCKS])
        origin = json.loads(lines[2])
        origin["updates"][0]["ra_raw"] = str(int(origin["updates"][0]["ra_raw"]) + 1)
        lines[2] = (json.dumps(origin) + "\n").encode()
        self.archive.write_bytes(b"".join(lines))
        self.assert_rejected()

        self.write_fixture(TRAIN_BLOCKS + HOLDOUT_BLOCKS)
        policy = json.loads(self.market.read_bytes())
        policy["MinNet"] = str(int(policy["MinNet"]) + 1)
        self.market.write_text(json.dumps(policy), encoding="utf-8")
        self.assert_rejected()

    def test_digest_detects_ledger_tampering(self):
        self.write_fixture(TRAIN_BLOCKS + HOLDOUT_BLOCKS)
        self.run_loop()
        ledger = json.loads(self.state.read_bytes())
        self.assertEqual(ledger["record"], "arb_evolution_state")
        self.assertEqual(len(ledger["epochs"]), 1)
        ledger["epochs"][0]["report"]["audit_tamper"] = True
        self.state.write_text(json.dumps(ledger), encoding="utf-8")
        self.assert_rejected()

    def test_capped_run_resumes_on_same_bytes_and_contending_writer_cannot_advance(self):
        self.write_fixture(TRAIN_BLOCKS + 2 * HOLDOUT_BLOCKS)
        first = self.run_loop(max_epochs=1)
        self.assertEqual(len(first["epochs"]), 1)
        with self.state.with_name(self.state.name + ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assert_rejected(max_epochs=1)
        second = self.run_loop(max_epochs=1)
        self.assertEqual(second["new_epochs"], 1)
        self.assertEqual(len(second["epochs"]), 2)
        self.assertEqual(second["epochs"][0], first["epochs"][0])
        self.assert_chronological(second["epochs"])

    def test_flat_market_never_promotes_or_enables_execution(self):
        write_jsonl(self.archive, (snapshot(Block(FIRST + index, START + 12 * index, ratio=1000))
                                   for index in range(TRAIN_BLOCKS + 2 * HOLDOUT_BLOCKS)))
        report = self.run_loop()
        self.assertEqual(len(report["epochs"]), 2)
        self.assertEqual(report["incumbent"]["id"], "baseline")
        for epoch in report["epochs"]:
            self.assertIsInstance(epoch["decision"], str)
            self.assertIn("pause", epoch["decision"].lower())
            self.assertEqual(epoch["incumbent_before"], epoch["incumbent_after"])
        self.assert_chronological(report["epochs"])


class PromotionGateAcceptance(unittest.TestCase):
    @staticmethod
    def score(policy_id, net=100, episodes=80, survives=10, quotes=100):
        return {
            "policy": {"id": policy_id},
            "metrics": {
                "surviving_target_modeled_net_raw": str(net),
                "episode_surviving_net_raw": str(episodes),
                "survives": survives,
                "quote_work": {"leg_quotes": quotes},
            },
        }

    def report(self, candidate, current=None, evidence="loopback_fixture"):
        baseline = self.score("baseline")
        return {"holdout": {"baseline": baseline, "incumbent": current or baseline, "champion": candidate},
                "provenance": {"data_evidence": evidence}}

    def test_same_candidate_requires_two_consecutive_confirmations(self):
        base = {"id": "baseline"}
        first = self.score("policy-a", quotes=90)
        second = self.score("policy-b", net=110, quotes=90)
        decision, policy, pending = decision_for(self.report(first), base, None)
        self.assertEqual((decision, policy, pending),
                         ("pending_confirmation", base, {"policy_id": "policy-a", "windows": 1}))
        decision, policy, pending = decision_for(self.report(second), base, pending)
        self.assertEqual((decision, policy, pending),
                         ("pending_confirmation", base, {"policy_id": "policy-b", "windows": 1}))
        decision, policy, pending = decision_for(self.report(second), base, pending)
        self.assertEqual((decision, policy, pending), ("advance_shadow", second["policy"], None))

    def test_quote_cost_regression_and_unclassified_evidence_clear_confirmation(self):
        base = {"id": "baseline"}
        pending = {"policy_id": "policy-a", "windows": 1}
        self.assertEqual(decision_for(self.report(self.score("policy-a", net=120, quotes=101)), base, pending),
                         ("reject_regression", base, None))
        self.assertEqual(decision_for(self.report(self.score("policy-a", quotes=90), evidence="unclassified"),
                                      base, pending), ("pause_unclassified", base, None))

    def test_incumbent_that_loses_baseline_reverts_research_status(self):
        incumbent = self.score("policy-a", net=120, survives=9, quotes=70)
        stronger = self.score("policy-b", net=140, survives=12, quotes=60)
        decision, policy, pending = decision_for(self.report(stronger, incumbent), incumbent["policy"], None)
        self.assertEqual((decision, policy, pending), ("fallback_baseline", {"id": "baseline"}, None))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python3 tests/test_evolution_loop.py /path/to/arbengine")
    ENGINE = Path(sys.argv[1]).resolve(strict=True)
    unittest.main(argv=[sys.argv[0]], verbosity=2)
