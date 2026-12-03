"""MCP server and live Unix-socket client tests for Asterion Lab.

Run with the bundled interpreter:
python3 -I -B mcp_test.py <source> <generated-python> <engine-directory>
"""
import asyncio
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps/services/common/python"))
sys.path[:0] = [sys.argv.pop(1), sys.argv.pop(1), sys.argv.pop(1), str(Path(__file__).parent)]

from asterion.lab_pb2 import Request  # noqa: E402
from asterion_lab import __main__ as lab_main  # noqa: E402
from asterion_lab.client import LabClient, live_endpoint  # noqa: E402
from asterion_lab.log import ProcessLog  # noqa: E402
from asterion_lab.mcp import LabMCPServer, PROTOCOL_VERSION  # noqa: E402
from service_fixture import Service  # noqa: E402
from warehouse_fixture import DAYS, warehouse  # noqa: E402

EXAMPLES = Path(__file__).resolve().parents[2] / "research"


def _git(root: Path, *args: str):
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=test", "-c", "user.email=test@invalid", *args],
        check=True,
        capture_output=True,
    )


class MCPTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="asterion-mcp-"))
        self.root = self.tmp / "root"
        self.lab_home = self.root / "lab"
        self.lab_dir = self.lab_home / "data"
        self.lab_dir.mkdir(parents=True)
        (self.lab_home / "logs").mkdir(parents=True)
        self.repo = self.root / "research"
        shutil.copytree(EXAMPLES, self.repo)
        _git(self.repo, "init")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "initial")

        warehouse(self.lab_dir)
        self.runner = asyncio.Runner()
        self.addCleanup(self.runner.close)
        self.service = Service("lab", self.lab_dir, ProcessLog("mcp_test", self.lab_home))
        self.service.initialized = True
        self.client = LabClient(self.root, repository=self.repo, service=self.service)
        self.server = LabMCPServer(self.client)

    def tearDown(self):
        async def finish_workers():
            self.service.stop_workers()
            await asyncio.gather(*self.service.recording.values())

        self.runner.run(finish_workers())
        self.server.close()
        self.service.reads.shutdown(wait=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _call(self, name: str, arguments: dict | None = None) -> dict:
        reply = self.runner.run(
            self.server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments or {}},
                }
            )
        )
        self.assertIsNotNone(reply)
        result = reply["result"]
        self.assertFalse(result["isError"], result)
        return json.loads(result["content"][0]["text"])

    def test_mcp_protocol_handshake_and_error_reporting(self):
        init = self.runner.run(
            self.server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        )
        self.assertEqual(init["result"]["protocolVersion"], PROTOCOL_VERSION)
        self.assertIn("tools", init["result"]["capabilities"])

        notif = self.runner.run(
            self.server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"})
        )
        self.assertIsNone(notif)

        tools = self.runner.run(
            self.server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        )
        names = {t["name"] for t in tools["result"]["tools"]}
        self.assertIn("lab_run_backtest", names)
        self.assertIn("lab_evaluate_factor", names)
        self.assertIn("lab_run_sweep", names)

        bad = self.runner.run(
            self.server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "no_such_tool", "arguments": {}},
                }
            )
        )
        self.assertTrue(bad["result"]["isError"])

    def test_end_to_end_source_factor_backtest_and_sweep_via_mcp(self):
        info = self._call("lab_dataset_info")
        self.assertTrue(info["dataset_version"])
        self.assertGreaterEqual(info["total_contracts"], 2)

        modules = self._call("lab_list_modules")
        self.assertTrue(any(f["id"].startswith("price.") for f in modules["factors"]))
        self.assertTrue(any(s["id"].startswith("ma_cross.") for s in modules["strategies"]))

        # Save and read a user factor module
        factor_code = (
            '"""Custom test factor."""\n'
            "import numpy as np\n\n"
            "def simple_ret(close, window: int = 3):\n"
            "    out = np.full_like(close, np.nan, dtype=float)\n"
            "    if len(close) > window:\n"
            "        out[window:] = close[window:] / close[:-window] - 1.0\n"
            "    return out\n"
        )
        saved = self._call(
            "lab_save_source",
            {"path": "factors/mcp_custom.py", "content": factor_code, "create": True},
        )
        self.assertTrue(saved["saved"])
        read_back = self._call("lab_read_source", {"path": "factors/mcp_custom.py"})
        self.assertIn("def simple_ret", read_back["content"])
        self.assertFalse(read_back["read_only"])

        # Evaluate factor through Lab's deterministic worker
        fac = self._call(
            "lab_evaluate_factor",
            {
                "id": "fac-mcp-1",
                "factor": "mcp_custom.simple_ret",
                "params": {"window": 2},
                "symbols": ["SHFE/rb/2026-05", "SHFE/rb/2026-10"],
                "first_day": DAYS[0].isoformat(),
                "last_day": DAYS[-1].isoformat(),
                "horizons": [1, 3],
                "groups": 2,
                "cost_bps": 2.0,
            },
        )
        self.assertEqual(fac["state"], "succeeded", fac)
        self.assertEqual(fac["id"], "fac-mcp-1")
        self.assertEqual(len(fac["horizons"]), 2)

        # Run single backtest through C++ replay
        bt = self._call(
            "lab_run_backtest",
            {
                "id": "bt-mcp-1",
                "strategy": "ma_cross.MaCross",
                "params": {"fast": 2, "slow": 4, "lots": 1},
                "symbols": ["SHFE/rb"],
                "first_day": DAYS[0].isoformat(),
                "last_day": DAYS[-1].isoformat(),
                "slippage_ticks": 1,
            },
        )
        self.assertEqual(bt["state"], "succeeded", bt)
        self.assertEqual(bt["id"], "bt-mcp-1")
        self.assertIn("total_return", bt["metrics"])
        self.assertIn("diagnostics", bt)

        # Run slippage stress sweep
        sw = self._call(
            "lab_run_sweep",
            {
                "id": "sw-mcp-slip",
                "strategy": "ma_cross.MaCross",
                "params": {"fast": 2, "slow": 4, "lots": 1},
                "symbols": ["SHFE/rb"],
                "first_day": DAYS[0].isoformat(),
                "last_day": DAYS[-1].isoformat(),
                "stress_slippage_ticks": [0, 2],
                "processes": 1,
            },
        )
        self.assertFalse(sw["active"])
        self.assertEqual(len(sw["runs"]), 2)
        self.assertTrue(all(r["state"] == "succeeded" for r in sw["runs"]))

        # Query lists and activity
        runs = self._call("lab_list_runs", {"kind": "runs", "limit": 10})
        self.assertTrue(any(r["id"] == "bt-mcp-1" for r in runs["runs"]))
        factors = self._call("lab_list_runs", {"kind": "factors"})
        self.assertTrue(any(f["id"] == "fac-mcp-1" for f in factors["factors"]))
        activity = self._call("lab_get_activity")
        self.assertGreaterEqual(activity["max_processes"], 1)

    def test_live_unix_socket_endpoint_discovery_and_rpc(self):
        sock_path = self.tmp / "lab.sock"
        pointer = self.lab_home / "endpoint.json"

        async def exercise():
            server = await asyncio.start_unix_server(
                lambda r, w: lab_main.connection(self.service, r, w), path=str(sock_path)
            )
            lab_main._publish_endpoint(pointer, str(sock_path))
            try:
                mode = stat.S_IMODE(os.stat(pointer).st_mode)
                self.assertEqual(mode, 0o600)
                self.assertEqual(live_endpoint(self.root), str(sock_path))

                # LabClient without injected service discovers and uses live socket!
                live_client = LabClient(self.root, repository=self.repo)
                reply = await live_client.call(Request(get_health={}))
                self.assertTrue(reply.get_health.ready)
                self.assertIsNone(live_client._local_service)
                await live_client.close()
            finally:
                lab_main._clear_endpoint(pointer)
                server.close()
                await server.wait_closed()
            self.assertFalse(pointer.exists())

        self.runner.run(exercise())


if __name__ == "__main__":
    unittest.main()
