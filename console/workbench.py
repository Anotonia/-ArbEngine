"""Build and run the local ArbEngine quantitative workbench."""
from argparse import ArgumentParser, Namespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import io
import json
from pathlib import Path
import subprocess
from threading import Lock
from time import perf_counter_ns

from tools import compare_policies, compare_survival, evolution_loop, evolve, strategy_batch


ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "evidence"
MARKET = EVIDENCE / "v0.3.4" / "survival"
CONFIG = MARKET / "market.json"
ARCHIVE = MARKET / "snapshots.jsonl"
HORIZONS = (1, 2, 4)
SLIPPAGES = (50, 200)
LATENCIES = (0, 250, 15000)
ORIGIN_FIELDS = ("origin_height", "origin_hash", "origin_net_raw", "input_raw", "quoted_output_raw",
                 "frozen_max_fee_per_gas_raw", "starts_reserve_episode", "path")
OUTCOME_FIELDS = ("origin_height", "target_height", "decision", "time_budget_ms", "target_net_raw",
                  "frozen_min_out_raw", "target_output_raw", "target_cost_raw",
                  "target_fee_per_gas_raw", "reprice_ns")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def options(payload):
    limits = {"horizon": HORIZONS, "slippage": SLIPPAGES, "latency": LATENCIES}
    if not isinstance(payload, dict) or set(payload) != set(limits):
        raise ValueError("请选择区块、滑点和处理延迟。")
    if any(type(payload[key]) is not int or payload[key] not in allowed for key, allowed in limits.items()):
        raise ValueError("情景参数超出允许范围。")
    return compare_survival.Scenario(*(payload[key] for key in limits))


def compact(tick):
    fields = (
        "origin_height", "origin_hash", "origin_net_raw", "target_height", "target_hash",
        "decision", "starts_reserve_episode", "time_budget_ms", "input_raw", "target_net_raw",
        "quoted_output_raw", "frozen_min_out_raw", "target_output_raw", "target_cost_raw",
        "target_fee_per_gas_raw", "frozen_max_fee_per_gas_raw", "reprice_ns", "path",
    )
    return {field: tick[field] for field in fields}


