"""Independent checks for policy evaluation and evidence isolation."""

import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import evolve


def encoded(rows):
    return "".join(json.dumps(row) + "\n" for row in rows).encode()


def snapshot(height):
    return {
        "record": "arb_snapshot", "version": 1, "chain_id": 1,
        "block_height": height,
        "block_hash": f"0x{height:064x}",
        "parent_hash": f"0x{height - 1:064x}",
        "block_timestamp_ms": 1000 * height,
        "data_evidence": "loopback_fixture",
    }


def tick(height):
    return {
        **snapshot(height),
        "record": "shadow_tick", "mode": "replay", "source": "archive",
        "execution_enabled": False, "realized_pnl": None, "decision": "none",
        "candidate": {"net_raw": "100", "executable": False, "evm_simulated": False, "realized_pnl": None},
    }


FAKE_ENGINE = '''#!/usr/bin/env python3
import json
from pathlib import Path
import sys
args = dict(zip(sys.argv[1::2], sys.argv[2::2]))
config = json.loads(Path(args["--config"]).read_text())
rows = [json.loads(row) for row in Path(args["--archive"]).read_text().splitlines()]
with Path(config["TestLog"]).open("a") as trace:
    trace.write(json.dumps({"hops": config["MaxHops"], "blocks": len(rows)}) + "\\n")
for row in rows:
    # The strongest train policy deliberately has no positive holdout block in the decaying case.
    hops = config["MaxHops"]
    if row["block_height"] < 103:
        net = (30 if hops == 2 else 10) if config["Case"] != "no_train" else 0
    elif config["Case"] in ("persistent", "unclassified"):
        net = 50
    else:
        net = 0 if hops == 2 else 10000
    accepted = net >= int(config["MinNet"])
    candidate = {"net_raw": str(net), "executable": False, "evm_simulated": False, "realized_pnl": None}
    row.update(record="shadow_tick", mode="replay", source="archive", candidate=candidate if accepted else None,
               decision="none" if accepted else "no_candidate", execution_enabled=False, realized_pnl=None)
    print(json.dumps(row))
'''


