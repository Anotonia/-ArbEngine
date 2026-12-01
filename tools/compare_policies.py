#!/usr/bin/env python3
"""Compare bounded sizing and quote reuse on identical read-only shadow replay blocks."""

import argparse
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

if __package__:
    from . import evolve
else:
    import evolve


ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
WORK_FIELDS = ("grid_probes", "refinement_probes", "leg_quotes", "cache_hits")


def amount(value, field, *, config=False, zero=False):
    if zero and (value == "0" or (config and type(value) is int and value == 0)):
        return 0
    return evolve.raw_amount(value, field, allow_int=config)


def address(value):
    if not isinstance(value, str) or not ADDRESS.fullmatch(value) or int(value, 16) == 0:
        raise ValueError("invalid pool or token address")
    return value.lower()


@dataclass(frozen=True)
class Market:
    chain: int
    base: str
    sizes: tuple
    min_net: int
    priority_fee: int
    extra_cost: int
    gas_units: int
    max_hops: int
    pools: dict

    @classmethod
    def parse(cls, config):
        pools = {}
        supplied = config.get("Pools")
        if not isinstance(supplied, list) or not 2 <= len(supplied) <= 64:
            raise ValueError("expected 2 to 64 pools")
        for pool in supplied:
            if not isinstance(pool, dict):
                raise ValueError("invalid pool entry")
            pool_id = address(pool.get("Address"))
            token0, token1 = address(pool.get("Token0")), address(pool.get("Token1"))
            fee = amount(pool.get("FeeBPS"), "FeeBPS", config=True, zero=True)
            if pool_id in pools or token0 >= token1 or fee >= 10000:
                raise ValueError("invalid or duplicate pool")
            pools[pool_id] = (token0, token1, fee)
        sizes = config.get("Sizes")
        if not isinstance(sizes, list) or not 1 <= len(sizes) <= 64:
            raise ValueError("expected 1 to 64 Sizes")
        sizes = tuple(sorted(set(amount(size, "size", config=True) for size in sizes)))
        max_hops = amount(config.get("MaxHops", 3), "MaxHops", config=True)
        if not 2 <= max_hops <= 4:
            raise ValueError("MaxHops out of range")
        return cls(
            amount(config.get("ChainID"), "ChainID", config=True),
            address(config.get("Base")), sizes,
            amount(config.get("MinNet"), "MinNet", config=True),
            amount(config.get("PriorityFee"), "PriorityFee", config=True, zero=True),
            amount(config.get("ExtraCost"), "ExtraCost", config=True, zero=True),
            amount(config.get("GasUnits"), "GasUnits", config=True),
            max_hops, pools,
        )


@dataclass(frozen=True)
class Snapshot:
    block: evolve.Block
    base_fee: int
    gas_limit: int
    reserves: dict
    starts_reserve_episode: bool


def read_snapshots(archive, market, max_blocks):
    blocks = evolve.archive_blocks(archive, max_blocks)
    snapshots = []
    previous = None
    with archive.open("rb") as handle:
        for index, row in enumerate(evolve.records(handle)):
            if index >= len(blocks) or evolve.Block.parse(row) != blocks[index]:
                raise ValueError("archive changed while reading")
            block = blocks[index]
            if block.chain != market.chain:
                raise ValueError("archive and market chain differ")
            updates = row.get("updates")
            if not isinstance(updates, list) or len(updates) != len(market.pools):
                raise ValueError("incomplete archived pool reserves")
            reserves = {}
            for entry in updates:
                if not isinstance(entry, dict):
                    raise ValueError("invalid archived pool entry")
                pool = address(entry.get("id"))
                if pool not in market.pools or pool in reserves:
                    raise ValueError("unexpected or repeated archived pool")
                reserves[pool] = tuple(amount(entry.get(key), key) for key in ("ra_raw", "rb_raw"))
                if max(reserves[pool]) > evolve.MAX_POOL_RESERVE:
                    raise ValueError("archived reserve outside uint112")
            snapshots.append(Snapshot(
                block, amount(row.get("base_fee_raw"), "base fee", zero=True),
                evolve.unsigned(row.get("gas_limit"), "gas_limit"), reserves, reserves != previous,
            ))
            previous = reserves
    if len(snapshots) != len(blocks):
        raise ValueError("archive changed while reading")
    return snapshots


