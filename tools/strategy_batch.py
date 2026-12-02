#!/usr/bin/env python3
"""Generate and rank bounded read-only strategies with a sealed holdout."""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import tempfile
from time import perf_counter_ns

if __package__:
    from . import compare_policies as paired
    from . import compare_survival as survival
    from . import evolve
else:
    import compare_policies as paired
    import compare_survival as survival
    import evolve

SCENARIO = survival.Scenario(1, 50, 250)


@dataclass(frozen=True)
class Policy:
    sizes: tuple
    hops: int
    floor: int
    refinements: int
    generation: int = 0
    recipe: str = "configured_baseline"
    parent: str = ""

    def overrides(self):
        return {
            "Sizes": [str(amount) for amount in self.sizes],
            "MaxHops": self.hops,
            "MinNet": str(self.floor),
            "SizeRefinements": self.refinements,
        }

    @property
    def id(self):
        if not self.generation:
            return "baseline"
        canonical = json.dumps(self.overrides(), sort_keys=True, separators=(",", ":")).encode()
        return "policy-" + hashlib.sha256(canonical).hexdigest()[:16]

    def record(self):
        return {"id": self.id, "generation": self.generation,
                "recipe": self.recipe, "parent": self.parent or None, **self.overrides()}

    def identity(self):
        return self.sizes, self.hops, self.floor, self.refinements


def quantile(values, numerator, denominator):
    return values[(len(values) - 1) * numerator // denominator]


def parse_incumbent(record, baseline, graph):
    """Reconstruct a previously recorded policy within the current policy envelope."""
    if record is None:
        return None
    fields = {"id", "generation", "recipe", "parent", "Sizes", "MaxHops", "MinNet", "SizeRefinements"}
    if not isinstance(record, dict) or set(record) != fields:
        raise ValueError("invalid incumbent policy record")
    if record["id"] == "baseline":
        survival.exact_fields(record, baseline.record())
        return baseline

    raw_sizes = record["Sizes"]
    if not isinstance(raw_sizes, list) or not 1 <= len(raw_sizes) <= 64:
        raise ValueError("invalid incumbent size grid")
    sizes = tuple(paired.amount(size, "incumbent size") for size in raw_sizes)
    if sizes != tuple(sorted(set(sizes))) or sizes[0] < baseline.sizes[0] or sizes[-1] > baseline.sizes[-1]:
        raise ValueError("incumbent size grid is outside the configured envelope")
    hops = evolve.unsigned(record["MaxHops"], "incumbent MaxHops")
    refinements = evolve.unsigned(record["SizeRefinements"], "incumbent SizeRefinements")
    floor = paired.amount(record["MinNet"], "incumbent MinNet")
    if graph.get(hops) is None or refinements > 32 or floor < baseline.floor:
        raise ValueError("incumbent exceeds route, refinement, or minimum-net limits")

    generation = evolve.unsigned(record["generation"], "incumbent generation")
    recipe, parent = record["recipe"], record["parent"]
    if (not 1 <= generation < evolve.MAX_UNSIGNED or not isinstance(recipe, str)
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,80}", recipe)
            or not isinstance(parent, str) or not re.fullmatch(r"baseline|policy-[0-9a-f]{16}", parent)):
        raise ValueError("invalid incumbent lineage")
    policy = Policy(sizes, hops, floor, refinements, generation, recipe, parent)
    if policy.id == parent or policy.identity() == baseline.identity():
        raise ValueError("invalid incumbent identity")
    survival.exact_fields(record, policy.record())
    return policy


def exploration_mode(feedback):
    if feedback is None:
        return None
    if (not isinstance(feedback, dict) or set(feedback) != {"exploration"}
            or feedback["exploration"] not in ("broaden", "refine")):
        raise ValueError("prior feedback must specify broaden or refine exploration")
    return feedback["exploration"]


