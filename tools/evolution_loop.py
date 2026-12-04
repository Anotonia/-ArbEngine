#!/usr/bin/env python3
"""Walk forward over unseen holdouts and retain an auditable research lineage."""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile

if __package__:
    from . import compare_policies as paired
    from . import compare_survival as survival
    from . import evolve
    from . import strategy_batch
else:
    import compare_policies as paired
    import compare_survival as survival
    import evolve
    import strategy_batch


SCHEMA_VERSION = 1
CONFIRMATIONS = 2
MIN_SURVIVORS = 2
MAX_BLOCKS = 10000
MAX_STATE_BYTES = 48 * 1024 * 1024
TIMING_FIELDS = {"wall_ns", "process_wall_ns", "sum_process_and_validation_wall_ns", "reprice_ns_nearest_rank", "training_workers"}


def digest(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def stable(value):
    """Strip machine timing from the decisions and their reproducibility checks."""
    if isinstance(value, dict):
        return {key: stable(item) for key, item in value.items() if key not in TIMING_FIELDS}
    if isinstance(value, list):
        return [stable(item) for item in value]
    return value


def research_flags():
    return {"activation_enabled": False, "execution_enabled": False, "realized_pnl": None}


def economics(row):
    metrics = row["metrics"]
    return (
        int(metrics["surviving_target_modeled_net_raw"]),
        int(metrics["episode_surviving_net_raw"]),
        metrics["survives"],
    )


def work(row):
    return row["metrics"]["quote_work"]["leg_quotes"]


def decision_for(report, incumbent, previous_pending):
    holdout = report["holdout"]
    baseline, candidate = holdout["baseline"], holdout["champion"]
    current = holdout.get("incumbent", baseline)
    if current["policy"]["id"] != incumbent["id"]:
        raise ValueError("holdout omitted the current incumbent")
    source = report["provenance"]["data_evidence"]
    if source == "unclassified":
        return "pause_unclassified", incumbent, None
    if not any(row["metrics"]["survives"] for row in (baseline, current, candidate)):
        return "pause_no_signal", incumbent, None
    if incumbent["id"] != "baseline" and any(a > b for a, b in zip(economics(baseline), economics(current))):
        return "fallback_baseline", baseline["policy"], None
    if candidate["policy"]["id"] == incumbent["id"]:
        return "retain_incumbent", incumbent, None
    a, b = economics(current), economics(candidate)
    if b[2] < MIN_SURVIVORS:
        return "reject_insufficient_survivors", incumbent, None
    if any(challenger < reference for reference, challenger in zip(a, b)) or work(candidate) > work(current):
        return "reject_regression", incumbent, None
    if a == b and work(candidate) == work(current):
        return "retain_equal", incumbent, None
    identity = candidate["policy"]["id"]
    wins = (previous_pending["windows"] + 1
            if previous_pending and previous_pending["policy_id"] == identity else 1)
    if wins >= CONFIRMATIONS:
        return "advance_shadow", candidate["policy"], None
    return "pending_confirmation", incumbent, {"policy_id": identity, "windows": wins}


def next_exploration(prior):
    return "broaden" if prior and prior["decision"] in {
        "pause_no_signal", "fallback_baseline", "reject_regression", "reject_insufficient_survivors",
    } else "refine"


def make_epoch(epochs, identity, report, incumbent, pending, prefix_sha, slice_sha):
    decision, updated, confirmation = decision_for(report, incumbent, pending)
    split = report["split"]
    index = len(epochs) + 1
    entry = {
        "round": index,
        "previous_digest": epochs[-1]["digest"] if epochs else digest(identity),
        "prefix_sha256": prefix_sha,
        "slice_sha256": slice_sha,
        "train_first_height": split["training_first_height"],
        "train_last_height": split["training_last_height"],
        "holdout_first_height": split["holdout_first_height"],
        "holdout_last_height": split["holdout_last_height"],
        "incumbent_before": incumbent["id"],
        "incumbent_after": updated["id"],
        "challenger": report["champion"]["policy"]["id"],
        "decision": decision,
        "exploration": next_exploration(epochs[-1] if epochs else None),
        "pending": confirmation,
        "batch_digest": digest(report),
        "report": report,
    }
    entry["digest"] = digest(entry)
    return entry, updated, confirmation


def load_checkpoint(path):
    if path.stat().st_size > MAX_STATE_BYTES:
        raise ValueError("evolution state exceeds size limit")
    state = evolve.parse_object(path.read_bytes())
    if (state["record"] != "arb_evolution_state" or state["version"] != SCHEMA_VERSION or
            not isinstance(state["epochs"], list) or set(state) != {
                "record", "version", "identity", "epochs", "baseline", "incumbent", "pending",
            }):
        raise ValueError("unrecognized evolution state format")
    anchor = state["identity"]
    incumbent, pending, epochs = state["baseline"], None, []
    if incumbent["id"] != "baseline":
        raise ValueError("invalid evolution baseline")
    for entry in state["epochs"]:
        report = entry["report"]
        if any(report.get(key) is not value for key, value in research_flags().items()):
            raise ValueError("unsafe policy report")
        if (report["provenance"]["engine_sha256"] != anchor["engine_sha256"] or
                report["provenance"]["config_sha256"] != anchor["config_sha256"] or
                report["provenance"]["archive_sha256"] != entry["slice_sha256"]):
            raise ValueError("checkpoint provenance differs from its anchor")
        train_first, train_last = entry["train_first_height"], entry["train_last_height"]
        holdout_first, holdout_last = entry["holdout_first_height"], entry["holdout_last_height"]
        if (train_last - train_first + 1 != anchor["train_blocks"] or
                holdout_last - holdout_first + 1 != anchor["holdout_blocks"] or
                holdout_first != train_last + 1 or
                (epochs and holdout_first != epochs[-1]["holdout_last_height"] + 1)):
            raise ValueError("checkpoint ranges are not consecutive disjoint holdouts")
        expected, incumbent, pending = make_epoch(
            epochs, anchor, report, incumbent, pending, entry["prefix_sha256"], entry["slice_sha256"],
        )
        if expected != entry:
            raise ValueError("evolution state audit chain differs")
        epochs.append(entry)
    if state["incumbent"] != incumbent or state["pending"] != pending:
        raise ValueError("evolution checkpoint differs from its ledger")
    return state


@contextmanager
def lock_state(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def save_checkpoint(path, state):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix=".evolution-", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(state, handle, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def public_report(state, new_epochs=0, remaining_blocks=None):
    epochs = []
    for entry in state["epochs"]:
        compact = {key: value for key, value in entry.items() if key != "report"}
        holdout = entry["report"]["holdout"]
        compact["holdout"] = {
            "baseline": holdout["baseline"],
            "incumbent": holdout.get("incumbent", holdout["baseline"]),
            "challenger": holdout["champion"],
        }
        compact["generation"] = entry["report"]["generation"]
        epochs.append(compact)
    return {
        "record": "arb_evolution_loop", "version": SCHEMA_VERSION,
        "identity": state["identity"], "incumbent": state["incumbent"], "pending": state["pending"],
        "epochs": epochs, "new_epochs": new_epochs, "remaining_blocks": remaining_blocks,
        **research_flags(),
    }


def validate_limits(args):
    if not (12 <= args.train_blocks <= 1000 and 4 <= args.holdout_blocks <= 512 and
            1 <= args.max_epochs <= 16 and 4 <= args.max_candidates <= 32 and 1 <= args.workers <= 4 and
            1 <= args.timeout <= 120):
        raise ValueError("evolution limits are out of range")


def prepare(args):
    validate_limits(args)
    paths = [path.resolve(strict=True) for path in (args.engine, args.config, args.archive)]
    binary, config_file, source = paths
    state_path = args.state.resolve()
    if state_path in paths or state_path.with_name(state_path.name + ".lock") in paths:
        raise ValueError("state and lock paths must be separate from inputs")
    with config_file.open("rb") as handle:
        raw_config = handle.read(evolve.MAX_RECORD_BYTES + 1)
    if len(raw_config) > evolve.MAX_RECORD_BYTES or source.stat().st_size > evolve.MAX_ARCHIVE_BYTES:
        raise ValueError("input size exceeds evolution bounds")
    config = evolve.parse_object(raw_config)
    market = paired.Market.parse(config)
    refinement = paired.amount(config.get("SizeRefinements", 0), "SizeRefinements", config=True, zero=True)
    if refinement > 32:
        raise ValueError("invalid SizeRefinements")
    baseline = strategy_batch.Policy(market.sizes, market.max_hops, market.min_net, refinement).record()
    identity = {
        "engine_sha256": evolve.sha256(binary),
        "config_sha256": hashlib.sha256(raw_config).hexdigest(),
        "train_blocks": args.train_blocks,
        "holdout_blocks": args.holdout_blocks,
        "candidate_limit": args.max_candidates,
        "confirmations_required": CONFIRMATIONS,
        "scenario": strategy_batch.SCENARIO.settings(),
    }
    return binary, config_file, source, state_path, market, baseline, identity


def verify_prefix(state, archive, lines):
    consumed = 0
    last_end = 0
    prefix = hashlib.sha256()
    for entry in state["epochs"]:
        start = state["identity"]["train_blocks"] + consumed
        end = start + state["identity"]["holdout_blocks"]
        prefix.update(b"".join(lines[last_end:end]))
        if (end > len(lines) or prefix.hexdigest() != entry["prefix_sha256"] or
                (archive[start].block.height, archive[end-1].block.height) !=
                (entry["holdout_first_height"], entry["holdout_last_height"])):
            raise ValueError("archive prefix changed or no longer extends the checkpoint")
        consumed += state["identity"]["holdout_blocks"]
        last_end = end
    return consumed, prefix, last_end


def run(args):
    binary, config, source, target, market, baseline, identity = prepare(args)
    source_hash = evolve.sha256(source)
    raw_archive = source.read_bytes()
    lines = raw_archive.splitlines(keepends=True)
    archive = survival.read_archive(source, market, MAX_BLOCKS)
    if len(lines) != len(archive) or hashlib.sha256(raw_archive).hexdigest() != source_hash:
        raise ValueError("archive changed before evolution")
    with lock_state(target):
        state = load_checkpoint(target) if target.exists() else {
            "record": "arb_evolution_state", "version": SCHEMA_VERSION, "identity": identity,
            "epochs": [], "baseline": baseline, "incumbent": baseline, "pending": None,
        }
        if state["identity"] != identity or state["baseline"] != baseline:
            raise ValueError("state and current research configuration differ")
        consumed, prefix, previous_end = verify_prefix(state, archive, lines)
        epochs = state["epochs"]
        completed = 0
        with tempfile.TemporaryDirectory(prefix="arb-walk-forward-") as directory:
            current_archive = Path(directory) / "epoch.jsonl"
            while completed < args.max_epochs:
                start = consumed
                end = start + args.train_blocks + args.holdout_blocks
                if end > len(lines):
                    break
                segment = b"".join(lines[start:end])
                current_archive.write_bytes(segment)
                report = strategy_batch.run(argparse.Namespace(
                    engine=binary, config=config, archive=current_archive, max_candidates=args.max_candidates,
                    workers=args.workers, max_blocks=end-start, train_percent=65, timeout=args.timeout,
                    split_blocks=args.train_blocks, incumbent=state["incumbent"],
                    prior_feedback={"exploration": next_exploration(epochs[-1] if epochs else None)},
                ))
                if (evolve.sha256(source) != source_hash or evolve.sha256(config) != identity["config_sha256"] or
                        report["provenance"]["engine_sha256"] != identity["engine_sha256"]):
                    raise ValueError("research inputs changed during evolution")
                prefix.update(b"".join(lines[previous_end:end]))
                entry, incumbent, pending = make_epoch(
                    epochs, identity, stable(report), state["incumbent"], state["pending"],
                    prefix.hexdigest(), hashlib.sha256(segment).hexdigest(),
                )
                previous_end = end
                epochs.append(entry)
                state["incumbent"], state["pending"] = incumbent, pending
                save_checkpoint(target, state)
                consumed += args.holdout_blocks
                completed += 1
        if not target.exists():
            save_checkpoint(target, state)
        return public_report(state, completed, max(0, len(lines) - args.train_blocks - consumed))


def add_arguments(parser):
    for argument in ("engine", "config", "archive", "state"):
        parser.add_argument("--" + argument, required=True, type=Path)
    parser.add_argument("--train-blocks", type=int, default=72)
    parser.add_argument("--holdout-blocks", type=int, default=36)
    parser.add_argument("--max-epochs", type=int, default=4)
    parser.add_argument("--max-candidates", type=int, default=18)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--timeout", type=int, default=30)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    try:
        print(json.dumps(run(parser.parse_args()), sort_keys=True))
    except (ValueError, KeyError, TypeError, OSError, RecursionError) as error:
        parser.exit(2, f"evolution loop rejected: {error}\n")


if __name__ == "__main__":
    main()
