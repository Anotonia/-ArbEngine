#!/usr/bin/env python3
"""Evaluate bounded shadow policies on a chronological replay archive."""

import argparse
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile


MAX_AMOUNT = (1 << 128) - 1
MAX_POOL_RESERVE = (1 << 112) - 1
MAX_UNSIGNED = (1 << 64) - 1
MAX_RECORD_BYTES = 64 * 1024
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
HASH = re.compile(r"0x[0-9a-f]{64}")
DECIMAL = re.compile(r"0|[1-9][0-9]{0,38}")
EVIDENCE_LABELS = ("unclassified", "loopback_fixture", "endpoint_snapshot")
SHORTLIST_VERDICTS = {
    "unclassified": "reject_unclassified_evidence",
    "loopback_fixture": "fixture_shortlist_for_review",
    "endpoint_snapshot": "endpoint_archive_shortlist_for_review",
}


def unique_fields(items):
    fields = {}
    for key, value in items:
        if key in fields:
            raise ValueError(f"duplicate JSON field {key}")
        fields[key] = value
    return fields


def reject_constant(value):
    raise ValueError(f"invalid JSON constant {value}")


def parse_object(content):
    if isinstance(content, bytes):
        content = content.decode("utf-8")
    obj = json.loads(content, object_pairs_hook=unique_fields, parse_constant=reject_constant)
    if not isinstance(obj, dict):
        raise ValueError("expected a JSON object")
    return obj


def raw_amount(value, name, allow_int=False):
    if allow_int and type(value) is int:
        amount = value
    elif isinstance(value, str) and DECIMAL.fullmatch(value):
        amount = int(value)
    else:
        raise ValueError(f"invalid {name}")
    if not 0 < amount <= MAX_AMOUNT:
        raise ValueError(f"{name} out of range")
    return amount


def unsigned(value, name):
    if type(value) is not int or not 0 <= value <= MAX_UNSIGNED:
        raise ValueError(f"invalid {name}")
    return value


def records(handle):
    while line := handle.readline(MAX_RECORD_BYTES + 1):
        if len(line) > MAX_RECORD_BYTES:
            raise ValueError("JSONL record exceeds size limit")
        yield parse_object(line)


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(64 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True)
class Block:
    chain: int
    height: int
    hash: str
    parent: str
    timestamp_ms: int
    evidence: str

    @classmethod
    def parse(cls, row):
        block_hash = row.get("block_hash")
        parent = row.get("parent_hash")
        if not all(isinstance(value, str) and HASH.fullmatch(value) and int(value, 16)
                   for value in (block_hash, parent)):
            raise ValueError("invalid block hash")
        evidence = row.get("data_evidence")
        if evidence not in EVIDENCE_LABELS:
            raise ValueError("unknown replay evidence label")
        return cls(
            unsigned(row.get("chain_id"), "chain_id"),
            unsigned(row.get("block_height"), "block_height"),
            block_hash,
            parent,
            unsigned(row.get("block_timestamp_ms"), "block_timestamp_ms"),
            evidence,
        )


def archive_blocks(archive, max_blocks):
    blocks = []
    hashes = set()
    with archive.open("rb") as handle:
        for row in records(handle):
            if row.get("record") != "arb_snapshot" or type(row.get("version")) is not int or row["version"] != 1:
                raise ValueError("unsupported snapshot record")
            if len(blocks) == max_blocks:
                raise ValueError("archive exceeds block limit")
            block = Block.parse(row)
            if not all((block.chain, block.height, block.timestamp_ms)) or block.hash in hashes or block.hash == block.parent:
                raise ValueError("invalid archive block identity")
            if blocks:
                last = blocks[-1]
                if (block.chain != last.chain or block.height != last.height + 1 or block.evidence != last.evidence
                        or block.parent != last.hash or block.timestamp_ms <= last.timestamp_ms):
                    raise ValueError("non-contiguous or non-chronological archive")
            blocks.append(block)
            hashes.add(block.hash)
    return blocks


def copy_training_prefix(archive, target, split):
    with archive.open("rb") as source, target.open("wb") as destination:
        for _ in range(split):
            line = source.readline(MAX_RECORD_BYTES + 1)
            if not line or len(line) > MAX_RECORD_BYTES:
                raise ValueError("archive changed before training")
            destination.write(line)


@dataclass(frozen=True)
class Policy:
    name: str
    max_hops: int
    sizes: tuple[int, ...]
    min_net: int

    def overrides(self):
        return {
            "MaxHops": self.max_hops,
            "Sizes": [str(size) for size in self.sizes],
            "MinNet": str(self.min_net),
        }

    def report(self):
        return {"id": self.name, **self.overrides()}


