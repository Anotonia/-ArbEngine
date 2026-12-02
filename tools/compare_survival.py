#!/usr/bin/env python3
"""Compare archived shadow-signal survival under matched delay and slippage scenarios."""

import argparse
from collections import Counter
from dataclasses import dataclass
import hashlib
import itertools
import json
from pathlib import Path
import subprocess
import sys
import tempfile

if __package__:
    from . import compare_policies as paired
    from . import evolve
else:
    import compare_policies as paired
    import evolve


STATUSES = ("survives", "slippage_rejected", "below_min_net", "fee_cap_exceeded",
            "too_late", "gas_limit_exceeded", "censored_end")
ASSESSMENT_FIELDS = ("target_output_raw", "target_cost_raw", "target_fee_per_gas_raw", "target_net_raw")


@dataclass(frozen=True)
class ArchiveRow:
    prices: paired.Snapshot
    observed: int

    @property
    def block(self):
        return self.prices.block


@dataclass(frozen=True)
class Scenario:
    horizon: int
    slippage_bps: int
    latency_ms: int

    def settings(self):
        return {
            "horizon_blocks": self.horizon,
            "slippage_bps": self.slippage_bps,
            "decision_latency_ms": self.latency_ms,
        }


@dataclass(frozen=True)
class Origin:
    index: int
    path: tuple
    size: int
    output: int
    net: int


@dataclass(frozen=True)
class Tick:
    origin: Origin
    decision: str
    target_net: object
    reprice_ns: object


def read_archive(path, market, max_blocks):
    prices = paired.read_snapshots(path, market, max_blocks)
    archive = []
    with path.open("rb") as handle:
        for index, row in enumerate(evolve.records(handle)):
            if index >= len(prices) or evolve.Block.parse(row) != prices[index].block:
                raise ValueError("archive changed while reading observation clocks")
            observed = evolve.unsigned(row.get("observed_ms"), "observed_ms")
            if observed < prices[index].block.timestamp_ms or (archive and observed < archive[-1].observed):
                raise ValueError("archive observation clocks are invalid")
            archive.append(ArchiveRow(prices[index], observed))
    if not archive or len(archive) != len(prices):
        raise ValueError("empty or changed archive")
    return archive


def exact_fields(row, expected):
    for key, value in expected.items():
        if key not in row or type(row[key]) is not type(value) or row[key] != value:
            raise ValueError(f"unexpected stress field {key}")


def route_path(value, market):
    if not isinstance(value, list) or not 2 <= len(value) <= market.max_hops:
        raise ValueError("invalid origin route length")
    legs = []
    pools = set()
    tokens = {market.base}
    token = market.base
    for index, leg in enumerate(value):
        if not isinstance(leg, dict):
            raise ValueError("invalid origin route leg")
        pool = paired.address(leg.get("pool"))
        if pool in pools or pool not in market.pools:
            raise ValueError("unexpected or repeated origin route pool")
        token0, token1, _ = market.pools[pool]
        if token not in (token0, token1):
            raise ValueError("disconnected origin route")
        target = token1 if token == token0 else token0
        if (index + 1 == len(value) and target != market.base
                or index + 1 < len(value) and target in tokens):
            raise ValueError("origin route is not a simple cycle")
        exact_fields(leg, {"pool": pool, "token_in": token, "token_out": target})
        legs.append((pool, token))
        pools.add(pool)
        tokens.add(target)
        token = target
    return tuple(legs)


def quote_route(market, snapshot, path, size):
    amount = size
    for pool, token in path:
        token0, _, fee = market.pools[pool]
        reserve_in, reserve_out = snapshot.prices.reserves[pool]
        if token != token0:
            reserve_in, reserve_out = reserve_out, reserve_in
        numerator = amount * (10000 - fee)
        amount = numerator * reserve_out // (reserve_in * 10000 + numerator)
    return amount


