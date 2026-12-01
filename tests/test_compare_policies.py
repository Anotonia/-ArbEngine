"""Regression checks for the paired replay evidence verifier."""

import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import compare_policies as paired


WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
TOKEN = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
POOL1 = "0x" + "1" * 40
POOL2 = "0x" + "2" * 40
MARKET = {
    "ChainID": 1, "Base": WETH, "Sizes": ["100000", "3000000000"], "MinNet": "1",
    "GasUnits": 21000, "PriorityFee": "0", "ExtraCost": "0", "MaxHops": 2,
    "Pools": [
        {"Address": pool, "Token0": TOKEN, "Token1": WETH, "FeeBPS": 30}
        for pool in (POOL1, POOL2)
    ],
}


def parse(rows):
    return io.BytesIO("".join(json.dumps(row) + "\n" for row in rows).encode())


def snapshot(height, *, altered=False):
    return {
        "record": "arb_snapshot", "version": 1, "chain_id": 1, "block_height": height,
        "block_hash": f"0x{height:064x}", "parent_hash": f"0x{height - 1:064x}",
        "block_timestamp_ms": 1000 * height, "data_evidence": "loopback_fixture",
        "base_fee_raw": "0", "gas_limit": 30000001,
        "updates": [
            {"id": POOL1, "ra_raw": "3000000000" if altered else "4000000000", "rb_raw": "1000000000"},
            {"id": POOL2, "ra_raw": "1000000000", "rb_raw": "1000000000"},
        ],
    }


def tick(record, size=100000, cached=False, refined=False):
    rate = 9970
    updates = {item["id"]: (int(item["ra_raw"]), int(item["rb_raw"])) for item in record["updates"]}
    usd_in = size * rate * updates[POOL1][0] // (updates[POOL1][1] * 10000 + size * rate)
    weth_out = usd_in * rate * updates[POOL2][1] // (updates[POOL2][0] * 10000 + usd_in * rate)
    candidate = {
        "executable": False, "evm_simulated": False, "realized_pnl": None,
        "input_raw": str(size), "output_raw": str(weth_out),
        "gross_raw": str(weth_out - size), "net_raw": str(weth_out - size - 21000),
        "legs": [
            {"pool": POOL1, "token_in": WETH, "token_out": TOKEN, "input_raw": str(size), "output_raw": str(usd_in)},
            {"pool": POOL2, "token_in": TOKEN, "token_out": WETH, "input_raw": str(usd_in), "output_raw": str(weth_out)},
        ],
    }
    extra_probes = int(refined) * 2
    work = {"grid_probes": 4, "refinement_probes": extra_probes, "leg_quotes": 8 + extra_probes * 2, "cache_hits": 0}
    if cached:
        work = {"grid_probes": 0, "refinement_probes": 0, "leg_quotes": 0, "cache_hits": 2}
    return {
        **record, "record": "shadow_tick", "mode": "replay", "source": "archive", "capture_path": "archive",
        "execution_enabled": False, "realized_pnl": None, "decision": "none", "candidate": candidate,
        "core_ns": 10 if cached else 50, "routes_evaluated": 2, "positive_routes": 1,
        "quote_work": work, "cost_model": {
            "next_base_fee_upper_raw": "1", "max_fee_per_gas_raw": "1",
            "modeled_gas_cost_raw": "21000", "total_cost_raw": "21000",
        },
    }


class PairedTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = self.root / "market.json"
        self.config.write_text(json.dumps(MARKET))
        self.archive = self.root / "market.jsonl"
        self.rows = [snapshot(100), snapshot(101), snapshot(102, altered=True), snapshot(103, altered=True)]
        self.archive.write_bytes(parse(self.rows).read())
        self.market = paired.Market.parse(MARKET)
        self.snapshots = paired.read_snapshots(self.archive, self.market, 10)
        self.fixed = paired.Policy("fixed_uncached", 0, False)

    def decode(self, rows, policy=None):
        return paired.read_ticks(parse(rows), self.snapshots, self.market, policy or self.fixed)

    def test_strict_pairing_and_exact_quote_cost(self):
        valid = [tick(row) for row in self.rows]
        self.assertEqual(len(self.decode(valid)), 4)
        invalid = (
            [*valid[1:], valid[0]],
            valid[:-1],
            [{**valid[0], "cost_model": {**valid[0]["cost_model"], "total_cost_raw": "21001"}}, *valid[1:]],
            [{**valid[0], "candidate": {**valid[0]["candidate"], "net_raw": "77"}}, *valid[1:]],
            [{**valid[0], "candidate": {**valid[0]["candidate"], "arms": "unsafe", "executable": True}}, *valid[1:]],
            [{**valid[0], "quote_work": {**valid[0]["quote_work"], "cache_hits": 1}}, *valid[1:]],
            [{**valid[0], "quote_work": {**valid[0]["quote_work"], "refinement_probes": 1}}, *valid[1:]],
        )
        for rows in invalid:
            with self.subTest(rows=len(rows)), self.assertRaises(ValueError):
                self.decode(rows)

    def test_quote_repricing_rejects_bad_path_and_fixed_input(self):
        valid = [tick(row) for row in self.rows]
        first = valid[0]
        candidate = first["candidate"]
        first_leg, second_leg = candidate["legs"]
        tampered = {**candidate, "legs": [{**first_leg, "output_raw": "555"}, second_leg]}
        for row in ({**first, "candidate": tampered}, tick(self.rows[0], size=200000)):
            with self.subTest(row=row), self.assertRaises(ValueError):
                self.decode([row, *valid[1:]])

    def test_fees_match_odd_block_gas_limit(self):
        block = self.snapshots[0]
        # An odd block gas limit allows one more unit above the half-block gas target.
        odd = paired.Snapshot(block.block, 30000000, 30000001, block.reserves, True)
        fees = paired.expected_fees(odd, self.market)
        self.assertEqual(fees["next_base_fee_upper_raw"], "33750000")
        more = paired.Snapshot(block.block, 120000000, 30000001, block.reserves, True)
        self.assertEqual(paired.expected_fees(more, self.market)["next_base_fee_upper_raw"], "135000001")

    def test_paired_report_separates_cache_benefits_and_modeled_net(self):
        args = SimpleNamespace(engine=self.config, archive=self.archive, config=self.config,
                               refinements=5, runs=3, max_blocks=10, timeout=1)
        invocations = []

        def replay(_binary, _archive, config_path, snapshots, market, policy, _timeout):
            config = json.loads(config_path.read_text())
            self.assertEqual(config, {**MARKET, **policy.overrides()})
            invocations.append(policy.name)
            rows = [
                tick(row, size=200000 if policy.refinements else 100000,
                     cached=policy.cache and not snap.starts_reserve_episode, refined=bool(policy.refinements))
                for row, snap in zip(self.rows, snapshots)
            ]
            return paired.read_ticks(parse(rows), snapshots, market, policy)

        with mock.patch.object(paired, "run_replay", replay):
            report = paired.compare(args)
        self.assertEqual(len(invocations), 12)
        self.assertEqual(len(set(invocations[:4])), 4)
        cache = report["deltas"]["fixed_cache"]
        self.assertEqual(cache["additional_leg_quotes"], -16)
        self.assertEqual(cache["modeled_net_delta_raw"], "0")
        gain = report["deltas"]["uncached_refinement"]
        self.assertGreater(int(gain["modeled_net_delta_raw"]), 0)
        self.assertLess(int(gain["reserve_episode_modeled_net_delta_raw"]), int(gain["modeled_net_delta_raw"]))
        self.assertEqual(gain["additional_leg_quotes"], 16)
        self.assertEqual(report["policies"]["fixed_cached"]["core_ns"]["p50"], 10)
        self.assertEqual(report["policies"]["fixed_cached"]["core_ns"]["p99"], 50)
        self.assertEqual([row["starts_reserve_episode"] for row in report["paired_blocks"]], [True, False, True, False])
        self.assertEqual(report["paired_blocks"][0]["refined_input_raw"], "200000")
        self.assertIsNone(report["realized_pnl"])
        self.assertFalse(report["execution_enabled"])

    def test_detects_cache_drift_and_refinement_regression(self):
        base = self.decode([tick(row) for row in self.rows])
        # A drift may still be internally arithmetically valid, so the pair itself must be checked.
        policy = paired.Policy("refined", 3, False)
        refined = self.decode([tick(row, size=200000) for row in self.rows], policy)
        policies = (
            self.fixed, paired.Policy("fixed_cached", 0, True), policy, paired.Policy("refined_cached", 3, True),
        )
        table = {item.name: [values] for item, values in zip(policies, (base, base, refined, refined))}
        paired.validate_paired(table, policies, self.snapshots)
        drift = {**table, "refined_cached": [base]}
        with self.assertRaisesRegex(ValueError, "cache changed economics"):
            paired.validate_paired(drift, policies, self.snapshots)
        lower = list(refined)
        lower[0] = paired.Tick(None, 0, 0, 2, 0, lower[0].work, 50)
        regression = {**table, "refined": [lower], "refined_cached": [lower]}
        with self.assertRaisesRegex(ValueError, "refinement reduced modeled net"):
            paired.validate_paired(regression, policies, self.snapshots)


if __name__ == "__main__":
    unittest.main(verbosity=2)