class EvolutionTests(unittest.TestCase):
    def test_policy_generation_is_bounded_deduplicated_and_reproducible(self):
        config = {"MaxHops": 3, "Sizes": ["1000", 100, "10", 10], "MinNet": "40"}
        policies, anchor = evolve.generate_policies(config)
        self.assertEqual(policies, evolve.generate_policies(config)[0])
        self.assertEqual(anchor, 100)
        self.assertEqual(len(policies), 13)
        self.assertEqual(policies[0].overrides(), {"MaxHops": 3, "Sizes": ["10", "100", "1000"], "MinNet": "40"})
        self.assertIn(evolve.Policy("4h-large-strict", 4, (100, 200, 400), 80), policies)
        near_limit = {"Sizes": [str(evolve.MAX_AMOUNT)], "MinNet": str(evolve.MAX_AMOUNT)}
        saturated = evolve.generate_policies(near_limit)[0]
        keys = {(item.max_hops, item.sizes, item.min_net) for item in saturated}
        self.assertEqual(len(saturated), len(keys))
        self.assertTrue(all(max(item.sizes) <= evolve.MAX_AMOUNT for item in saturated))

    def test_archive_rejects_reorg_gaps_chain_mixing_and_nonmonotonic_time(self):
        for overrides in (
                {"block_height": 110}, {"parent_hash": "0x" + "0" * 64}, {"chain_id": 56},
                {"block_timestamp_ms": 1}, {"block_hash": f"0x{100:064x}"},
                {"data_evidence": "endpoint_snapshot"}):
            with self.subTest(overrides=overrides), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "archive.jsonl"
                path.write_bytes(encoded([snapshot(100), {**snapshot(101), **overrides}]))
                with self.assertRaises(ValueError):
                    evolve.archive_blocks(path, 10)

    def test_replay_rejects_omitted_mixed_or_unsafe_records(self):
        policy = evolve.Policy("p", 2, (10,), 20)
        blocks = [evolve.Block.parse(snapshot(number)) for number in (100, 101)]
        safe = [tick(100), tick(101)]
        self.assertEqual(evolve.read_ticks(io.BytesIO(encoded(safe)), blocks, policy), [100, 100])
        malformed = [
            safe[:1],
            safe + [tick(102)],
            [tick(101), tick(100)],
            [safe[0], {**safe[1], "decision": "unsupported_chain_or_base", "candidate": None}],
            [safe[0], {**safe[1], "execution_enabled": True}],
            [safe[0], {**safe[1], "candidate": {**safe[1]["candidate"], "executable": True}}],
            [safe[0], {**safe[1], "candidate": {**safe[1]["candidate"], "net_raw": "10"}}],
            [safe[0], {**safe[1], "candidate": {**safe[1]["candidate"], "realized_pnl": "100"}}],
            [safe[0], {**safe[1], "data_evidence": "endpoint_snapshot"}],
        ]
        for rows in malformed:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                evolve.read_ticks(io.BytesIO(encoded(rows)), blocks, policy)

    def test_replay_rejects_duplicate_json_fields(self):
        with self.assertRaises(ValueError):
            evolve.parse_object('{"version":1,"version":2}')

    def run_evolution(self, case):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            archive = workspace / "archive.jsonl"
            rows = [snapshot(number) for number in range(100, 106)]
            if case == "unclassified":
                for row in rows:
                    row["data_evidence"] = "unclassified"
            archive.write_bytes(encoded(rows))
            config = workspace / "config.json"
            invocations = workspace / "invocations.jsonl"
            base_config = {"Sizes": ["1000"], "MinNet": "1", "TestLog": str(invocations), "Case": case}
            config.write_text(json.dumps(base_config), encoding="utf-8")
            fake_engine = workspace / "fake_engine"
            fake_engine.write_text(FAKE_ENGINE, encoding="utf-8")
            fake_engine.chmod(0o700)
            result = subprocess.run(
                [sys.executable, str(Path(evolve.__file__).resolve()), "--engine", str(fake_engine),
                 "--config", str(config), "--archive", str(archive)],
                capture_output=True, text=True, timeout=30, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(config.read_bytes()), base_config)
            return json.loads(result.stdout), list(evolve.records(io.BytesIO(invocations.read_bytes())))

    def test_winner_is_selected_before_only_winner_observes_holdout(self):
        result, calls = self.run_evolution("decay")
        self.assertEqual(result["verdict"], "reject_holdout")
        self.assertEqual(result["selected_on_train"]["MaxHops"], 2)
        self.assertEqual(result["last_train_block"]["height"], 102)
        self.assertEqual(result["holdout"]["signal_blocks"], 0)
        self.assertFalse(result["activation_enabled"])
        self.assertFalse(result["execution_enabled"])
        self.assertEqual(len(calls), len(result["training_policies"]) + 1)
        self.assertEqual(calls[-1], {"hops": 2, "blocks": 6})
        self.assertTrue(all(call["blocks"] == 3 for call in calls[:-1]))
        self.assertTrue(all("holdout" not in row for row in result["training_policies"]))

    def test_persistent_signal_only_shortlists_for_review(self):
        result, _ = self.run_evolution("persistent")
        self.assertEqual(result["verdict"], "fixture_shortlist_for_review")
        self.assertEqual(result["selected_on_train"]["MinNet"], "2")
        self.assertEqual(result["holdout"]["sum_modeled_best_signal_net_raw"], "150")
        self.assertEqual(result["input_evidence_label"], "loopback_fixture")
        self.assertFalse(result["activation_enabled"])
        self.assertFalse(result["execution_enabled"])
        self.assertIsNone(result["realized_pnl"])

    def test_unclassified_archive_cannot_shortlist(self):
        result, _ = self.run_evolution("unclassified")
        self.assertEqual(result["verdict"], "reject_unclassified_evidence")
        self.assertEqual(result["holdout"]["signal_blocks"], 3)

    def test_no_training_signal_leaves_holdout_unevaluated(self):
        result, calls = self.run_evolution("no_train")
        self.assertEqual(result["verdict"], "reject_no_training_signal")
        self.assertIsNone(result["selected_on_train"])
        self.assertIsNone(result["holdout"])
        self.assertEqual(len(calls), len(result["training_policies"]))
        self.assertTrue(all(call["blocks"] == 3 for call in calls))


if __name__ == "__main__":
    unittest.main(verbosity=2)