def expected_target(archive, origin, market, scenario, minimum, fee_cap):
    index = origin.index + scenario.horizon
    outputs = dict.fromkeys(ASSESSMENT_FIELDS)
    if index >= len(archive):
        return "censored_end", outputs | dict.fromkeys((
            "target_height", "target_hash", "target_timestamp_ms", "time_budget_ms",
        )), None
    target = archive[index]
    budget = target.block.timestamp_ms - archive[origin.index].observed - scenario.latency_ms
    outputs.update(
        target_height=target.block.height, target_hash=target.block.hash,
        target_timestamp_ms=target.block.timestamp_ms, time_budget_ms=budget,
    )
    if budget <= 0:
        return "too_late", outputs, None
    if market.gas_units > target.prices.gas_limit:
        return "gas_limit_exceeded", outputs, None
    base_fee = target.prices.base_fee
    if base_fee > fee_cap:
        return "fee_cap_exceeded", outputs, None
    effective_fee = base_fee + min(market.priority_fee, fee_cap - base_fee)
    cost = effective_fee * market.gas_units + market.extra_cost
    output = quote_route(market, target, origin.path, origin.size)
    net = output - origin.size - cost
    outputs.update(
        target_output_raw=str(output), target_cost_raw=str(cost),
        target_fee_per_gas_raw=str(effective_fee), target_net_raw=str(net),
    )
    if output < minimum:
        decision = "slippage_rejected"
    elif net < market.min_net:
        decision = "below_min_net"
    else:
        decision = "survives"
    return decision, outputs, net


def decode_tick(row, archive, base_height, market, refinements, scenario):
    height = evolve.unsigned(row.get("origin_height"), "origin_height")
    index = height - base_height
    if not 0 <= index < len(archive):
        raise ValueError("origin outside archive")
    source = archive[index]
    size = paired.amount(row.get("input_raw"), "input_raw")
    if not market.sizes[0] <= size <= market.sizes[-1] or (not refinements and size not in market.sizes):
        raise ValueError("origin outside sizing envelope")
    path = route_path(row.get("path"), market)
    quoted = quote_route(market, source, path, size)
    fees = paired.expected_fees(source.prices, market)
    origin_net = quoted - size - int(fees["total_cost_raw"])
    if origin_net < market.min_net:
        raise ValueError("nonpositive origin model or below minimum")
    fee_cap = int(fees["max_fee_per_gas_raw"])
    minimum = (quoted * (10000 - scenario.slippage_bps) + 9999) // 10000
    exact_fields(row, {
        "origin_hash": source.block.hash, "origin_observed_ms": source.observed,
        "origin_net_raw": str(origin_net), "quoted_output_raw": str(quoted),
        "frozen_min_out_raw": str(minimum), "frozen_max_fee_per_gas_raw": str(fee_cap),
        "starts_reserve_episode": source.prices.starts_reserve_episode,
        "data_evidence": source.block.evidence, "evidence_scope": "end_of_target_block_shadow",
        "execution_enabled": False, "realized_pnl": None,
    })
    origin = Origin(index, path, size, quoted, origin_net)
    decision, target_fields, net = expected_target(archive, origin, market, scenario, minimum, fee_cap)
    exact_fields(row, target_fields | {"decision": decision})
    if decision == "censored_end":
        exact_fields(row, {"reprice_ns": None})
        nanos = None
    else:
        nanos = evolve.unsigned(row.get("reprice_ns"), "reprice_ns")
    return Tick(origin, decision, net, nanos)


def counts(ticks):
    frequencies = Counter(tick.decision for tick in ticks)
    return {status: frequencies[status] for status in STATUSES}


def read_result(handle, archive, market, refinements, scenario, summary_out=None):
    return validate_result(evolve.records(handle), archive, market, refinements, scenario, summary_out)


