#!/usr/bin/env python3
"""Independent branch-recovery, retry and WebSocket shadow acceptance."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from rpc_fixture import Block, RpcFixture, block_hash
from test_live import make_config, read_jsonl
from ws_fixture import SUBSCRIBE, Script, WsFixture, head_hint


LATEST = ("eth_getBlockByNumber", "latest")


class RecoveryAcceptance(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="arbengine-recovery-acceptance-")
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name)
        self.config = folder / "market.json"
        self.archive = folder / "market-blocks.jsonl"
        self.config.write_text(json.dumps(make_config()), encoding="utf-8")
        now = int(time.time())
        self.blocks = [Block(101 + index, now - 7 + index, ratio=1300 if index % 2 == 0 else 1000)
                       for index in range(4)]

    def launch(self, mode, *options):
        result = subprocess.run(
            [str(BINARY), "--mode", mode, "--config", str(self.config),
             "--archive", str(self.archive), *options],
            capture_output=True, text=True, timeout=12, check=False,
        )
        records = read_jsonl(result.stdout)
        self.assertTrue(all(row["execution_enabled"] is False for row in records), records)
        self.assertTrue(all(row.get("realized_pnl") is None for row in records), records)
        return result, records

    def shadow(self, provider, count, *options, websocket=None, poll_ms=20):
        with provider:
            ws_options = ("--ws-url", websocket.url) if websocket else ()
            result, records = self.launch(
                "shadow", "--rpc-url", provider.url, "--blocks", str(count), "--timeout-ms", "4200",
                "--poll-ms", str(poll_ms), *options, *ws_options,
            )
        self.assertEqual(provider.violations, [], provider.calls)
        self.assertTrue(provider.calls, (result.stderr, provider.http_rejections))
        self.assertTrue({method for method, _ in provider.calls} <= RpcFixture.METHODS, provider.calls)
        return result, records

    @staticmethod
    def ticks(records):
        return [row for row in records if row["record"] == "shadow_tick"]

    @staticmethod
    def feed(records, event):
        return [row for row in records if row["record"] == "shadow_feed" and row["event"] == event]

    def assert_admitted(self, records, expected):
        expected_hashes = [block.hash for block in expected]
        self.assertEqual([row["block_hash"] for row in self.ticks(records)], expected_hashes, records)
        archive = read_jsonl(self.archive.read_text(encoding="utf-8"))
        self.assertEqual([row["block_hash"] for row in archive], expected_hashes, archive)

    def assert_failure(self, result, records, reason, accepted):
        self.assertNotEqual(result.returncode, 0, (result.stdout, result.stderr))
        failures = [row for row in records if row["record"] == "shadow_failure"]
        self.assertEqual(len(failures), 1, (result.stdout, result.stderr))
        self.assertIn(reason, failures[0]["reason"])
        self.assert_admitted(records, accepted)

    def gap_provider(self, **kwargs):
        return RpcFixture([self.blocks[0], self.blocks[-1]], pinned_blocks=self.blocks[1:3], **kwargs)

    def test_backfill_verified_gap_and_replay_parity(self):
        provider = self.gap_provider()
        result, rows = self.shadow(provider, 4, "--max-backfill", "2")
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assert_admitted(rows, self.blocks)
        captured = self.ticks(rows)
        self.assertEqual([row["capture_path"] for row in captured], ["poll", "backfill", "backfill", "poll"])
        recovery, = self.feed(rows, "backfill")
        self.assertEqual(recovery["missing_blocks"], 2)
        self.assertEqual((recovery["first_height"], recovery["tip_height"]), (102, 104))
        self.assertGreater(recovery["recovery_ns"], 0)
        self.assertEqual([row["candidate"] is not None for row in captured], [True, False, True, False])
        for block in self.blocks:
            pinned_calls = [params for method, params in provider.calls if method == "eth_call"
                            and params[1]["blockHash"] == block.hash]
            self.assertEqual(len(pinned_calls), 6, provider.calls)
            self.assertTrue(all(params[1]["requireCanonical"] for params in pinned_calls))
        self.assertGreaterEqual(sum(method == "eth_getBlockByNumber" and params[0] == hex(104)
                                    for method, params in provider.calls), 2)

        replay, replay_rows = self.launch("replay")
        self.assertEqual(replay.returncode, 0, (replay.stdout, replay.stderr))
        replayed = self.ticks(replay_rows)
        self.assertEqual([row["capture_path"] for row in replayed], ["archive"] * 4)
        keys = ("block_hash", "candidate", "cost_model", "decision", "routes_evaluated", "data_evidence")
        self.assertEqual([[row[key] for key in keys] for row in captured],
                         [[row[key] for key in keys] for row in replayed])

    def test_gap_above_limit_refused(self):
        result, rows = self.shadow(self.gap_provider(), 4, "--max-backfill", "1")
        self.assert_failure(result, rows, "height gap", self.blocks[:1])
        self.assertEqual(self.feed(rows, "backfill"), [])

    def test_disconnected_tip_emits_no_gap_candidate(self):
        tip = self.blocks[-1]
        orphan = Block(tip.height, tip.timestamp, branch=1, parent=block_hash(999))
        provider = RpcFixture([self.blocks[0], orphan], pinned_blocks=self.blocks[1:3])
        result, rows = self.shadow(provider, 4, "--max-backfill", "2")
        self.assert_failure(result, rows, "parent mismatch", self.blocks[:1])
        self.assertEqual(self.feed(rows, "backfill"), [])
        self.assertEqual(sum(method == "eth_call" for method, _ in provider.calls), 6)

    def test_tip_reorg_during_final_recheck_leaves_no_gap_records(self):
        tip = self.blocks[-1]
        replacement = Block(tip.height, tip.timestamp, branch=1)
        provider = self.gap_provider(pinned_changes={tip.height: (2, replacement)})
        result, rows = self.shadow(provider, 4, "--max-backfill", "2")
        self.assert_failure(result, rows, "canonical tip changed", self.blocks[:1])
        self.assertEqual(self.feed(rows, "backfill"), [])
        self.assertEqual(provider.pinned_reads[tip.height], 2)
        self.assertEqual(sum(method == "eth_call" for method, _ in provider.calls), 24)

    def test_future_tip_cannot_admit_partial_recovered_range(self):
        tip = self.blocks[-1]
        future = Block(tip.height, int(time.time()) + 3600)
        provider = RpcFixture([self.blocks[0], future], pinned_blocks=self.blocks[1:3])
        result, rows = self.shadow(provider, 2, "--max-backfill", "2")
        self.assert_failure(result, rows, "stale or future", self.blocks[:1])
        self.assertEqual(self.feed(rows, "backfill"), [])
        self.assertEqual(sum(method == "eth_call" for method, _ in provider.calls), 6)

    def test_retry_503_then_resume(self):
        provider = RpcFixture(self.blocks[:2], http_failures={LATEST: [200, 503]})
        result, rows = self.shadow(provider, 2, "--rpc-retries", "1")
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assert_admitted(rows, self.blocks[:2])
        retry, = self.feed(rows, "rpc_retry")
        self.assertEqual(retry["attempt"], 1)
        self.assertIn("503", retry["reason"])
        self.assertEqual(provider.http_rejections, [(LATEST, 503)])
        self.assertEqual(sum(method == "eth_chainId" for method, _ in provider.calls), 2)

    def test_retry_rechecks_chain_identity_before_admitting_another_block(self):
        provider = RpcFixture(self.blocks[:2], http_failures={LATEST: [200, 503]}, chain_ids=(1, 2))
        result, rows = self.shadow(provider, 2, "--rpc-retries", "2")
        self.assert_failure(result, rows, "chain ID differs", self.blocks[:1])
        self.assertEqual(len(self.feed(rows, "rpc_retry")), 1)
        self.assertEqual(sum(method == "eth_chainId" for method, _ in provider.calls), 2)
        self.assertEqual(provider.head_polls, 1)

    def test_retry_exhausted_stops_without_duplicate(self):
        provider = RpcFixture(self.blocks[:2], http_failures={LATEST: [200, 503, 503, 503, 503]})
        result, rows = self.shadow(provider, 2, "--rpc-retries", "2")
        self.assert_failure(result, rows, "503", self.blocks[:1])
        self.assertEqual([row["attempt"] for row in self.feed(rows, "rpc_retry")], [1, 2])
        self.assertEqual(provider.http_rejections, [(LATEST, 503)] * 3)

    def test_semantic_error_never_retried(self):
        provider = RpcFixture(self.blocks[:1], fault="wrong_token")
        result, rows = self.shadow(provider, 1, "--rpc-retries", "3")
        self.assert_failure(result, rows, "token order differs", [])
        self.assertEqual(self.feed(rows, "rpc_retry"), [])
        self.assertEqual(provider.head_polls, 1)

    def test_retry_after_interrupted_backfill_commits_once(self):
        interrupted = ("batch", self.blocks[2].hash)
        provider = self.gap_provider(http_failures={interrupted: [503]})
        result, rows = self.shadow(provider, 4, "--max-backfill", "2", "--rpc-retries", "1")
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assert_admitted(rows, self.blocks)
        events = [row["event"] for row in rows if row["record"] == "shadow_feed"]
        self.assertEqual(events, ["rpc_retry", "backfill"])
        self.assertEqual(provider.http_rejections, [(interrupted, 503)])

    def require_websocket(self, rows):
        unavailable = {"WebSocket support unavailable in libcurl build",
                       "WebSocket support or bounded DNS unavailable in libcurl runtime"}
        for event in self.feed(rows, "ws_fallback"):
            if event.get("reason") in unavailable:
                self.skipTest(event["reason"])

    def test_websocket_hint_cannot_override_http_canonical_head(self):
        false_head = Block(802, self.blocks[1].timestamp, branch=1)
        with WsFixture([Script(hints=(head_hint(false_head),), split=True)]) as websocket:
            result, rows = self.shadow(RpcFixture(self.blocks[:2]), 2, websocket=websocket, poll_ms=160)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.require_websocket(rows)
        self.assertEqual(websocket.violations, [])
        self.assertEqual(websocket.subscriptions, [SUBSCRIBE])
        self.assert_admitted(rows, self.blocks[:2])
        self.assertEqual([row["capture_path"] for row in self.ticks(rows)], ["poll", "websocket_hint"])
        self.assertEqual(self.feed(rows, "ws_fallback"), [])

    def test_websocket_disconnect_falls_back_and_reconnects(self):
        scripts = [Script(close=True), Script(hints=(head_hint(self.blocks[1]),))]
        provider = RpcFixture(([self.blocks[0]] * 7) + self.blocks[1:2])
        with WsFixture(scripts) as websocket:
            result, rows = self.shadow(provider, 2, websocket=websocket, poll_ms=75)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.require_websocket(rows)
        self.assertEqual(websocket.violations, [])
        self.assertEqual(websocket.subscriptions, [SUBSCRIBE, SUBSCRIBE])
        self.assert_admitted(rows, self.blocks[:2])
        events = [row["event"] for row in rows if row["record"] == "shadow_feed"]
        self.assertEqual(events, ["ws_fallback", "ws_reconnected"])


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python3 tests/test_recovery.py /path/to/arbengine")
    BINARY = Path(sys.argv[1]).resolve(strict=True)
    unittest.main(argv=[sys.argv[0]], verbosity=2)