def expected_fees(snapshot, market):
    limit = snapshot.gas_limit
    if limit < 5000 or not 21000 <= market.gas_units <= limit:
        raise ValueError("invalid gas envelope for paired replay")
    target = limit // 2
    increase = max(1, snapshot.base_fee * (limit - target) // target // 8)
    base_upper = snapshot.base_fee + increase
    fee_per_gas = base_upper + market.priority_fee
    gas_cost = fee_per_gas * market.gas_units
    total_cost = gas_cost + market.extra_cost
    if total_cost > evolve.MAX_AMOUNT:
        raise ValueError("gas cost exceeds uint128")
    return {key: str(value) for key, value in zip(
        ("next_base_fee_upper_raw", "max_fee_per_gas_raw", "modeled_gas_cost_raw", "total_cost_raw"),
        (base_upper, fee_per_gas, gas_cost, total_cost),
    )}


@dataclass(frozen=True)
class Policy:
    name: str
    refinements: int
    cache: bool

    def overrides(self):
        return {"SizeRefinements": self.refinements, "ReuseQuotes": self.cache}


@dataclass(frozen=True)
class Tick:
    candidate: object
    net: int
    size: int
    routes: int
    positives: int
    work: dict
    core_ns: int

    def economics(self):
        return self.candidate, self.routes, self.positives


def verify_candidate(candidate, market, snapshot, policy, total_cost):
    if (candidate.get("executable") is not False or candidate.get("evm_simulated") is not False
            or "realized_pnl" not in candidate or candidate["realized_pnl"] is not None):
        raise ValueError("unsafe candidate state")
    size = amount(candidate.get("input_raw"), "candidate input")
    if not market.sizes[0] <= size <= market.sizes[-1] or (not policy.refinements and size not in market.sizes):
        raise ValueError("candidate outside sizing envelope")
    legs = candidate.get("legs")
    if not isinstance(legs, list) or not 2 <= len(legs) <= market.max_hops:
        raise ValueError("invalid candidate route length")

    token = market.base
    input_raw = size
    visited = set()
    for leg in legs:
        if not isinstance(leg, dict):
            raise ValueError("invalid candidate leg")
        pool = address(leg.get("pool"))
        if pool in visited or pool not in market.pools:
            raise ValueError("unexpected or repeated candidate pool")
        visited.add(pool)
        token0, token1, fee = market.pools[pool]
        if token not in (token0, token1):
            raise ValueError("disconnected candidate route")
        reserve_in, reserve_out = snapshot.reserves[pool]
        next_token = token1 if token == token0 else token0
        if token == token1:
            reserve_in, reserve_out = reserve_out, reserve_in
        numerator = input_raw * (10000 - fee)
        output_raw = numerator * reserve_out // (reserve_in * 10000 + numerator)
        if (leg.get("token_in") != token or leg.get("token_out") != next_token
                or amount(leg.get("input_raw"), "leg input") != input_raw
                or amount(leg.get("output_raw"), "leg output") != output_raw):
            raise ValueError("candidate leg disagrees with integer archive quote")
        token, input_raw = next_token, output_raw

    net = input_raw - size - total_cost
    if (token != market.base or net < market.min_net
            or amount(candidate.get("output_raw"), "candidate output") != input_raw
            or amount(candidate.get("gross_raw"), "candidate gross") != input_raw - size
            or amount(candidate.get("net_raw"), "candidate net") != net):
        raise ValueError("candidate disagrees with modeled cost or route")
    return size, net


def read_ticks(handle, snapshots, market, policy):
    ticks = []
    for row in evolve.records(handle):
        if (row.get("record") != "shadow_tick" or row.get("mode") != "replay"
                or row.get("source") != "archive" or row.get("capture_path") != "archive"
                or row.get("execution_enabled") is not False
                or "realized_pnl" not in row or row["realized_pnl"] is not None):
            raise ValueError("unexpected replay record or unsafe execution state")
        index = len(ticks)
        if index >= len(snapshots) or evolve.Block.parse(row) != snapshots[index].block:
            raise ValueError("replay block sequence differs from the archive")
        fees = expected_fees(snapshots[index], market)
        if row.get("cost_model") != fees:
            raise ValueError("replay fee model differs from archive and market")
        candidate = row.get("candidate")
        if row.get("decision") == "no_candidate" and "candidate" in row and candidate is None:
            size, net = 0, 0
        elif row.get("decision") == "none" and isinstance(candidate, dict):
            size, net = verify_candidate(candidate, market, snapshots[index], policy, int(fees["total_cost_raw"]))
        else:
            raise ValueError("unexpected decision in paired replay")
        counters = row.get("quote_work")
        if not isinstance(counters, dict):
            raise ValueError("missing quote work counters")
        work = {key: evolve.unsigned(counters.get(key), key) for key in WORK_FIELDS}
        routes = evolve.unsigned(row.get("routes_evaluated"), "routes_evaluated")
        positives = evolve.unsigned(row.get("positive_routes"), "positive_routes")
        hits = work["cache_hits"]
        if (bool(net) != bool(positives) or positives > routes or hits > routes
                or (not policy.cache and hits)
                or work["grid_probes"] != (routes - hits) * len(market.sizes)
                or work["refinement_probes"] > (routes - hits) * policy.refinements):
            raise ValueError("inconsistent route or quote work counters")
        probes = work["grid_probes"] + work["refinement_probes"]
        if not probes <= work["leg_quotes"] <= probes * market.max_hops:
            raise ValueError("inconsistent leg quote counter")
        ticks.append(Tick(candidate, net, size, routes, positives, work, evolve.unsigned(row.get("core_ns"), "core_ns")))
    if len(ticks) != len(snapshots):
        raise ValueError("replay omitted archive blocks")
    return ticks


def run_replay(binary, archive, config_path, snapshots, market, policy, timeout):
    with tempfile.TemporaryFile() as logs:
        try:
            status = subprocess.run(
                [str(binary), "--mode", "replay", "--config", str(config_path), "--archive", str(archive)],
                stdin=subprocess.DEVNULL, stdout=logs, stderr=subprocess.DEVNULL, timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise ValueError(f"{policy.name} replay exceeded {timeout} seconds") from error
        if status.returncode:
            raise ValueError(f"{policy.name} replay exited {status.returncode}")
        logs.seek(0)
        return read_ticks(logs, snapshots, market, policy)


def latency(samples):
    ordered = sorted(samples)
    return {
        f"p{percentile}": ordered[(len(ordered) * percentile + 99) // 100 - 1]
        for percentile in (50, 95, 99)
    }


def modeled_summary(ticks, snapshots):
    results = evolve.summary([tick.net for tick in ticks])
    total = int(results["sum_modeled_best_signal_net_raw"])
    selected_capital = sum(tick.size for tick in ticks)
    episode_ticks = [tick for tick, snapshot in zip(ticks, snapshots) if snapshot.starts_reserve_episode]
    return {
        **results,
        "mean_modeled_best_signal_net_per_block_raw_floor": str(total // len(ticks)),
        "sum_selected_input_raw": str(selected_capital),
        "max_selected_input_raw": str(max(tick.size for tick in ticks)),
        "modeled_net_to_selected_input_bps": 10000 * total // selected_capital if selected_capital else None,
        "reserve_episodes": len(episode_ticks),
        "reserve_episode_signal_count": sum(tick.net > 0 for tick in episode_ticks),
        "sum_first_block_modeled_net_per_reserve_episode_raw": str(sum(tick.net for tick in episode_ticks)),
    }


def variant_report(repeats, snapshots, split, policy):
    ticks = repeats[0]
    return {
        "config_overrides": policy.overrides(),
        "full": modeled_summary(ticks, snapshots),
        "chronological_prefix": modeled_summary(ticks[:split], snapshots[:split]),
        "chronological_suffix": modeled_summary(ticks[split:], snapshots[split:]),
        "quote_work_per_archive": {key: sum(tick.work[key] for tick in ticks) for key in WORK_FIELDS},
        "core_ns": latency([tick.core_ns for repetition in repeats for tick in repetition]),
        "core_ns_by_run": [latency([tick.core_ns for tick in repetition]) for repetition in repeats],
    }


def report_delta(old, new):
    before = old["quote_work_per_archive"]["leg_quotes"]
    after = new["quote_work_per_archive"]["leg_quotes"]
    additional_work = after - before
    net_gain = int(new["full"]["sum_modeled_best_signal_net_raw"]) - int(old["full"]["sum_modeled_best_signal_net_raw"])
    episode_key = "sum_first_block_modeled_net_per_reserve_episode_raw"
    episode_gain = int(new["full"][episode_key]) - int(old["full"][episode_key])
    return {
        "additional_leg_quotes": additional_work,
        "leg_quotes_saved_bps": (before - after) * 10000 // before if before else None,
        "modeled_net_delta_raw": str(net_gain),
        "reserve_episode_modeled_net_delta_raw": str(episode_gain),
        "additional_leg_quotes_per_raw_unit_modeled_gain": (
            {"leg_quotes": additional_work, "modeled_net_raw": str(net_gain)} if net_gain else None
        ),
    }


def validate_paired(results, policies, snapshots):
    for policy in policies:
        trials = results[policy.name]
        for trial in trials[1:]:
            if any((row.economics(), row.work) != (base.economics(), base.work)
                   for row, base in zip(trial, trials[0])):
                raise ValueError(f"{policy.name} replay is not deterministic")
    for index, snapshot in enumerate(snapshots):
        fixed, fixed_cached, refined, refined_cached = (
            results[policy.name][0][index] for policy in policies
        )
        for first, second in ((fixed, fixed_cached), (refined, refined_cached)):
            if first.economics() != second.economics():
                raise ValueError(f"cache changed economics at block {snapshot.block.height}")
            if any(second.work[field] > first.work[field] for field in WORK_FIELDS if field != "cache_hits"):
                raise ValueError(f"cache increased quote work at block {snapshot.block.height}")
        if refined.routes != fixed.routes or refined.positives < fixed.positives or refined.net < fixed.net:
            raise ValueError(f"refinement reduced modeled net at block {snapshot.block.height}")


def compare(args):
    if not 0 <= args.refinements <= 32 or not 1 <= args.runs <= 8:
        raise ValueError("refinement or repetition budget out of range")
    if not 2 <= args.max_blocks <= 10000 or not 1 <= args.timeout <= 300:
        raise ValueError("block or timeout limit out of range")
    binary = args.engine.resolve(strict=True)
    archive = args.archive.resolve(strict=True)
    if not binary.is_file() or not archive.is_file() or archive.stat().st_size > evolve.MAX_ARCHIVE_BYTES:
        raise ValueError("invalid engine or archive size")
    with args.config.open("rb") as handle:
        config_bytes = handle.read(evolve.MAX_RECORD_BYTES + 1)
    if len(config_bytes) > evolve.MAX_RECORD_BYTES:
        raise ValueError("configuration exceeds size limit")
    config = evolve.parse_object(config_bytes)
    market = Market.parse(config)
    archive_hash, engine_hash = evolve.sha256(archive), evolve.sha256(binary)
    snapshots = read_snapshots(archive, market, args.max_blocks)
    if len(snapshots) < 2:
        raise ValueError("paired replay requires at least two blocks")
    split = max(1, len(snapshots) * 65 // 100)
    policies = (
        Policy("fixed_uncached", 0, False),
        Policy("fixed_cached", 0, True),
        Policy("refined_uncached", args.refinements, False),
        Policy("refined_cached", args.refinements, True),
    )
    results = {policy.name: [] for policy in policies}
    with tempfile.TemporaryDirectory(prefix="arb-paired-") as directory:
        paths = {policy.name: Path(directory) / f"{policy.name}.json" for policy in policies}
        for policy in policies:
            paths[policy.name].write_text(json.dumps({**config, **policy.overrides()}), encoding="utf-8")
        for index in range(args.runs):
            offset = index % len(policies)
            for policy in policies[offset:] + policies[:offset]:
                results[policy.name].append(run_replay(
                    binary, archive, paths[policy.name], snapshots, market, policy, args.timeout,
                ))

    if evolve.sha256(archive) != archive_hash or evolve.sha256(binary) != engine_hash:
        raise ValueError("replay inputs changed during comparison")
    validate_paired(results, policies, snapshots)
    reports = {
        policy.name: variant_report(results[policy.name], snapshots, split, policy) for policy in policies
    }
    paired_blocks = []
    for snapshot, fixed, refined in zip(snapshots, results["fixed_uncached"][0], results["refined_uncached"][0]):
        paired_blocks.append({
            "height": snapshot.block.height,
            "hash": snapshot.block.hash,
            "starts_reserve_episode": snapshot.starts_reserve_episode,
            "fixed_input_raw": str(fixed.size) if fixed.size else None,
            "fixed_modeled_net_raw": str(fixed.net),
            "refined_input_raw": str(refined.size) if refined.size else None,
            "refined_modeled_net_raw": str(refined.net),
        })
    return {
        "record": "arb_paired_policy_report",
        "version": 1,
        "evidence_scope": "offline_shadow_replay_comparison",
        "input_evidence_label": snapshots[0].block.evidence,
        "archive_sha256": archive_hash,
        "base_config_sha256": hashlib.sha256(config_bytes).hexdigest(),
        "engine_sha256": engine_hash,
        "chain_id": market.chain,
        "base": market.base,
        "sizing_envelope_raw": [str(market.sizes[0]), str(market.sizes[-1])],
        "repetitions": args.runs,
        "chronological_split": {
            "method": "descriptive_prefix_suffix",
            "prefix_blocks": split,
            "suffix_blocks": len(snapshots) - split,
            "fitted_on_prefix": False,
        },
        "reserve_episode_rule": "first_block_of_each_contiguous_equal_pool_reserve_set",
        "policies": reports,
        "deltas": {
            "fixed_cache": report_delta(reports["fixed_uncached"], reports["fixed_cached"]),
            "refined_cache": report_delta(reports["refined_uncached"], reports["refined_cached"]),
            "uncached_refinement": report_delta(reports["fixed_uncached"], reports["refined_uncached"]),
            "combined": report_delta(reports["fixed_uncached"], reports["refined_cached"]),
        },
        "paired_blocks": paired_blocks,
        "execution_enabled": False,
        "activation_enabled": False,
        "realized_pnl": None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("engine", "config", "archive"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--refinements", type=int, required=True)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--max-blocks", type=int, default=2000)
    parser.add_argument("--timeout", type=int, default=30, help="seconds per replay process")
    try:
        print(json.dumps(compare(parser.parse_args()), sort_keys=True))
    except (ValueError, OSError, RecursionError) as error:
        print(f"paired evidence rejected: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