def validate_result(rows, archive, market, refinements, scenario, summary_out=None):
    ticks = []
    summary = None
    base_height = archive[0].block.height
    for row in rows:
        if summary is not None:
            raise ValueError("stress produced records after its summary")
        if row.get("record") == "shadow_stress_summary":
            summary = row
            continue
        if row.get("record") != "shadow_stress_tick":
            raise ValueError("unexpected stress record")
        tick = decode_tick(row, archive, base_height, market, refinements, scenario)
        if ticks and tick.origin.index <= ticks[-1].origin.index:
            raise ValueError("stress origins are duplicate or out of order")
        ticks.append(tick)
    if summary is None:
        raise ValueError("stress summary is missing")
    statuses = counts(ticks)
    episode_counts = counts(tick for tick in ticks if archive[tick.origin.index].prices.starts_reserve_episode)
    exact_fields(summary, scenario.settings() | {
        "data_evidence": archive[0].block.evidence, "evidence_scope": "end_of_target_block_shadow",
        "execution_enabled": False, "realized_pnl": None,
        "blocks": len(archive), "candidate_blocks": len(ticks),
        "assessed": len(ticks) - statuses["censored_end"],
    })
    for name, expected in (("counts", statuses), ("episode_counts", episode_counts)):
        values = summary.get(name)
        if not isinstance(values, dict) or set(values) != set(STATUSES):
            raise ValueError(f"missing stress {name}")
        exact_fields(values, expected)
    if summary_out is not None:
        summary_out.update(summary)
    return ticks


def run_scenario(binary, config, archive_path, archive, market, refinements, scenario, timeout, summary_out=None):
    with tempfile.TemporaryFile() as logs:
        command = [
            str(binary), "--mode", "stress", "--config", str(config), "--archive", str(archive_path),
            "--horizon-blocks", str(scenario.horizon), "--slippage-bps", str(scenario.slippage_bps),
            "--decision-latency-ms", str(scenario.latency_ms),
        ]
        try:
            status = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=logs, stderr=subprocess.DEVNULL,
                                    timeout=timeout, check=False)
        except subprocess.TimeoutExpired as error:
            raise ValueError(f"stress scenario exceeded {timeout} seconds") from error
        if status.returncode:
            raise ValueError(f"stress scenario exited {status.returncode} with {scenario.settings()}")
        logs.seek(0)
        return read_result(logs, archive, market, refinements, scenario, summary_out)


def run_batch(binary, config, archive_path, archive, market, refinements, horizons, slippages, latencies, timeout):
    scenarios = [Scenario(*policy) for policy in itertools.product(horizons, slippages, latencies)]
    rows = {scenario: [] for scenario in scenarios}
    summary = None
    with tempfile.TemporaryFile() as logs:
        command = [
            str(binary), "--mode", "stress-batch", "--config", str(config), "--archive", str(archive_path),
            "--horizons", ",".join(map(str, horizons)), "--slippages", ",".join(map(str, slippages)),
            "--latencies", ",".join(map(str, latencies)),
        ]
        status = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=logs, stderr=subprocess.DEVNULL,
                                timeout=timeout, check=False)
        if status.returncode:
            raise ValueError(f"stress-batch exited {status.returncode}")
        logs.seek(0)
        for row in evolve.records(logs):
            if summary is not None:
                raise ValueError("stress batch emitted records after its summary")
            if row.get("record") == "shadow_stress_batch_summary":
                summary = row
                continue
            fields = ("horizon_blocks", "slippage_bps", "decision_latency_ms")
            scenario = Scenario(*(evolve.unsigned(row.get(key), key) for key in fields))
            if scenario not in rows:
                raise ValueError("unexpected stress batch scenario")
            rows[scenario].append(row)
    if summary is None:
        raise ValueError("missing stress batch summary")
    results = {
        scenario: (validate_result(lines, archive, market, refinements, scenario), lines[:-1])
        for scenario, lines in rows.items()
    }
    reference = [tick.origin for tick in next(iter(results.values()))[0]]
    if any([tick.origin for tick in ticks] != reference for ticks, _ in results.values()):
        raise ValueError("origin selection changed across batched target policies")
    observed = sum(row["target_height"] is not None for _, records in results.values() for row in records)
    quoted = sum(row["target_output_raw"] is not None for _, records in results.values() for row in records)
    by_target = {(row["origin_height"], row["target_height"])
                 for _, records in results.values() for row in records if row["target_height"] is not None}
    quoted_targets = {(row["origin_height"], row["target_height"])
                      for _, records in results.values() for row in records if row["target_output_raw"] is not None}
    exact_fields(summary, {
        "scenarios": len(scenarios), "blocks": len(archive), "candidate_blocks": len(reference),
        "data_evidence": archive[0].block.evidence, "evidence_scope": "end_of_target_block_shadow",
        "assessments": observed, "assessment_evaluations": len(by_target),
        "reprice_evaluations": len(quoted_targets), "reused_assessments": observed - len(by_target),
        "reused_reprices": quoted - len(quoted_targets), "execution_enabled": False, "realized_pnl": None,
    })
    return results, summary