class Workbench:
    def __init__(self, engine, config=CONFIG, archive=ARCHIVE, evolution_state=None):
        self.engine = engine.resolve(strict=True)
        self.config_path = config.resolve(strict=True)
        self.archive_path = archive.resolve(strict=True)
        self.engine_hash = evolve.sha256(self.engine)
        self.evolution_state = evolution_state.resolve() if evolution_state else None
        if self.config_path.stat().st_size > evolve.MAX_RECORD_BYTES or self.archive_path.stat().st_size > evolve.MAX_ARCHIVE_BYTES:
            raise ValueError("config or archive exceeds size limit")
        self.config = self.config_path.read_bytes()
        market = evolve.parse_object(self.config)
        self.market = compare_policies.Market.parse(market)
        self.refinements = compare_policies.amount(market.get("SizeRefinements", 0), "SizeRefinements", config=True, zero=True)
        self.archive_hash = evolve.sha256(self.archive_path)
        self.archive = compare_survival.read_archive(self.archive_path, self.market, 2000)
        self.frontier = read_json(EVIDENCE / "v0.3.3/quant/frontier.json")
        self.core = read_json(EVIDENCE / "v0.3.3/core-ab-summary.json")
        self.dataset = {
            "first_height": self.archive[0].block.height,
            "blocks": len(self.archive),
            "data_evidence": self.archive[0].block.evidence,
            "built_in": self.archive_path == ARCHIVE,
        }
        if self.dataset["built_in"] and read_json(MARKET / "fixture.json")["archive_sha256"] != self.archive_hash:
            raise ValueError("fixture archive digest mismatch")

    def verify_inputs(self):
        if evolve.sha256(self.archive_path) != self.archive_hash or self.config_path.read_bytes() != self.config:
            raise RuntimeError("验证数据已变更，请重启工作台。")
        if evolve.sha256(self.engine) != self.engine_hash:
            raise RuntimeError("引擎已变更，请重启工作台。")

    def scenario_payload(self, scenario, ticks, rows, duration):
        return scenario.settings() | {
            "study": compare_survival.describe_scenario(ticks, self.archive, max(HORIZONS)),
            "rows": [compact(row) for row in rows],
            "wall_ns": duration,
            "engine_sha256": self.engine_hash,
            "archive_sha256": self.archive_hash,
            "execution_enabled": False,
            "realized_pnl": None,
        }

    def run(self, scenario):
        self.verify_inputs()
        start = perf_counter_ns()
        process = subprocess.run(
            [str(self.engine), "--mode", "stress", "--config", str(self.config_path), "--archive", str(self.archive_path),
             "--horizon-blocks", str(scenario.horizon), "--slippage-bps", str(scenario.slippage_bps),
             "--decision-latency-ms", str(scenario.latency_ms)],
            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15,
        )
        duration = perf_counter_ns() - start
        ticks = compare_survival.read_result(
            io.BytesIO(process.stdout), self.archive, self.market, self.refinements, scenario,
        )
        rows = (row for row in evolve.records(io.BytesIO(process.stdout)) if row["record"] == "shadow_stress_tick")
        return self.scenario_payload(scenario, ticks, rows, duration)

    def strategies(self, limit):
        self.verify_inputs()
        return strategy_batch.run(Namespace(
            engine=self.engine, config=self.config_path, archive=self.archive_path, max_candidates=limit,
            max_blocks=2000, workers=2, train_percent=65, timeout=15,
        ))

    def evolution_report(self):
        if self.evolution_state:
            if not self.evolution_state.exists():
                return None
            self.verify_inputs()
            state = evolution_loop.load_checkpoint(self.evolution_state)
            identity = state["identity"]
            if (identity["engine_sha256"] != self.engine_hash or
                    identity["config_sha256"] != hashlib.sha256(self.config).hexdigest()):
                raise ValueError("evolution state does not match the current engine or config")
            lines = self.archive_path.read_bytes().splitlines(keepends=True)
            consumed, _, _ = evolution_loop.verify_prefix(state, self.archive, lines)
            remaining = max(0, len(lines) - identity["train_blocks"] - consumed)
            return evolution_loop.public_report(state, remaining_blocks=remaining)
        if self.dataset["built_in"]:
            return read_json(EVIDENCE / "v0.3.7/drift-report.json")
        return None

    def advance_evolution(self):
        if self.evolution_state is None:
            raise ValueError("evolution requires an operator-selected ledger")
        self.verify_inputs()
        report = self.evolution_report()
        settings = report["identity"] if report else {}
        return evolution_loop.run(Namespace(
            engine=self.engine, config=self.config_path, archive=self.archive_path, state=self.evolution_state,
            train_blocks=settings.get("train_blocks", 72), holdout_blocks=settings.get("holdout_blocks", 36),
            max_epochs=4, max_candidates=settings.get("candidate_limit", 18), workers=2, timeout=15,
        ))

    def build(self, live):
        self.verify_inputs()
        start = perf_counter_ns()
        results, batch = compare_survival.run_batch(
            self.engine, self.config_path, self.archive_path, self.archive, self.market, self.refinements,
            HORIZONS, SLIPPAGES, LATENCIES, 30,
        )
        batch["verified_wall_ns"] = perf_counter_ns() - start
        scenarios = {}
        origins = None
        for scenario, (ticks, rows) in results.items():
            payload = self.scenario_payload(scenario, ticks, rows, None)
            rows = payload.pop("rows")
            origin_map = {
                row["origin_height"]: {field: row[field] for field in ORIGIN_FIELDS}
                for row in rows
            }
            if origins is None:
                origins = origin_map
            elif origins != origin_map:
                raise ValueError("origin candidates changed across scenarios")
            payload["outcomes"] = [[row[field] for field in OUTCOME_FIELDS] for row in rows]
            scenarios[f"{scenario.horizon}/{scenario.slippage_bps}/{scenario.latency_ms}"] = payload
        data = {
            "live": live,
            "scenarios": scenarios,
            "batch": batch,
            "strategy": self.strategies(18) if self.dataset["built_in"] else None,
            "evolution": self.evolution_report(),
            "evolution_sample": self.dataset["built_in"] and self.evolution_state is None,
            "evolution_writable": live and self.evolution_state is not None,
            "origins": origins,
            "outcome_fields": OUTCOME_FIELDS,
            "block_hashes": {row.block.height: row.block.hash for row in self.archive},
            "dataset": self.dataset,
            "frontier": self.frontier,
            "core": self.core,
        }
        html = (Path(__file__).parent / "index.html").read_text(encoding="utf-8")
        return html.replace("__ARBENGINE_DATA__", json.dumps(data, separators=(",", ":")).replace("<", "\\u003c")).encode()


