"""Verify that the research dispatcher reads only complete, append-only snapshots."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.shadow_evolution import ArchiveTail
from tools.evolve import MAX_RECORD_BYTES


class ArchiveTailAcceptance(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.archive = root / "incoming.jsonl"
        self.sealed = root / "sealed.jsonl"
        self.tail = ArchiveTail(self.archive)

    def append(self, value):
        with self.archive.open("ab") as stream:
            stream.write(value)

    def test_partial_final_record_remains_outside_evaluation(self):
        self.tail.scan()
        self.assertEqual(self.tail.blocks, 0)
        self.append(b'{"block":1}\n{"blo')
        self.tail.scan()
        self.assertEqual(self.tail.blocks, 1)
        self.assertEqual(self.tail.complete_bytes, 12)
        self.tail.seal(self.sealed)
        self.assertEqual(self.sealed.read_bytes(), b'{"block":1}\n')
        self.tail.scan()
        self.assertEqual(self.tail.blocks, 1)
        self.append(b'ck":2}\n')
        self.tail.scan()
        self.assertEqual(self.tail.blocks, 2)
        self.tail.seal(self.sealed)
        self.assertEqual(self.sealed.read_bytes(), self.archive.read_bytes())

    def test_snapshot_stays_at_the_observed_boundary_during_append(self):
        self.append(b"{}\n")
        self.tail.scan()
        self.append(b'{"block":2}\n')
        self.tail.seal(self.sealed)
        self.assertEqual(self.sealed.read_bytes(), b"{}\n")

    def test_seal_detects_modification_disguised_as_growth(self):
        self.append(b'{"block":1}\n')
        self.tail.scan()
        self.archive.write_bytes(b'{"block":9}\n{"block":2}\n')
        self.tail.scan()
        with self.assertRaisesRegex(ValueError, "prefix changed"):
            self.tail.seal(self.sealed)

    def test_refuses_truncation_and_inode_replacement(self):
        self.append(b"{}\n")
        self.tail.scan()
        self.archive.write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "truncated"):
            self.tail.scan()
        self.sealed.write_bytes(b"{}\n")
        self.sealed.replace(self.archive)
        with self.assertRaisesRegex(ValueError, "replaced"):
            self.tail.scan()

    def test_refuses_oversized_partial_record(self):
        self.append(b"a" * MAX_RECORD_BYTES)
        with self.assertRaisesRegex(ValueError, "record limit"):
            self.tail.scan()


if __name__ == "__main__":
    unittest.main(verbosity=2)