def statistics(ticks):
    statuses = counts(ticks)
    censored = statuses["censored_end"]
    survived = statuses["survives"]
    assessed = len(ticks) - censored
    initial = sum(tick.origin.net for tick in ticks)
    unobserved = sum(tick.origin.net for tick in ticks if tick.decision == "censored_end")
    initial_assessed = initial - unobserved
    initial_survived = sum(tick.origin.net for tick in ticks if tick.decision == "survives")
    kept = sum(tick.target_net for tick in ticks if tick.decision == "survives")
    nanos = [tick.reprice_ns for tick in ticks if tick.target_net is not None]
    return {
        "origin_candidates": len(ticks), "assessed_targets": assessed, "right_censored": censored,
        "certain_rejects": assessed - survived, "survives": survived, "by_decision": statuses,
        "survival_on_assessed_bps": survived * 10000 // assessed if assessed else None,
        "origin_modeled_net_all_raw": str(initial),
        "origin_modeled_net_assessed_raw": str(initial_assessed),
        "origin_modeled_net_certain_rejects_raw": str(initial_assessed - initial_survived),
        "origin_modeled_net_right_censored_raw": str(unobserved),
        "surviving_target_modeled_net_raw": str(kept),
        "target_minus_origin_modeled_net_assessed_raw": str(kept - initial_assessed),
        "target_modeled_value_retained_bps": kept * 10000 // initial_assessed if initial_assessed else None,
        "route_repriced_samples": len(nanos),
        "route_reprice_ns_nearest_rank": paired.latency(nanos) if nanos else None,
    }


def describe_scenario(ticks, archive, max_horizon):
    shared = [tick for tick in ticks if tick.origin.index + max_horizon < len(archive)]
    episodes = [tick for tick in ticks if archive[tick.origin.index].prices.starts_reserve_episode]
    shared_episodes = [tick for tick in episodes if tick.origin.index + max_horizon < len(archive)]
    split = len(archive) * 65 // 100
    return {
        "all_origins": statistics(ticks), "common_target_window": statistics(shared),
        "reserve_episode_origins": statistics(episodes), "common_reserve_episode_origins": statistics(shared_episodes),
        "common_chronological_prefix": statistics([tick for tick in shared if tick.origin.index < split]),
        "common_chronological_suffix": statistics([tick for tick in shared if tick.origin.index >= split]),
    }


def number_list(string):
    parts = string.split(",")
    if any(not part.isascii() or not part.isdigit() or len(part) > 10 for part in parts):
        raise argparse.ArgumentTypeError("expected comma-separated nonnegative integers")
    values = tuple(int(item) for item in parts)
    if len(set(values)) != len(values):
        raise argparse.ArgumentTypeError("duplicate scenario value")
    return values