def generate_policies(config):
    supplied_sizes = config.get("Sizes")
    if not isinstance(supplied_sizes, list) or not 1 <= len(supplied_sizes) <= 64:
        raise ValueError("expected 1 to 64 Sizes")
    sizes = tuple(sorted({raw_amount(size, "size", allow_int=True) for size in supplied_sizes}))
    min_net = raw_amount(config.get("MinNet"), "MinNet", allow_int=True)
    max_hops = unsigned(config.get("MaxHops", 3), "MaxHops")
    if not 2 <= max_hops <= 4:
        raise ValueError("MaxHops out of range")
    anchor = sizes[len(sizes) // 2]
    portfolios = {
        "small": tuple(sorted({max(1, anchor // 4), max(1, anchor // 2), anchor})),
        "large": tuple(sorted({anchor, min(MAX_AMOUNT, 2 * anchor), min(MAX_AMOUNT, 4 * anchor)})),
    }
    policies = [Policy("baseline", max_hops, sizes, min_net)]
    seen = {(max_hops, sizes, min_net)}
    for hops in (2, 3, 4):
        for name, grid in portfolios.items():
            for label, floor in (("baseline", min_net), ("strict", min(MAX_AMOUNT, 2 * min_net))):
                identity = (hops, grid, floor)
                if identity not in seen:
                    policies.append(Policy(f"{hops}h-{name}-{label}", hops, grid, floor))
                    seen.add(identity)
    return policies, anchor


def read_ticks(handle, blocks, policy):
    modeled_net = []
    for row in records(handle):
        if (row.get("record") != "shadow_tick" or row.get("mode") != "replay"
                or row.get("source") != "archive" or row.get("execution_enabled") is not False
                or "realized_pnl" not in row or row["realized_pnl"] is not None):
            raise ValueError("unexpected replay record or unsafe execution state")
        index = len(modeled_net)
        if index >= len(blocks) or Block.parse(row) != blocks[index]:
            raise ValueError("replay block sequence differs from the archive")
        candidate = row.get("candidate")
        if row.get("decision") == "no_candidate" and "candidate" in row and candidate is None:
            modeled_net.append(0)
        elif row.get("decision") == "none" and isinstance(candidate, dict):
            if (candidate.get("executable") is not False or candidate.get("evm_simulated") is not False
                    or "realized_pnl" not in candidate or candidate["realized_pnl"] is not None):
                raise ValueError("invalid shadow candidate execution state")
            value = raw_amount(candidate.get("net_raw"), "modeled net")
            if not policy.min_net <= value < MAX_POOL_RESERVE:
                raise ValueError("candidate outside policy and pool bounds")
            modeled_net.append(value)
        else:
            raise ValueError("unsupported or inconsistent shadow decision")
    if len(modeled_net) != len(blocks):
        raise ValueError("replay omitted archive blocks")
    return modeled_net


def replay_policy(binary, config, archive, blocks, policy, timeout):
    with tempfile.TemporaryDirectory(prefix="arb-evolve-") as temporary:
        policy_path = Path(temporary) / "policy.json"
        policy_path.write_text(json.dumps({**config, **policy.overrides()}), encoding="utf-8")
        with tempfile.TemporaryFile() as logs:
            try:
                execution = subprocess.run(
                    [str(binary), "--mode", "replay", "--config", str(policy_path), "--archive", str(archive)],
                    stdin=subprocess.DEVNULL, stdout=logs, stderr=subprocess.DEVNULL,
                    timeout=timeout, check=False,
                )
            except subprocess.TimeoutExpired as error:
                raise ValueError(f"policy {policy.name} replay exceeded {timeout} seconds") from error
            if execution.returncode:
                raise ValueError(f"policy {policy.name} replay exited {execution.returncode}")
            logs.seek(0)
            return read_ticks(logs, blocks, policy)


def summary(values):
    count = sum(value > 0 for value in values)
    return {
        "blocks": len(values),
        "signal_blocks": count,
        "signal_coverage_bps": count * 10000 // len(values),
        "sum_modeled_best_signal_net_raw": str(sum(values)),
    }


def rank(training_rows, minimum):
    eligible = [row for row in training_rows if row["train"]["signal_blocks"] >= minimum]
    return sorted(eligible, key=lambda row: (
        -int(row["train"]["sum_modeled_best_signal_net_raw"]),
        -row["train"]["signal_blocks"],
        row["policy"]["MaxHops"],
        len(row["policy"]["Sizes"]),
        -int(row["policy"]["MinNet"]),
        row["policy"]["id"],
    ))


def research(args):
    if not 1000 <= args.train_bps <= 9000:
        raise ValueError("train fraction must be 1000–9000 basis points")
    if not 4 <= args.max_blocks <= 100_000 or not 1 <= args.timeout <= 300:
        raise ValueError("block or timeout limit out of range")
    if args.min_train_signals < 1 or args.min_holdout_signals < 1:
        raise ValueError("signal thresholds must be positive")
    if not 0 <= args.min_holdout_coverage_bps <= 10000:
        raise ValueError("holdout coverage threshold out of range")

    binary = args.engine.resolve(strict=True)
    archive = args.archive.resolve(strict=True)
    with args.config.open("rb") as handle:
        config_bytes = handle.read(MAX_RECORD_BYTES + 1)
    if len(config_bytes) > MAX_RECORD_BYTES:
        raise ValueError("configuration exceeds size limit")
    if archive.stat().st_size > MAX_ARCHIVE_BYTES:
        raise ValueError("archive exceeds size limit")
    archive_digest = sha256(archive)
    binary_digest = sha256(binary)
    config = parse_object(config_bytes)
    blocks = archive_blocks(archive, args.max_blocks)
    split = len(blocks) * args.train_bps // 10000
    if split < max(2, args.min_train_signals) or len(blocks) - split < max(2, args.min_holdout_signals):
        raise ValueError("insufficient chronological train/holdout blocks")
    policies, anchor = generate_policies(config)

    train_scores = {}
    training_rows = []
    train_blocks = blocks[:split]
    with tempfile.TemporaryDirectory(prefix="arb-train-") as temporary:
        train_archive = Path(temporary) / "train.jsonl"
        copy_training_prefix(archive, train_archive, split)
        for policy in policies:
            scores = replay_policy(binary, config, train_archive, train_blocks, policy, args.timeout)
            train_scores[policy.name] = scores
            training_rows.append({"policy": policy.report(), "train": summary(scores)})

    ranked = rank(training_rows, args.min_train_signals)
    selection = None
    holdout = None
    verdict = "reject_no_training_signal"
    if ranked:
        selection = ranked[0]["policy"]
        selected_policy = next(policy for policy in policies if policy.name == selection["id"])
        scores = replay_policy(binary, config, archive, blocks, selected_policy, args.timeout)
        if scores[:split] != train_scores[selected_policy.name]:
            raise ValueError("selected policy did not reproduce training evidence")
        holdout = summary(scores[split:])
        verdict = "reject_holdout"
        if (holdout["signal_blocks"] >= args.min_holdout_signals
                and holdout["signal_coverage_bps"] >= args.min_holdout_coverage_bps):
            verdict = SHORTLIST_VERDICTS[blocks[0].evidence]

    if sha256(archive) != archive_digest or sha256(binary) != binary_digest:
        raise ValueError("replay inputs changed during evaluation")

    return {
        "record": "arb_evolution_report",
        "version": 1,
        "objective": "sum_one_modeled_best_signal_per_block",
        "evidence_scope": "archived_shadow_replay_only",
        "input_evidence_label": blocks[0].evidence,
        "archive_sha256": archive_digest,
        "engine_sha256": binary_digest,
        "base_config_sha256": hashlib.sha256(config_bytes).hexdigest(),
        "chain_id": blocks[0].chain,
        "first_block": {"height": blocks[0].height, "hash": blocks[0].hash},
        "last_train_block": {"height": blocks[split - 1].height, "hash": blocks[split - 1].hash},
        "last_block": {"height": blocks[-1].height, "hash": blocks[-1].hash},
        "anchor_raw": str(anchor),
        "training_policies": training_rows,
        "thresholds": {
            "train_bps": args.train_bps,
            "min_train_signals": args.min_train_signals,
            "min_holdout_signals": args.min_holdout_signals,
            "min_holdout_coverage_bps": args.min_holdout_coverage_bps,
        },
        "selected_on_train": selection,
        "holdout": holdout,
        "verdict": verdict,
        "activation_enabled": False,
        "execution_enabled": False,
        "realized_pnl": None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("engine", "config", "archive"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--train-bps", type=int, default=6500)
    parser.add_argument("--min-train-signals", type=int, default=1)
    parser.add_argument("--min-holdout-signals", type=int, default=1)
    parser.add_argument("--min-holdout-coverage-bps", type=int, default=100)
    parser.add_argument("--max-blocks", type=int, default=2000)
    parser.add_argument("--timeout", type=int, default=30, help="timeout in seconds per policy")
    try:
        print(json.dumps(research(parser.parse_args()), sort_keys=True))
    except (ValueError, OSError, RecursionError) as error:
        print(f"evolution evidence rejected: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
