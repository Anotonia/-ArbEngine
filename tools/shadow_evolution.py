#!/usr/bin/env python3
"""Schedule research evolution from complete rows in an actively growing shadow archive."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
from time import perf_counter_ns, sleep

if __package__:
    from . import evolution_loop, evolve
else:
    import evolution_loop
    import evolve


@contextmanager
def open_archive(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("the shadow archive must be a regular file")
        yield stream, info


class ArchiveTail:
    def __init__(self, path):
        self.path = path
        self.identity = None
        self.stamp = None
        self.complete_bytes = 0
        self.blocks = 0
        self.prefix = hashlib.sha256()

    def check_identity(self, info):
        identity = (info.st_dev, info.st_ino)
        if self.identity is not None and identity != self.identity:
            raise ValueError("the shadow archive was replaced")
        if self.stamp is not None:
            previous_size, previous_mtime = self.stamp
            if info.st_size < previous_size:
                raise ValueError("the shadow archive was truncated")
            if info.st_size == previous_size and info.st_mtime_ns != previous_mtime:
                raise ValueError("the shadow archive changed without an append")
        if info.st_size > evolve.MAX_ARCHIVE_BYTES:
            raise ValueError("the shadow archive exceeds its study byte limit")
        self.identity = identity

    def scan(self):
        try:
            with open_archive(self.path) as (source, info):
                self.check_identity(info)
                stamp = (info.st_size, info.st_mtime_ns)
                if self.stamp == stamp:
                    return
                self.stamp = stamp
                source.seek(self.complete_bytes)
                while self.complete_bytes < info.st_size:
                    remaining = info.st_size - self.complete_bytes
                    line = source.readline(min(remaining, evolve.MAX_RECORD_BYTES + 1))
                    if len(line) > evolve.MAX_RECORD_BYTES or (
                        len(line) == evolve.MAX_RECORD_BYTES and not line.endswith(b"\n")
                    ):
                        raise ValueError("a shadow archive row exceeds the record limit")
                    if not line.endswith(b"\n"):
                        break
                    self.blocks += 1
                    if self.blocks > evolution_loop.MAX_BLOCKS:
                        raise ValueError("the shadow archive exceeds its study block limit")
                    self.complete_bytes += len(line)
                    self.prefix.update(line)
        except FileNotFoundError:
            if self.identity is not None:
                raise ValueError("the shadow archive disappeared") from None

    def seal(self, destination):
        copied = hashlib.sha256()
        remaining = self.complete_bytes
        with open_archive(self.path) as (source, info), destination.open("wb") as target:
            self.check_identity(info)
            while remaining:
                chunk = source.read(min(remaining, 1024 * 1024))
                if not chunk:
                    raise ValueError("the shadow archive was truncated during snapshotting")
                copied.update(chunk)
                target.write(chunk)
                remaining -= len(chunk)
        if copied.digest() != self.prefix.digest():
            raise ValueError("the observed shadow archive prefix changed")


def emit(status, **fields):
    print(json.dumps({
        "record": "arb_shadow_evolution", "status": status, **fields, **evolution_loop.research_flags(),
    }, sort_keys=True), flush=True)


def watch(args):
    evolution_loop.validate_limits(args)
    if not 25 <= args.poll_ms <= 60000:
        raise ValueError("poll interval must be 25–60000 ms")
    args.engine = args.engine.resolve(strict=True)
    args.config = args.config.resolve(strict=True)
    args.archive = args.archive.resolve()
    args.state = args.state.resolve()
    lock_target = args.state.with_name(args.state.name + ".watch")
    lock_paths = {args.state.with_name(args.state.name + ".lock"),
                  lock_target.with_name(lock_target.name + ".lock")}
    if {args.engine, args.config, args.archive} & ({args.state} | lock_paths):
        raise ValueError("checkpoint and lock files must be separate from input paths")
    with evolution_loop.lock_state(lock_target):
        tail = ArchiveTail(args.archive)
        completed = 0
        verify_existing = args.state.exists()
        last_status = None
        while True:
            poll_started = perf_counter_ns()
            tail.scan()
            if verify_existing and not tail.blocks:
                raise ValueError("an existing research checkpoint requires its original archive")
            needed = args.train_blocks + args.holdout_blocks * (completed + 1)
            new_epochs = 0
            timings = {}
            if verify_existing or tail.blocks >= needed:
                with tempfile.TemporaryDirectory(prefix="arb-shadow-study-") as directory:
                    sealed = Path(directory) / "snapshots.jsonl"
                    tail.seal(sealed)
                    study_started = perf_counter_ns()
                    result = evolution_loop.run(argparse.Namespace(**(vars(args) | {"archive": sealed})))
                new_epochs = result["new_epochs"]
                completed = len(result["epochs"])
                verify_existing = False
                timings = {
                    "snapshot_and_dispatch_ns": study_started - poll_started,
                    "evaluation_ns": perf_counter_ns() - study_started,
                    "sealed_archive_bytes": tail.complete_bytes,
                }
                needed = args.train_blocks + args.holdout_blocks * (completed + 1)
            status = "advanced" if new_epochs else ("caught_up" if completed else "waiting")
            if new_epochs or status != last_status:
                emit(status, complete_blocks=tail.blocks, completed_epochs=completed, new_epochs=new_epochs,
                     next_complete_blocks=needed, **timings)
                last_status = status
            if args.once:
                return
            if tail.blocks < needed:
                sleep(args.poll_ms / 1000)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    evolution_loop.add_arguments(parser)
    parser.add_argument("--poll-ms", type=int, default=250)
    parser.add_argument("--once", action="store_true", help="process at most one bounded batch and exit")
    try:
        watch(parser.parse_args())
    except KeyboardInterrupt:
        return
    except (ValueError, KeyError, TypeError, OSError, RecursionError, RuntimeError, subprocess.SubprocessError) as error:
        emit("halted", reason=str(error))
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
