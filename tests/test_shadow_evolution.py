#!/usr/bin/env python3
"""Exercise native loopback capture, archive resume, and research checkpointing."""

import fcntl
import json
import os
from pathlib import Path
import select
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import unittest

from rpc_fixture import Block, RpcFixture
from test_live import make_config, read_jsonl


ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "tools/shadow_evolution.py"
FIRST = 8201


class ResumeFixture(RpcFixture):
    """Treat already-published pinned heights as readable before polling latest."""

    def __init__(self, blocks, *, pinned_blocks=()):
        super().__init__(blocks, pinned_blocks=pinned_blocks)
        if pinned_blocks:
            self.head = pinned_blocks[-1]


class ShadowEvolutionAcceptance(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="arbengine-shadow-evolution-")
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name)
        self.market = folder / "market.json"
        self.market.write_text(json.dumps(make_config()), encoding="utf-8")
        self.archive = folder / "shadow.jsonl"
        self.state = folder / "research.json"
        now = int(time.time())
        self.blocks = [Block(FIRST + index, now - 25 + index)
                       for index in range(24)]

    def capture(self, provider, blocks, *, resume=False, backfill=0, deadline=6000):
        with provider:
            result = subprocess.run(
                [str(ENGINE), "--mode", "shadow", "--config", str(self.market),
                 "--resume-archive" if resume else "--archive", str(self.archive),
                 "--rpc-url", provider.url, "--blocks", str(blocks), "--poll-ms", "20",
                 "--max-backfill", str(backfill), "--timeout-ms", str(deadline)],
                capture_output=True, text=True, timeout=15, check=False,
            )
        self.assertEqual(provider.violations, [], provider.calls)
        self.assertTrue({method for method, _ in provider.calls} <= RpcFixture.METHODS, provider.calls)
        output = read_jsonl(result.stdout)
        self.assertTrue(all(row["execution_enabled"] is False for row in output), output)
        self.assertTrue(all(row["realized_pnl"] is None for row in output), output)
        return result, output

    def initial_capture(self, count):
        provider = RpcFixture(self.blocks[:count])
        result, rows = self.capture(provider, count)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertEqual(self.ticks(rows), [block.hash for block in self.blocks[:count]])
        self.assert_archive(count)
        return rows

    def resume(self, start, end):
        last = self.blocks[start - 1]
        provider = ResumeFixture([last, *self.blocks[start:end]], pinned_blocks=[last])
        previous = self.archive.read_bytes()
        result, rows = self.capture(provider, end - start, resume=True)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertTrue(self.archive.read_bytes().startswith(previous))
        self.assertEqual(self.ticks(rows), [block.hash for block in self.blocks[start:end]])
        self.assert_archive(end)
        event, = [row for row in rows if row.get("event") == "archive_resumed"]
        self.assertEqual((event["existing_blocks"], event["last_height"], event["last_hash"]),
                         (start, last.height, last.hash))
        self.assertGreaterEqual(provider.pinned_reads[last.height], 1)
        self.assertGreaterEqual(provider.head_polls, 2)
        return rows

    @staticmethod
    def ticks(rows):
        return [row["block_hash"] for row in rows if row["record"] == "shadow_tick"]

    def assert_archive(self, count):
        data = self.archive.read_bytes()
        self.assertTrue(data.endswith(b"\n"))
        rows = read_jsonl(data.decode())
        self.assertEqual([row["block_hash"] for row in rows],
                         [block.hash for block in self.blocks[:count]])
        self.assertTrue(all(row["data_evidence"] == "loopback_fixture" for row in rows))

    def assert_unchanged_after_rejection(self, provider, *, resume=True, reason=None, **options):
        old = self.archive.read_bytes()
        result, output = self.capture(provider, 1, resume=resume, **options)
        self.assertNotEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertEqual(self.ticks(output), [])
        self.assertEqual(self.archive.read_bytes(), old)
        if reason is not None:
            self.assertRegex(result.stdout + result.stderr, reason)

    def worker_command(self):
        return [sys.executable, str(WORKER), "--engine", str(ENGINE), "--config", str(self.market),
                "--archive", str(self.archive), "--state", str(self.state), "--train-blocks", "12",
                "--holdout-blocks", "4", "--max-candidates", "8", "--workers", "2", "--poll-ms", "50"]

    def assert_research_event(self, row):
        self.assertEqual(row["record"], "arb_shadow_evolution")
        self.assertIs(row["execution_enabled"], False)
        self.assertIs(row["activation_enabled"], False)
        self.assertIsNone(row["realized_pnl"])

    def evolve_once(self):
        run = subprocess.run(
            [*self.worker_command(), "--once"],
            capture_output=True, text=True, timeout=30, check=False,
        )
        self.assertEqual(run.returncode, 0, (run.stdout, run.stderr))
        rows = read_jsonl(run.stdout)
        self.assertTrue(rows)
        for row in rows:
            self.assert_research_event(row)
        return rows[-1]

    def test_continuous_worker_advances_after_a_concurrent_native_append(self):
        capture_rows = self.initial_capture(15)
        worker = subprocess.Popen(self.worker_command(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        seen = []
        partial = b""

        def wait_for_event(status, blocks):
            nonlocal partial
            expires = time.monotonic() + 8
            while time.monotonic() < expires:
                while b"\n" in partial:
                    line, partial = partial.split(b"\n", 1)
                    row = json.loads(line)
                    self.assert_research_event(row)
                    seen.append(row)
                    self.assertNotEqual(row["status"], "halted", row)
                    if row["status"] == status and row["complete_blocks"] == blocks:
                        return row
                remaining = max(0, expires - time.monotonic())
                readable, _, _ = select.select([worker.stdout.fileno()], [], [], remaining)
                if readable:
                    chunk = os.read(readable[0], 4096)
                    if not chunk:
                        break
                    partial += chunk
            self.fail(f"worker stopped before {status} at {blocks} blocks: {seen!r}")

        try:
            wait_for_event("waiting", 15)
            capture_rows += self.resume(15, 16)
            first = wait_for_event("advanced", 16)
            self.assertEqual((first["new_epochs"], first["completed_epochs"]), (1, 1))
            capture_rows += self.resume(16, 20)
            second = wait_for_event("advanced", 20)
            self.assertEqual((second["new_epochs"], second["completed_epochs"]), (1, 2))
            epochs = json.loads(self.state.read_bytes())["epochs"]
            self.assertEqual(len(epochs), 2)
            ticks = [row for row in capture_rows if row["record"] == "shadow_tick"]
            self.assertEqual(len(ticks), 20)
            print(json.dumps({
                "data_evidence": "loopback_fixture",
                "continuous_worker_events": seen,
                "capture_core_ns": {
                    "samples": len(ticks),
                    "median": statistics.median(row["core_ns"] for row in ticks),
                    "max": max(row["core_ns"] for row in ticks),
                },
                "holdouts": [{
                    "first": epoch["holdout_first_height"], "last": epoch["holdout_last_height"],
                    "decision": epoch["decision"],
                } for epoch in epochs],
            }, sort_keys=True))
        finally:
            if worker.poll() is None:
                worker.send_signal(signal.SIGINT)
            try:
                worker.communicate(timeout=7)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.communicate()

    def test_worker_moves_only_complete_windows_across_native_capture_restarts(self):
        self.initial_capture(15)
        waiting = self.evolve_once()
        self.assertEqual(waiting["status"], "waiting")
        self.assertEqual(waiting["complete_blocks"], 15)

        self.resume(15, 16)
        advanced = self.evolve_once()
        self.assertEqual(advanced["status"], "advanced")
        self.assertEqual(advanced["complete_blocks"], 16)
        self.assertEqual(advanced["new_epochs"], 1)
        self.assertEqual(advanced["completed_epochs"], 1)
        checkpoint = self.state.read_bytes()
        repeated = self.evolve_once()
        self.assertEqual(repeated["status"], "caught_up")
        self.assertEqual(self.state.read_bytes(), checkpoint)

        self.resume(16, 20)
        later = self.evolve_once()
        self.assertEqual(later["status"], "advanced")
        self.assertEqual(later["complete_blocks"], 20)
        self.assertEqual(later["new_epochs"], 1)
        self.assertEqual(later["completed_epochs"], 2)

        old, new = json.loads(checkpoint), json.loads(self.state.read_bytes())
        self.assertEqual(new["epochs"][:1], old["epochs"])
        self.assertEqual([(epoch["holdout_first_height"], epoch["holdout_last_height"])
                          for epoch in new["epochs"]],
                         [(FIRST + 12, FIRST + 15), (FIRST + 16, FIRST + 19)])

    def test_default_capture_refuses_existing_archive(self):
        self.initial_capture(2)
        provider = RpcFixture([self.blocks[2]])
        self.assert_unchanged_after_rejection(provider, resume=False)
        self.assertEqual(provider.calls, [])

    def test_resume_refuses_a_second_archive_writer(self):
        self.initial_capture(2)
        anchor = self.blocks[1]
        provider = ResumeFixture([anchor], pinned_blocks=[anchor])
        with self.archive.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assert_unchanged_after_rejection(provider, reason="lock archive")
        self.assertEqual(provider.calls, [])

    def test_resume_rejects_reorganized_tail_and_wrong_archived_reserves(self):
        self.initial_capture(2)
        anchor = self.blocks[1]
        replacement = Block(anchor.height, anchor.timestamp, branch=1)
        provider = ResumeFixture([replacement], pinned_blocks=[replacement])
        self.assert_unchanged_after_rejection(provider)
        self.assertGreaterEqual(provider.pinned_reads[anchor.height], 1)

        rows = read_jsonl(self.archive.read_text(encoding="utf-8"))
        row = rows[-1]["updates"][0]
        row["ra_raw"] = str(int(row["ra_raw"]) + 1)
        self.archive.write_text("".join(json.dumps(item) + "\n" for item in rows), encoding="utf-8")
        provider = ResumeFixture([anchor], pinned_blocks=[anchor])
        self.assert_unchanged_after_rejection(provider)
        self.assertTrue(any(method == "eth_call" for method, _ in provider.calls))

    def test_resume_rejects_partial_or_duplicate_archive(self):
        self.initial_capture(2)
        source = self.archive.read_bytes()
        for suffix in (b'{"record":', source.splitlines(keepends=True)[-1]):
            with self.subTest(suffix=suffix[:12]):
                self.archive.write_bytes(source + suffix)
                anchor = self.blocks[1]
                provider = ResumeFixture([anchor], pinned_blocks=[anchor])
                self.assert_unchanged_after_rejection(provider)
                self.assertFalse(any(method == "eth_call" for method, _ in provider.calls))

    def test_resume_preserves_archive_on_excess_gap_then_backfills_exactly(self):
        self.initial_capture(2)
        past = self.blocks[1:4]
        provider = ResumeFixture([self.blocks[4]], pinned_blocks=past)
        self.assert_unchanged_after_rejection(provider, backfill=1, reason="height gap")

        provider = ResumeFixture([self.blocks[4]], pinned_blocks=past)
        previous = self.archive.read_bytes()
        result, rows = self.capture(provider, 3, resume=True, backfill=2)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertEqual(self.ticks(rows), [block.hash for block in self.blocks[2:5]])
        self.assertTrue(self.archive.read_bytes().startswith(previous))
        self.assert_archive(5)

    def test_duplicate_head_without_a_new_block_times_out_without_appending(self):
        self.initial_capture(2)
        anchor = self.blocks[1]
        provider = ResumeFixture([anchor], pinned_blocks=[anchor])
        self.assert_unchanged_after_rejection(provider, deadline=500)
        self.assertGreaterEqual(provider.head_polls, 1)
        self.assert_archive(2)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python3 tests/test_shadow_evolution.py /path/to/arbengine")
    ENGINE = Path(sys.argv[1]).resolve(strict=True)
    unittest.main(argv=[sys.argv[0]], verbosity=2)