def compare(args):
    if not (all(1 <= i <= 16 for i in args.horizons) and all(0 <= i <= 10000 for i in args.slippage_bps)
            and all(0 <= i <= 300000 for i in args.decision_latency_ms)
            and 1 <= len(args.horizons) * len(args.slippage_bps) * len(args.decision_latency_ms) <= 64
            and 1 <= args.max_blocks <= 10000 and 1 <= args.timeout <= 300):
        raise ValueError("scenario or replay limits are out of range")
    binary = args.engine.resolve(strict=True)
    archive_path = args.archive.resolve(strict=True)
    if not binary.is_file() or not archive_path.is_file() or archive_path.stat().st_size > evolve.MAX_ARCHIVE_BYTES:
        raise ValueError("invalid engine or archive size")
    with args.config.open("rb") as handle:
        config_bytes = handle.read(evolve.MAX_RECORD_BYTES + 1)
    if len(config_bytes) > evolve.MAX_RECORD_BYTES:
        raise ValueError("configuration exceeds size limit")
    config = evolve.parse_object(config_bytes)
    market = paired.Market.parse(config)
    refinements = paired.amount(config.get("SizeRefinements", 0), "SizeRefinements", config=True, zero=True)
    if refinements > 32:
        raise ValueError("SizeRefinements out of range")

    archive_hash, engine_hash = evolve.sha256(archive_path), evolve.sha256(binary)
    archive = read_archive(archive_path, market, args.max_blocks)
    scenarios = [Scenario(*policy) for policy in itertools.product(args.horizons, args.slippage_bps,
                                                                   args.decision_latency_ms)]
    origin_reference = None
    results = []
    with tempfile.TemporaryDirectory(prefix="arb-survival-") as directory:
        config_path = Path(directory) / "market.json"
        config_path.write_bytes(config_bytes)
        for scenario in scenarios:
            ticks = run_scenario(binary, config_path, archive_path, archive, market, refinements, scenario, args.timeout)
            origins = [tick.origin for tick in ticks]
            if origin_reference is None:
                origin_reference = origins
            elif origins != origin_reference:
                raise ValueError("origin selection changed across target policies")
            results.append(scenario.settings() | describe_scenario(ticks, archive, max(args.horizons)))
    if evolve.sha256(archive_path) != archive_hash or evolve.sha256(binary) != engine_hash:
        raise ValueError("replay inputs changed during comparison")
    return {
        "record": "arb_survival_comparison", "version": 1,
        "evidence_scope": "end_of_target_block_shadow", "data_evidence": archive[0].block.evidence,
        "archive_sha256": archive_hash, "config_sha256": hashlib.sha256(config_bytes).hexdigest(),
        "engine_sha256": engine_hash, "chain_id": market.chain, "base": market.base,
        "archive_blocks": len(archive), "quoted_origins": len(origin_reference),
        "max_paired_horizon_blocks": max(args.horizons),
        "reserve_episode_rule": "first_block_of_each_contiguous_equal_pool_reserve_set",
        "common_target_rule": "origin_with_observable_max_horizon_target",
        "chronological_split": {
            "method": "descriptive_prefix_suffix", "prefix_archive_blocks": len(archive) * 65 // 100,
            "fitted_on_prefix": False,
        },
        "scenarios": results, "activation_enabled": False, "execution_enabled": False, "realized_pnl": None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("engine", "config", "archive"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--horizons", type=number_list, default=(1, 2, 4))
    parser.add_argument("--slippage-bps", type=number_list, default=(0, 25, 100))
    parser.add_argument("--decision-latency-ms", type=number_list, default=(0, 15000))
    parser.add_argument("--max-blocks", type=int, default=2000)
    parser.add_argument("--timeout", type=int, default=30, help="seconds per stress process")
    try:
        print(json.dumps(compare(parser.parse_args()), sort_keys=True))
    except (ValueError, OSError, RecursionError) as error:
        print(f"stress evidence rejected: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