def serve(workbench, port):
    page = workbench.build(live=True)
    in_use = Lock()

    class Handler(BaseHTTPRequestHandler):
        def authorized_host(self):
            return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

        def reply(self, status, content, media):
            self.send_response(status)
            self.send_header("Content-Type", media)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)

        def reply_json(self, status, data):
            self.reply(status, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8")

        def do_GET(self):
            if not self.authorized_host():
                return self.reply_json(403, {"error": "本地访问专用。"})
            if self.path == "/api/evolution" and workbench.evolution_state is not None:
                try:
                    return self.reply_json(200, workbench.evolution_report())
                except (ValueError, RuntimeError, KeyError, OSError):
                    return self.reply_json(502, {"error": "演化账本校验失败，请检查本地引擎和归档。"})
            if self.path not in ("/", "/index.html"):
                return self.reply_json(404, {"error": "页面不存在。"})
            self.reply(200, page, "text/html; charset=utf-8")

        def do_POST(self):
            origin = self.headers.get("Origin")
            if not self.authorized_host() or origin not in (None, f"http://{self.headers.get('Host')}"):
                return self.reply_json(403, {"error": "仅允许同源重算。"})
            if self.path not in ("/api/runs", "/api/strategies", "/api/evolution"):
                return self.reply_json(404, {"error": "接口不存在。"})
            if self.headers.get_content_type() != "application/json":
                return self.reply_json(415, {"error": "请发送 JSON 参数。"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= 1024:
                    raise ValueError("请求长度超出限制。")
                self.connection.settimeout(4)
                payload = json.loads(self.rfile.read(length))
                if self.path == "/api/runs":
                    argument = options(payload)
                elif self.path == "/api/evolution":
                    if workbench.evolution_state is None:
                        return self.reply_json(403, {"error": "启动工作台时需指定本地演化账本。"})
                    if not isinstance(payload, dict) or payload:
                        raise ValueError("evolution run accepts no payload fields")
                    argument = None
                else:
                    if not isinstance(payload, dict) or set(payload) != {"limit"} or type(payload["limit"]) is not int:
                        raise ValueError("invalid strategy batch")
                    argument = payload["limit"]
                    if argument not in (8, 12, 18, 24):
                        raise ValueError("invalid strategy batch limit")
            except (ValueError, OSError):
                return self.reply_json(400, {"error": "无效的情景参数。"})
            if not in_use.acquire(blocking=False):
                return self.reply_json(429, {"error": "已有重算运行，请稍后重试。"})
            try:
                if self.path == "/api/runs":
                    result = workbench.run(argument)
                elif self.path == "/api/strategies":
                    result = workbench.strategies(argument)
                else:
                    result = workbench.advance_evolution()
            except (ValueError, RuntimeError, KeyError, subprocess.SubprocessError, OSError):
                return self.reply_json(502, {"error": "C++ 重算未通过，请检查本地引擎和归档。"})
            finally:
                in_use.release()
            self.reply_json(200, result)

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        print(f"ArbEngine workbench: http://127.0.0.1:{port}", flush=True)
        server.serve_forever()


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--engine", type=Path, default=ROOT / "build" / "arbengine")
    parser.add_argument("--config", type=Path, help="market config for a verified archive")
    parser.add_argument("--archive", type=Path, help="canonical v1 snapshot archive")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--evolution-state", type=Path, help="local research checkpoint to read or continue")
    parser.add_argument("--export", type=Path, help="write a portable offline HTML with verified results")
    args = parser.parse_args()
    if (args.config is None) != (args.archive is None):
        parser.error("--config and --archive must be supplied together")
    workbench = Workbench(args.engine, args.config or CONFIG, args.archive or ARCHIVE, args.evolution_state)
    if args.export:
        args.export.parent.mkdir(parents=True, exist_ok=True)
        args.export.write_bytes(workbench.build(live=False))
    elif 1024 <= args.port <= 65535:
        serve(workbench, args.port)
    else:
        parser.error("port must be 1024–65535")


if __name__ == "__main__":
    main()