def initial_population(baseline, allowed_hops):
    low, high = baseline.sizes[0], baseline.sizes[-1]
    roots = (
        ("low_end", (low, *baseline.sizes[:3])),
        ("high_end", (*baseline.sizes[-3:], high)),
        ("edge_mid_edge", (low, low + (high - low) // 2, high)),
        ("even_5", tuple(low + (high - low) * i // 4 for i in range(5))),
        ("configured_grid", baseline.sizes),
    )
    for hops in allowed_hops:
        for recipe, sizes in roots:
            grid = tuple(sorted(set(sizes)))
            yield Policy(grid, hops, baseline.floor, 0, 1, recipe, baseline.id)
            if len(grid) >= 2 and recipe in ("edge_mid_edge", "even_5"):
                yield Policy(grid, hops, baseline.floor, 1, 1, recipe + "_one_refine", baseline.id)
        yield Policy(baseline.sizes, hops, min(evolve.MAX_AMOUNT, baseline.floor * 2),
                     0, 1, "configured_grid_stricter_floor", baseline.id)


def incumbent_population(baseline, incumbent, allowed_hops, exploration):
    low, high = baseline.sizes[0], baseline.sizes[-1]
    center = quantile(incumbent.sizes, 1, 2)

    def child(grid, hops, recipe, refinements=0):
        sizes = tuple(sorted(set(grid)))
        return Policy(sizes, hops, incumbent.floor, refinements, incumbent.generation + 1, recipe, incumbent.id)

    radius = 10 if exploration == "refine" else 20
    lower = max(low, center * (100 - radius) // 100)
    upper = min(high, max(center + 1, center * (100 + radius) // 100))
    nearby = [
        child((lower, center, upper), incumbent.hops, "incumbent_local_size_bracket"),
        child((lower, center), incumbent.hops, "incumbent_lower_size_bracket"),
        child((center, upper), incumbent.hops, "incumbent_upper_size_bracket"),
    ]
    broader = [child((low, center, high), incumbent.hops, "incumbent_full_envelope")]
    broader.extend(child(incumbent.sizes, hops, "incumbent_alternate_route_depth")
                   for hops in allowed_hops if hops != incumbent.hops)
    if exploration == "broaden":
        quartiles = tuple(low + (high - low) * i // 4 for i in range(5))
        broader.insert(0, child(quartiles, incumbent.hops, "incumbent_wide_size_quartiles"))
        return broader + nearby
    if exploration == "refine" and lower < upper:
        nearby.insert(1, child((lower, center, upper), incumbent.hops, "incumbent_bracket_one_refine", 1))
    return nearby + broader


def observed_population(baseline, seeds, training_ticks):
    low, high = baseline.sizes[0], baseline.sizes[-1]
    for parent in seeds:
        survivors = [tick for tick in training_ticks[parent.id] if tick.decision == "survives"]
        if not survivors:
            continue
        sizes = sorted(tick.origin.size for tick in survivors)
        margins = sorted(min(tick.origin.net, tick.target_net) for tick in survivors)
        points = tuple(sorted(set(quantile(sizes, q, 4) for q in (0, 1, 2, 3, 4))))
        generation = max(2, parent.generation + 1)
        yield Policy(points, parent.hops, parent.floor, 0, generation, "survivor_size_quantiles", parent.id)
        if len(points) > 1:
            yield Policy(points, parent.hops, parent.floor, 1, generation, "survivor_quantiles_one_refine", parent.id)
        strongest = sorted(survivors, key=lambda tick: (-tick.target_net, tick.origin.index))[0].origin.size
        window = tuple(sorted({max(low, strongest * 3 // 4), strongest, min(high, strongest * 5 // 4)}))
        yield Policy(window, parent.hops, parent.floor, 0, generation, "strongest_size_neighborhood", parent.id)
        stronger_floor = max(parent.floor, quantile(margins, 1, 4))
        yield Policy(points, parent.hops, stronger_floor, 0, generation, "survivor_sizes_stricter_floor", parent.id)


def bounded_population(proposals, seen, allowance):
    rows = []
    for policy in proposals:
        if len(rows) == allowance:
            break
        identity = policy.identity()
        if identity not in seen:
            seen.add(identity)
            rows.append(policy)
    return rows


def graph_budget(market, max_hops, max_routes):
    """Count registered cycle legs before grid probes and cache reuse."""
    adjacency = defaultdict(list)
    for address, (token0, token1, _) in market.pools.items():
        adjacency[token0].append((address, token1))
        adjacency[token1].append((address, token0))
    total_legs = 0
    routes = 0

    def visit(token, seen_tokens, seen_pools):
        nonlocal routes, total_legs
        depth = len(seen_pools) + 1
        for pool, other in adjacency[token]:
            if pool in seen_pools:
                continue
            if other == market.base and depth >= 2:
                routes += 1
                total_legs += depth
                if routes > max_routes:
                    return False
            elif depth < max_hops and other not in seen_tokens:
                if not visit(other, seen_tokens | {other}, seen_pools | {pool}):
                    return False
        return True

    if not visit(market.base, {market.base}, set()):
        return None
    return routes, total_legs


def partition_archive(source, train_path, holdout_path, split):
    with source.open("rb") as inputs, train_path.open("wb") as training, holdout_path.open("wb") as holdout:
        for index, line in enumerate(inputs):
            destination = training if index < split else holdout
            destination.write(line)


def score(policy, ticks, archive, graph, elapsed, actual_work):
    horizon = SCENARIO.horizon
    assessed = [tick for tick in ticks if tick.origin.index + horizon < len(archive)]
    opportunities = archive[:-horizon]
    observed_blocks = len(opportunities)
    episodes = sum(row.prices.starts_reserve_episode for row in opportunities)
    episode_ticks = [tick for tick in assessed if archive[tick.origin.index].prices.starts_reserve_episode]
    stats = survival.statistics(assessed)
    episode_stats = survival.statistics(episode_ticks)
    net = int(stats["surviving_target_modeled_net_raw"])
    episode_net = int(episode_stats["surviving_target_modeled_net_raw"])
    routes, legs = graph
    return {
        "observed_origin_blocks": observed_blocks,
        "observed_reserve_episodes": episodes,
        "candidate_blocks": len(assessed),
        "candidate_coverage_bps": len(assessed) * 10000 // observed_blocks,
        "survives": stats["survives"],
        "survival_per_10000_origin_blocks": stats["survives"] * 10000 // observed_blocks,
        "by_decision": survival.counts(ticks),
        "surviving_target_modeled_net_raw": str(net),
        "target_net_per_100_origin_blocks_raw": str(100 * net // observed_blocks),
        "episode_surviving_net_raw": str(episode_net),
        "episode_net_per_100_observed_episodes_raw": str(100 * episode_net // episodes) if episodes else None,
        "reprice_ns_nearest_rank": stats["route_reprice_ns_nearest_rank"],
        "process_wall_ns": elapsed,
        "quote_work": {
            "registered_routes": routes,
            "origin_leg_quote_budget_per_block": legs * (len(policy.sizes) + policy.refinements),
            "target_route_reprices": stats["route_repriced_samples"],
            **actual_work,
        },
    }


def evaluate(binary, config, directory, archive_path, archive, policy, budget, timeout):
    scoped_config = config | policy.overrides()
    market = paired.Market.parse(scoped_config)
    config_path = directory / (policy.id + ".json")
    config_path.write_text(json.dumps(scoped_config), encoding="utf-8")
    start = perf_counter_ns()
    summary = {}
    ticks = survival.run_scenario(binary, config_path, archive_path, archive, market,
                                  policy.refinements, SCENARIO, timeout, summary)
    elapsed = perf_counter_ns() - start
    names = ("grid_probes", "refinement_probes", "leg_quotes", "cache_hits")
    work = {name: evolve.unsigned(summary.get("quote_work", {}).get(name), name) for name in names}
    return {"policy": policy.record(), "metrics": score(policy, ticks, archive, budget, elapsed, work)}, ticks


def ranking(row):
    metrics = row["metrics"]
    return (
        -int(metrics["target_net_per_100_origin_blocks_raw"]),
        -int(metrics["episode_net_per_100_observed_episodes_raw"] or 0),
        metrics["quote_work"]["leg_quotes"],
        metrics["quote_work"]["origin_leg_quote_budget_per_block"],
        row["policy"]["id"] != "baseline",
        row["policy"]["id"],
    )


def holdout_verdict(champion, reference, evidence, retained="retain_baseline"):
    before, after = reference["metrics"], champion["metrics"]
    if champion["policy"]["id"] == reference["policy"]["id"]:
        return retained
    if evidence == "unclassified":
        return "reject_unclassified_evidence"
    if after["survives"] < 2:
        return "reject_insufficient_holdout_survivors"
    if (int(after["surviving_target_modeled_net_raw"]) < int(before["surviving_target_modeled_net_raw"])
            or int(after["episode_surviving_net_raw"]) < int(before["episode_surviving_net_raw"])):
        return "reject_holdout_regression"
    if ranking(champion)[:3] >= ranking(reference)[:3]:
        return "reject_no_holdout_gain"
    return evolve.SHORTLIST_VERDICTS[evidence]


def run(args):
    started = perf_counter_ns()
    split_override = getattr(args, "split_blocks", None)
    exploration = exploration_mode(getattr(args, "prior_feedback", None))
    if not (4 <= args.max_candidates <= 32 and 1 <= args.workers <= 4 and 4 <= args.max_blocks <= 10000
            and (split_override is not None or 50 <= args.train_percent <= 80) and 1 <= args.timeout <= 120):
        raise ValueError("strategy batch limits are out of range")
    binary = args.engine.resolve(strict=True)
    source = args.archive.resolve(strict=True)
    if not binary.is_file() or source.stat().st_size > evolve.MAX_ARCHIVE_BYTES or not source.is_file():
        raise ValueError("invalid batch executable or archive")
    with args.config.open("rb") as handle:
        config_bytes = handle.read(evolve.MAX_RECORD_BYTES + 1)
    if len(config_bytes) > evolve.MAX_RECORD_BYTES:
        raise ValueError("configuration exceeds size limit")
    config = evolve.parse_object(config_bytes)
    market = paired.Market.parse(config)
    refines = paired.amount(config.get("SizeRefinements", 0), "SizeRefinements", config=True, zero=True)
    max_routes = paired.amount(config["MaxRoutes"], "MaxRoutes", config=True)
    if refines > 32 or max_routes > 100000:
        raise ValueError("invalid quote work bounds")
    baseline = Policy(market.sizes, market.max_hops, market.min_net, refines)
    graph = {hops: graph_budget(market, hops, max_routes) for hops in (2, 3, 4)}
    if graph[market.max_hops] is None:
        raise ValueError("configured baseline exceeds route budget")
    allowed_hops = sorted((hops for hops in graph if graph[hops]), key=lambda hops: (hops != market.max_hops, hops))
    incumbent = parse_incumbent(getattr(args, "incumbent", None), baseline, graph)
    archive_hash, engine_hash = evolve.sha256(source), evolve.sha256(binary)
    blocks = [row.block for row in survival.read_archive(source, market, args.max_blocks)]
    split = (len(blocks) * args.train_percent // 100 if split_override is None
             else evolve.unsigned(split_override, "split_blocks"))
    if split < 3 or len(blocks) - split < 3:
        raise ValueError("each chronological partition requires at least three blocks")

    with tempfile.TemporaryDirectory(prefix="arb-strategy-batch-") as raw_dir:
        directory = Path(raw_dir)
        training_path, holdout_path = directory / "training.jsonl", directory / "holdout.jsonl"
        partition_archive(source, training_path, holdout_path, split)
        training = survival.read_archive(training_path, market, args.max_blocks)
        holdout = survival.read_archive(holdout_path, market, args.max_blocks)
        if [row.block for row in training + holdout] != blocks or evolve.sha256(source) != archive_hash:
            raise ValueError("archive changed before batch evaluation")
        train_ticks = {}
        training_rows = []
        configured = [baseline]
        incumbent_children = []
        if incumbent is not None:
            if incumbent.id != baseline.id:
                configured.append(incumbent)
            if incumbent.id != baseline.id or exploration == "broaden":
                incumbent_children = incumbent_population(baseline, incumbent, allowed_hops, exploration)
        seen = {policy.identity() for policy in configured}
        policy_lookup = {}
        reserve = min(6, max(1, args.max_candidates // 4))

        with ThreadPoolExecutor(max_workers=args.workers) as workers:
            def evaluate_population(population):
                futures = [workers.submit(
                    evaluate, binary, config, directory, training_path, training,
                    policy, graph[policy.hops], args.timeout,
                ) for policy in population]
                for policy, future in zip(population, futures):
                    row, ticks = future.result()
                    train_ticks[policy.id] = ticks
                    policy_lookup[policy.id] = policy
                    training_rows.append(row)

            proposals = (*incumbent_children, *initial_population(baseline, allowed_hops))
            initial = [*configured, *bounded_population(
                proposals, seen, args.max_candidates - reserve - len(configured),
            )]
            evaluate_population(initial)
            seeds = [policy_lookup[row["policy"]["id"]] for row in sorted(training_rows, key=ranking)[:2]]
            second = bounded_population(observed_population(baseline, seeds, train_ticks), seen,
                                        args.max_candidates - len(initial))
            evaluate_population(second)

        training_rows.sort(key=ranking)
        champion = training_rows[0]
        selected = policy_lookup[champion["policy"]["id"]]
        references = {policy.id: policy for policy in (*configured, selected)}
        measured_holdout = {
            policy.id: evaluate(binary, config, directory, holdout_path, holdout,
                                policy, graph[policy.hops], args.timeout)[0]
            for policy in references.values()
        }

    if evolve.sha256(source) != archive_hash or evolve.sha256(binary) != engine_hash:
        raise ValueError("archive or executable changed during strategy batch")
    evidence = blocks[0].evidence
    baseline_result, champion_result = measured_holdout[baseline.id], measured_holdout[selected.id]
    measured = [row["metrics"]["process_wall_ns"] for row in training_rows]
    measured.extend(row["metrics"]["process_wall_ns"] for row in measured_holdout.values())
    holdout_report = {
        "baseline": baseline_result, "champion": champion_result,
        "verdict": holdout_verdict(champion_result, baseline_result, evidence),
    }
    if incumbent is not None:
        incumbent_result = measured_holdout[incumbent.id]
        holdout_report.update(
            incumbent=incumbent_result, baseline_verdict=holdout_report["verdict"],
            verdict=holdout_verdict(champion_result, incumbent_result, evidence, "retain_incumbent"),
        )
    return {
        "record": "arb_strategy_batch",
        "version": 1,
        "evidence_scope": "end_of_target_block_shadow",
        "provenance": {
            "archive_sha256": archive_hash, "config_sha256": hashlib.sha256(config_bytes).hexdigest(),
            "engine_sha256": engine_hash, "data_evidence": evidence,
        },
        "scenario": SCENARIO.settings(),
        "split": {
            "training_blocks": len(training), "holdout_blocks": len(holdout),
            "training_first_height": training[0].block.height, "training_last_height": training[-1].block.height,
            "holdout_first_height": holdout[0].block.height, "holdout_last_height": holdout[-1].block.height,
            "first_block_starts_a_reserve_episode_within_each_partition": True,
        },
        "generation": {
            "candidate_limit": args.max_candidates, "training_candidates": len(training_rows),
            "initial_candidates": len(initial), "outcome_driven_candidates": len(second),
            "sizing_bounds_raw": [str(market.sizes[0]), str(market.sizes[-1])],
            "ranking": ["modeled_net_per_100_observable_origin_blocks", "episode_modeled_net",
                        "actual_origin_leg_quotes", "deterministic_origin_quote_budget", "baseline_preferring_tie"],
            **({"incumbent_id": incumbent.id, "exploration": exploration} if incumbent is not None else {}),
        },
        "training": training_rows,
        "champion": champion,
        "holdout": holdout_report,
        "batch": {
            "training_processes": len(training_rows), "holdout_processes": len(measured_holdout),
            **({"holdout_policy_ids": list(measured_holdout)} if incumbent is not None else {}),
            "training_workers": args.workers, "wall_ns": perf_counter_ns() - started,
            "sum_process_and_validation_wall_ns": sum(measured),
        },
        "activation_enabled": False,
        "execution_enabled": False,
        "realized_pnl": None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("engine", "config", "archive"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--max-candidates", type=int, default=24)
    parser.add_argument("--max-blocks", type=int, default=2000)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--train-percent", type=int, default=65)
    parser.add_argument("--split-blocks", type=int, help="override training percentage with an exact block count")
    parser.add_argument("--timeout", type=int, default=30)
    try:
        print(json.dumps(run(parser.parse_args()), sort_keys=True))
    except (ValueError, KeyError, OSError, RecursionError) as error:
        parser.exit(2, f"strategy batch rejected: {error}\n")


if __name__ == "__main__":
    main()
