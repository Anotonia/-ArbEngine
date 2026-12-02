"""Exercise the browser data and live workbench against the compiled engine."""
from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener


ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def running_workbench(*launch_args):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    net = build_opener(ProxyHandler({}))
    server = subprocess.Popen(
        [sys.executable, "-m", "console.workbench", "--engine", str(ENGINE), "--port", str(port), *launch_args],
        cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(120):
            try:
                with net.open(url + "/", timeout=2) as response:
                    html = response.read().decode()
                break
            except URLError:
                if server.poll() is not None:
                    raise RuntimeError("workbench failed before readiness")
                time.sleep(0.025)
        else:
            raise TimeoutError("workbench did not reach readiness")
        yield url, net, html
    finally:
        if server.poll() is None:
            server.terminate()
            server.wait(timeout=5)


class WorkbenchAcceptance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        resources = ExitStack()
        cls.addClassCleanup(resources.close)
        cls.url, cls.net, cls.html = resources.enter_context(running_workbench())

    def test_compact_catalog_preserves_all_outcomes(self):
        data = json.loads(self.html.split('type="application/json">', 1)[1].split("</script>", 1)[0])
        self.assertEqual(len(data["scenarios"]), 18)
        self.assertEqual(len(data["origins"]), 180)
        self.assertEqual(len(data["block_hashes"]), 240)
        self.assertEqual(len(data["evolution"]["epochs"]), 6)
        self.assertEqual(data["evolution"]["epochs"][4]["decision"], "fallback_baseline")
        self.assertTrue(data["evolution_sample"])
        self.assertFalse(data["evolution_writable"])
        self.assertLess(len(self.html.encode()), 790000)
        for scenario in data["scenarios"].values():
            self.assertEqual(len(scenario["outcomes"]), 180)
            self.assertFalse(scenario["execution_enabled"])

    def post(self, payload, origin=None):
        request = Request(self.url + "/api/runs", data=json.dumps(payload).encode(),
                          headers={"Content-Type": "application/json", "Origin": origin or self.url})
        return self.net.open(request, timeout=16)

    def test_actual_cpp_recompute_and_cohort(self):
        with self.post({"horizon": 1, "slippage": 50, "latency": 250}) as response:
            result = json.load(response)
        self.assertEqual(len(result["rows"]), 180)
        self.assertEqual(result["study"]["common_target_window"]["survives"], 79)
        self.assertEqual(result["study"]["common_reserve_episode_origins"]["assessed_targets"], 137)
        self.assertFalse(result["execution_enabled"])
        self.assertIsNone(result["realized_pnl"])

    def test_strategy_batch_is_a_real_read_only_run(self):
        request = Request(self.url + "/api/strategies", data=b'{"limit":18}',
                          headers={"Content-Type": "application/json", "Origin": self.url})
        with self.net.open(request, timeout=16) as response:
            result = json.load(response)
        self.assertEqual(result["generation"]["training_candidates"], 18)
        self.assertGreater(result["generation"]["outcome_driven_candidates"], 0)
        self.assertEqual(result["holdout"]["champion"]["metrics"]["quote_work"]["leg_quotes"], 280)
        self.assertFalse(result["activation_enabled"])
        self.assertFalse(result["execution_enabled"])

    def test_evolution_persists_and_can_be_read_after_reload(self):
        closed = Request(self.url + "/api/evolution", data=b"{}", headers={"Content-Type": "application/json"})
        with self.assertRaises(HTTPError) as error:
            self.net.open(closed, timeout=16)
        self.assertEqual(error.exception.code, 403)
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "evolution.json"
            with running_workbench("--evolution-state", str(state)) as (url, net, _):
                endpoint = url + "/api/evolution"
                with net.open(endpoint, timeout=16) as response:
                    self.assertIsNone(json.load(response))
                request = Request(endpoint, data=b"{}", headers={"Content-Type": "application/json"})
                with net.open(request, timeout=16) as response:
                    first = json.load(response)
                self.assertEqual(first["new_epochs"], 4)
                self.assertFalse(first["execution_enabled"])
                ledger = state.read_bytes()
                for refresh in (endpoint, request):
                    with net.open(refresh, timeout=16) as response:
                        later = json.load(response)
                    self.assertEqual(later["new_epochs"], 0)
                    self.assertEqual(later["epochs"], first["epochs"])
                self.assertEqual(state.read_bytes(), ledger)

    def test_rejects_unexpected_config_and_cross_origin(self):
        params = {"horizon": 1, "slippage": 50, "latency": 250}
        for payload, origin, status in (
            (params | {"archive": "/unexpected"}, None, 400),
            (params | {"horizon": True}, None, 400),
            (params, "https://foreign.invalid", 403),
        ):
            with self.subTest(payload=payload, origin=origin), self.assertRaises(HTTPError) as error:
                self.post(payload, origin)
            self.assertEqual(error.exception.code, status)


if __name__ == "__main__":
    ENGINE = Path(sys.argv.pop(1)).resolve(strict=True)
    unittest.main(verbosity=2)
