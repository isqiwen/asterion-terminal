"""End-to-end tests for ResearchLedger anti-overfitting guardrails and Red-Team checks."""
import asyncio
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

LAB_SOURCE, GENERATED_PYTHON, ENGINE_PYTHON = sys.argv[1:4]
sys.argv = [sys.argv[0], *sys.argv[4:]]
ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    LAB_SOURCE,
    str(ROOT / "apps/services/common/python"),
    GENERATED_PYTHON,
    ENGINE_PYTHON,
    str(Path(__file__).resolve().parent),
]

from service_fixture import Service
from warehouse_fixture import DAYS, closes, contract_row, daily, warehouse
from warehouse_writer import Warehouse

from asterion_lab.client import LabClient
from asterion_lab.log import ProcessLog
from asterion_lab.mcp import LabMCPServer

EXAMPLES = ROOT / "research"


def _git(directory: Path, *args: str):
    env = {
        "PATH": "/usr/bin:/bin",
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "t@t",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    subprocess.run(["git", "-C", str(directory), *args], check=True, env=env, capture_output=True)


class LedgerAndRedTeamTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="asterion-ledger-test-"))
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
        self.service = Service("lab", self.lab_dir, ProcessLog("ledger_test", self.lab_home))
        self.service.initialized = True
        self.client = LabClient(self.root, repository=self.repo, service=self.service)
        self.server = LabMCPServer(self.client)
        self.dataset_version = self._call("lab_dataset_info")["dataset_version"]

    def tearDown(self):
        async def finish_workers():
            self.service.stop_workers()
            await asyncio.gather(*self.service.recording.values())

        self.runner.run(finish_workers())
        self.server.close()
        self.service.reads.shutdown(wait=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _raw_call(self, name: str, arguments: dict | None = None) -> dict:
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
        return reply["result"]

    def _call(self, name: str, arguments: dict | None = None) -> dict:
        result = self._raw_call(name, arguments)
        self.assertFalse(result["isError"], result)
        return json.loads(result["content"][0]["text"])

    def _call_error(self, name: str, arguments: dict | None = None) -> str:
        result = self._raw_call(name, arguments)
        self.assertTrue(result["isError"], f"expected error from {name}, got: {result}")
        return result["content"][0]["text"]

    def test_holdout_boundary_and_trial_budget_guardrails(self):
        holdout = DAYS[20].isoformat()
        sess = self._call(
            "ledger_create_session",
            {
                "session_id": "rs-guard",
                "title": "Trend exploration",
                "goal": "Test MA cross on SHFE/rb",
                "dataset_version": self.dataset_version,
                "holdout_begin": holdout,
                "trial_budget": 2,
            },
        )
        self.assertEqual(sess["trials_used"], 0)
        self.assertEqual(sess["trial_budget"], 2)

        self._call("ledger_upsert_hypothesis", {
            "title": "Trend", "hypothesis_id": "H-guard", "session_id": "rs-guard",
            "plan": {"first_day": DAYS[0].isoformat(), "development_end": DAYS[19].isoformat(),
                     "final_day": DAYS[-1].isoformat(), "period": "day", "primary_horizon": 1},
        })

        # Exploration past holdout_begin is blocked without consuming trial budget
        err = self._call_error(
            "lab_run_backtest",
            {
                "id": "bt-leak",
                "strategy": "ma_cross.MaCross",
                "params": {"fast": 2, "slow": 4, "lots": 1},
                "symbols": ["SHFE/rb"],
                "first_day": DAYS[0].isoformat(),
                "last_day": DAYS[-1].isoformat(),
                "session_id": "rs-guard", "hypothesis_id": "H-guard",
            },
        )
        self.assertIn("holdout boundary violation", err)
        self.assertEqual(self._call("ledger_get_session", {"session_id": "rs-guard"})["session"]["trials_used"], 0)

        warehouse(self.lab_dir, fundamentals=True)
        self.assertNotEqual(self._call("lab_dataset_info")["dataset_version"], self.dataset_version)
        grid = {"session_id": "rs-guard", "hypothesis_id": "H-guard", "strategy": "ma_cross.MaCross",
                "symbols": ["SHFE/rb", "SHFE/cu"], "separate_symbols": True, "values": {"fast": [2, 3]},
                "first_day": DAYS[0].isoformat(), "last_day": DAYS[19].isoformat()}
        self.assertIn("trial budget exhausted", self._call_error("lab_run_sweep", grid))
        # Two exploration runs strictly before holdout_begin succeed and consume budget
        for idx, fast in enumerate((2, 3), start=1):
            bt = self._call(
                "lab_run_backtest",
                {
                    "id": f"bt-dev-{idx}",
                    "strategy": "ma_cross.MaCross",
                    "params": {"fast": fast, "slow": 5, "lots": 1},
                    "symbols": ["SHFE/rb"],
                    "first_day": DAYS[0].isoformat(),
                    "last_day": DAYS[19].isoformat(),
                    "session_id": "rs-guard", "hypothesis_id": "H-guard",
                },
            )
            self.assertEqual(bt["state"], "succeeded")
            self.assertEqual(bt["dataset_version"], self.dataset_version)

        self._call_error("lab_run_backtest", {"strategy": "ma_cross.MaCross", "symbols": ["SHFE/rb"],
                         "first_day": DAYS[0].isoformat(), "last_day": "", "session_id": "rs-guard",
                         "hypothesis_id": "H-guard"})
        self._call_error("ledger_post_event", {"session_id": "rs-guard", "hypothesis_id": "H-guard",
                         "seat": "redteam", "summary": "passed", "kind": "verdict"})
        self._call_error("ledger_transition_hypothesis", {"hypothesis_id": "H-guard", "stage": "candidate"})

        # Third exploration run is rejected due to exhausted trial budget
        err = self._call_error(
            "lab_run_backtest",
            {
                "id": "bt-over",
                "strategy": "ma_cross.MaCross",
                "params": {"fast": 4, "slow": 6, "lots": 1},
                "symbols": ["SHFE/rb"],
                "first_day": DAYS[0].isoformat(),
                "last_day": DAYS[19].isoformat(),
                "session_id": "rs-guard", "hypothesis_id": "H-guard",
            },
        )
        self.assertIn("trial budget exhausted", err)

        # Exploration cannot opt into the final holdout.
        error = self._call_error(
            "lab_run_backtest",
            {
                "id": "bt-oos-final",
                "strategy": "ma_cross.MaCross",
                "params": {"fast": 2, "slow": 5, "lots": 1},
                "symbols": ["SHFE/rb"],
                "first_day": DAYS[0].isoformat(),
                "last_day": DAYS[-1].isoformat(),
                "session_id": "rs-guard", "hypothesis_id": "H-guard",
                "allow_holdout": True,
            },
        )
        self.assertIn("unsupported arguments", error)

    def test_graveyard_discipline_and_candidate_gate(self):
        self._call(
            "ledger_create_session",
            {
                "session_id": "rs-grave",
                "title": "Carry research",
                "dataset_version": self.dataset_version,
            },
        )
        hyp = self._call(
            "ledger_upsert_hypothesis",
            {
                "session_id": "rs-grave",
                "hypothesis_id": "H-carry-1",
                "title": "Near-far carry rank",
                "thesis": "Backwardated metals outperform contango.",
                "family": "carry",
                "module_ref": "factors/carry_dead.py",
            },
        )
        self.assertEqual(hyp["stage"], "proposed")
        proposed_events = self._call("ledger_get_session", {"session_id": "rs-grave"})["events"]
        self.assertTrue(
            any(
                ev["kind"] == "hub"
                and ev["hypothesis_id"] == "H-carry-1"
                and "proposed" in ev["summary"]
                for ev in proposed_events
            )
        )

        # Cannot jump directly to candidate without passing Red-Team audit
        err = self._call_error(
            "ledger_transition_hypothesis",
            {"hypothesis_id": "H-carry-1", "stage": "candidate"},
        )
        self.assertIn("lab_red_team_audit", err)

        # Rejecting without reason or failure_tags fails
        self._call_error(
            "ledger_transition_hypothesis",
            {"hypothesis_id": "H-carry-1", "stage": "rejected", "verdict_reason": "weak"},
        )
        self._call_error(
            "ledger_transition_hypothesis",
            {"hypothesis_id": "H-carry-1", "stage": "rejected", "failure_tags": ["cost_killed"]},
        )

        # Proper rejection moves hypothesis into Graveyard and makes it searchable
        rejected = self._call(
            "ledger_transition_hypothesis",
            {
                "hypothesis_id": "H-carry-1",
                "stage": "rejected",
                "verdict_reason": "Sharpe collapses at 2-tick slippage",
                "failure_tags": ["cost_killed"],
                "seat": "redteam-1",
            },
        )
        self.assertEqual(rejected["stage"], "rejected")

        found = self._call("ledger_search_graveyard", {"family": "carry", "tag": "cost_killed"})
        self.assertEqual(len(found["matches"]), 1)
        self.assertEqual(found["matches"][0]["id"], "H-carry-1")

    def test_barrier_ast_lookahead_and_factor_redundancy(self):
        self._call(
            "ledger_create_session",
            {
                "session_id": "rs-bar",
                "title": "Barrier checks",
                "dataset_version": self.dataset_version,
            },
        )
        self._call(
            "ledger_upsert_hypothesis",
            {
                "session_id": "rs-bar",
                "hypothesis_id": "H-leak",
                "title": "Lookahead factor",
                "family": "momentum",
                "module_ref": "factors/leaky_factor.py",
            },
        )
        leaky_code = (
            "import numpy as np\n"
            "import requests\n\n"
            "def leaky(close):\n"
            "    return np.roll(close, -1) / close - 1.0\n"
        )
        self._call(
            "lab_save_source",
            {"path": "factors/leaky_factor.py", "content": leaky_code, "create": True},
        )
        barrier = self._call(
            "lab_barrier_check",
            {
                "session_id": "rs-bar",
                "hypothesis_id": "H-leak",
            },
        )
        self.assertFalse(barrier["passed"])
        self.assertIn("lookahead", barrier["failure_tags"])
        self.assertIn("implementation_bug", barrier["failure_tags"])

        # Seed 4 products so cross-sectional Spearman rank correlations are finite (>= 3 symbols)
        products = [f"q{i:02d}" for i in range(4)]
        writer = Warehouse(self.lab_dir).writer()
        contracts, jan, feb = [], [], []
        for idx, product in enumerate(products):
            m1, m2 = f"SHFE/{product}/2026-05", f"SHFE/{product}/2026-10"
            contracts.extend([contract_row(m1), contract_row(m2)])
            for day_i, (day, base) in enumerate(zip(DAYS, closes(len(DAYS)))):
                price = base + idx * (15 + day_i)
                target = jan if day.isoformat() < "2026-02" else feb
                target.append(daily(m1, day, price, 1000 + idx * 50 + day_i * 10 if day_i < 15 else 100))
                target.append(daily(m2, day, price + 20, 500 if day_i < 15 else 2000 + idx * 60 + day_i * 10))
        writer.put_rows("contracts/SHFE", "contracts", contracts)
        writer.add_days(
            "SHFE", "2026-01", jan, [day.isoformat() for day in DAYS if day.isoformat() < "2026-02"]
        )
        writer.add_days(
            "SHFE", "2026-02", feb, [day.isoformat() for day in DAYS if day.isoformat() >= "2026-02"]
        )
        writer.commit()

        self._call("ledger_create_session", {
            "session_id": "rs-factor", "title": "factor", "dataset_version": self._call("lab_dataset_info")["dataset_version"],
        })
        self._call("ledger_upsert_hypothesis", {
            "title": "Composite", "hypothesis_id": "H-factor", "session_id": "rs-factor",
            "plan": {"first_day": DAYS[0].isoformat(), "development_end": DAYS[-1].isoformat(),
                     "period": "day", "primary_horizon": 1},
        })
        # Redundant composite factor check (momentum vs reversal -> |corr| == 1.0 > 0.75)
        fac = self._call(
            "lab_evaluate_factor",
            {
                "id": "fac-dup-1",
                "factor": "price.momentum",
                "params": {"lookback": 3},
                "extra_factors": [{"factor": "price.reversal", "params": {"lookback": 3}}],
                "symbols": [f"SHFE/{p}" for p in products],
                "first_day": DAYS[0].isoformat(),
                "last_day": DAYS[-1].isoformat(),
                "horizons": [1],
                "groups": 2,
                "session_id": "rs-factor", "hypothesis_id": "H-factor",
            },
        )
        self.assertEqual(fac["state"], "succeeded")
        dup_check = self._call(
            "lab_barrier_check",
            {
                "session_id": "rs-factor", "hypothesis_id": "H-factor",
                "factor_id": "fac-dup-1",
                "max_corr": 0.75,
            },
        )
        self.assertFalse(dup_check["passed"], dup_check)
        self.assertIn("redundant_factor", dup_check["failure_tags"])

    def _rising_market(self):
        warehouse(self.lab_dir, rising=True)
        self.dataset_version = self._call("lab_dataset_info")["dataset_version"]

    def test_red_team_audit_unlocks_candidate_and_tracks_seats(self):
        self._rising_market()
        self._call(
            "ledger_create_session",
            {
                "session_id": "rs-full",
                "title": "MA Cross full loop",
                "dataset_version": self.dataset_version,
                "trial_budget": 5,
                "holdout_begin": DAYS[22].isoformat(),
            },
        )
        self._call(
            "ledger_update_seat",
            {
                "session_id": "rs-full",
                "seat": "builder-1",
                "role": "builder",
                "state": "working",
                "hypothesis_id": "H-ma-1",
                "task": "Running MaCross backtest and slippage stress",
            },
        )
        proposal = dict(session_id="rs-full", hypothesis_id="H-ma-1", title="Short-window trend on rb",
                        family="trend", module_ref="strategies/ma_cross.py")
        plan = dict(first_day=DAYS[0].isoformat(), development_end=DAYS[21].isoformat(),
                    final_day=DAYS[-1].isoformat(), period="day", primary_horizon=1, competing_flow_multiple=2)
        self._call("ledger_upsert_hypothesis", proposal | {"plan": plan})
        bt = self._call(
            "lab_run_backtest",
            {
                "id": "bt-rt-1",
                "strategy": "ma_cross.MaCross",
                "params": {"fast": 2, "slow": 4, "lots": 1},
                "symbols": ["SHFE/rb"],
                "first_day": DAYS[0].isoformat(),
                "last_day": DAYS[21].isoformat(),
                "slippage_ticks": 1,
                "session_id": "rs-full",
                "hypothesis_id": "H-ma-1",
                "seat": "builder-1",
            },
        )
        self.assertEqual(bt["state"], "succeeded")

        stress = dict(run_id="bt-rt-1", slippage_ticks=[0, 2], processes=1,
                      session_id="rs-full", hypothesis_id="H-ma-1", seat="redteam-1")
        audit_args = {"session_id": "rs-full", "hypothesis_id": "H-ma-1", "run_id": "bt-rt-1",
                      "sweep_id": "sw-rt-slip"}
        self._call("lab_capacity_curve", stress | {"id": "solo-stress", "competing_flow_multiples": [0]})
        solo = self._call("lab_red_team_audit", audit_args | {"sweep_id": "solo-stress"})
        self.assertEqual(solo["failure_tags"], ["crowding_stress"])
        for other in (1, 3):
            sweep = f"other-{other}"
            self._call("lab_capacity_curve", stress | {"id": sweep, "competing_flow_multiples": [other]})
            wrong = self._call("lab_red_team_audit", audit_args | {"sweep_id": sweep})
            self.assertEqual(wrong["failure_tags"], ["crowding_stress"])
            self.assertEqual(next(c for c in wrong["checks"] if c["name"] == "competing_flow_stress")["threshold"], 2)
        self.assertIn("immutable", self._call_error("ledger_upsert_hypothesis",
                      proposal | {"plan": plan | {"competing_flow_multiple": 1}}))
        self.assertIsNone(self.server.ledger.holdout_use("rs-full"))
        curve = dict(id="sw-rt-slip", run_id="bt-rt-1", session_id="rs-full", hypothesis_id="H-ma-1",
                     deposits=["50000"], competing_flow_multiples=[1, 2, 3], slippage_ticks=[0, 2], processes=1)
        self.assertIn("outside this hypothesis", self._call_error("lab_capacity_curve", curve | {"run_id": "other-1-0"}))
        before = self.server.ledger.get_session_summary("rs-full")["trials_used"]
        result = self._call("lab_capacity_curve", curve)
        self.assertEqual(len(result["runs"]), 10)
        self.assertEqual(self.server.ledger.get_session_summary("rs-full")["trials_used"], before + 1)
        self.assertTrue(all(r["net_pnl"] is not None for r in result["runs"]))
        self._call_error("lab_red_team_audit", audit_args | {"min_dsr": 0})
        self.assertFalse(self._call("lab_red_team_audit", audit_args | {"sweep_id": ""})["passed"])
        (self.repo / "strategies/ma_cross.py").write_text("raise RuntimeError('working tree was loaded')\n")

        async def competing_audits():
            return await asyncio.gather(*(self.server.call_tool("lab_red_team_audit", audit_args) for _ in range(2)))
        audit, retry = self.runner.run(competing_audits())
        self.assertEqual(retry, audit)
        self.assertEqual(self._call("lab_red_team_audit", audit_args), audit)
        self.assertEqual(audit["effective_trials"], 1)
        margin = self.service.runs.record("bt-rt-1")["data"]["diagnostics"]["capacity"]["breakeven_alpha_decay"]
        cost = next(c for c in audit["checks"] if c["name"] == "net_cost_survival")
        self.assertEqual(cost["benchmark"], "contract_bar_open")
        self.assertAlmostEqual(cost["value"], 1 - margin)
        self.assertEqual(next(c for c in audit["checks"] if c["name"] == "holdout_oos")["oos_days"], 8)
        self._call_error("lab_red_team_audit", audit_args | {"run_id": "sw-rt-slip-0"})
        self._call_error("ledger_upsert_hypothesis", {"session_id": "rs-full", "hypothesis_id": "H-ma-1",
                         "title": "different strategy", "module_ref": "strategies/different.py"})
        self.assertTrue(audit["passed"], audit)
        self.assertIn("dsr", audit["metrics"])

        # Passing verdict now unlocks transition to candidate
        cand = self._call(
            "ledger_transition_hypothesis",
            {
                "hypothesis_id": "H-ma-1",
                "stage": "candidate",
                "verdict_reason": "Passed Red-Team DSR & 2-tick slippage audit",
                "seat": "redteam-1",
            },
        )
        self.assertEqual(cand["stage"], "candidate")

        detail = self._call("ledger_get_session", {"session_id": "rs-full"})
        self.assertEqual(detail["session"]["stage_counts"]["candidate"], 1)
        self.assertEqual(detail["session"]["seats_active"], 1)
        # Only actual checker/verdict gate outcomes count as accepted, not plain backtest/sweep runs.
        self.assertEqual(detail["session"]["checker_accepted"], 1)
        run_events = [ev for ev in detail["events"] if ev["summary"].startswith(("backtest ", "sweep "))]
        self.assertEqual(len(run_events), 5)
        self.assertTrue(all(ev["accepted"] is None for ev in run_events))
        self.assertEqual(detail["seats"][0]["seat"], "builder-1")

        # Verify read-only Lab Protobuf RPCs used by Terminal AutoResearch view
        from asterion.lab_pb2 import Request

        listed_pb = self.runner.run(
            self.service.reply(Request(id=10, list_research_sessions={"limit": 10}))
        ).list_research_sessions
        self.assertEqual(len(listed_pb.sessions), 1)
        self.assertEqual(listed_pb.sessions[0].id, "rs-full")
        self.assertEqual(listed_pb.sessions[0].stage_counts["candidate"], 1)

        detail_pb = self.runner.run(
            self.service.reply(
                Request(id=11, get_research_session={"session_id": "rs-full", "event_limit": 20})
            )
        ).get_research_session
        self.assertEqual(detail_pb.session.id, "rs-full")
        self.assertEqual(detail_pb.session.opened_holdout_end, DAYS[-1].isoformat())
        self.assertEqual(len(detail_pb.seats), 1)
        self.assertEqual(len(detail_pb.hypotheses), 1)
        self.assertEqual(detail_pb.hypotheses[0].stage, "candidate")
        self.assertEqual(detail_pb.hypotheses[0].plan.development_end, DAYS[21].isoformat())
        self.assertEqual(detail_pb.hypotheses[0].plan.competing_flow_multiple, 2)
        self.assertTrue(detail_pb.hypotheses[0].holdout_run_id.startswith("oos-"))
        self.assertGreater(detail_pb.hypotheses[0].metrics["dsr"], 0.0)
        self.assertGreaterEqual(len(detail_pb.events), 3)

        # Completing a session idles any seats still marked working so stopped topics do not stay active.
        completed = self._call(
            "ledger_update_session_status", {"session_id": "rs-full", "status": "completed"}
        )
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["seats_active"], 0)

        # Verify Terminal session creation (auto-pinning dataset_version) and status updates over RPC
        created_pb = self.runner.run(
            self.service.reply(
                Request(
                    id=12,
                    create_research_session={
                        "title": "UI created session",
                        "goal": "Test auto dataset pinning",
                        "holdout_begin": DAYS[20].isoformat(),
                        "trial_budget": 25,
                    },
                )
            )
        ).create_research_session
        self.assertEqual(created_pb.dataset_version, self.dataset_version)
        self.assertEqual(created_pb.trial_budget, 25)
        self.assertEqual(created_pb.status, "active")

        paused_pb = self.runner.run(
            self.service.reply(
                Request(
                    id=13,
                    update_research_session_status={
                        "session_id": created_pb.id,
                        "status": "paused",
                    },
                )
            )
        ).update_research_session_status
        self.assertEqual(paused_pb.status, "paused")

        # Deleting a session removes it from the ledger while leaving Lab runs intact
        del_reply = self.runner.run(
            self.service.reply(
                Request(id=14, delete_research_session={"session_id": created_pb.id})
            )
        )
        self.assertEqual(del_reply.WhichOneof("result"), "delete_research_session")
        after_del = self.runner.run(
            self.service.reply(Request(id=15, list_research_sessions={"limit": 10}))
        ).list_research_sessions
        self.assertEqual([s.id for s in after_del.sessions], ["rs-full"])

        # Cross-topic Graveyard RPC returns rejected hypotheses with session title & derived count
        self._call(
            "ledger_upsert_hypothesis",
            {
                "session_id": "rs-full",
                "hypothesis_id": "H-dead-1",
                "title": "Naive breakout",
                "thesis": "Enter on 3-bar high breakout.",
                "family": "breakout",
            },
        )
        self._call(
            "ledger_transition_hypothesis",
            {
                "hypothesis_id": "H-dead-1",
                "stage": "rejected",
                "verdict_reason": "Wiped out at 2-tick slippage",
                "failure_tags": ["cost_killed"],
                "seat": "barrier-1",
            },
        )
        self._call(
            "ledger_upsert_hypothesis",
            {
                "session_id": "rs-full",
                "hypothesis_id": "H-child-1",
                "parent_id": "H-dead-1",
                "title": "Filtered breakout",
                "family": "breakout",
            },
        )
        grave_pb = self.runner.run(
            self.service.reply(Request(id=16, list_research_graveyard={"limit": 50}))
        ).list_research_graveyard
        self.assertEqual(len(grave_pb.entries), 1)
        self.assertEqual(grave_pb.entries[0].session_id, "rs-full")
        self.assertEqual(grave_pb.entries[0].session_title, "MA Cross full loop")
        self.assertEqual(grave_pb.entries[0].derived_count, 1)
        self.assertEqual(grave_pb.entries[0].hypothesis.id, "H-dead-1")
        self.assertEqual(list(grave_pb.entries[0].hypothesis.failure_tags), ["cost_killed"])

        # Reject legacy generic coordinator seat role; only the 4 adversarial roles are allowed
        coord_err = self._call_error(
            "ledger_update_seat",
            {
                "session_id": "rs-full",
                "seat": "agent-lead",
                "role": "coordinator",
                "state": "working",
            },
        )
        self.assertIn("invalid seat role", coord_err)

        filtered_grave = self.runner.run(
            self.service.reply(
                Request(id=17, list_research_graveyard={"tag": "overfit_dsr", "limit": 50})
            )
        ).list_research_graveyard
        self.assertEqual(len(filtered_grave.entries), 0)

    def test_short_holdout_stays_spent_after_an_unsuccessful_final_audit(self):
        self._rising_market()
        sid, hid = "rs-short", "H-short"
        start, dev, split, end = [DAYS[i].isoformat() for i in (0, 26, 27, -1)]
        session = dict(
            title="Short holdout", dataset_version=self.dataset_version, holdout_begin=split, trial_budget=6
        )
        plan = dict(first_day=start, development_end=dev, final_day=end, period="day", primary_horizon=1)
        self._call("ledger_create_session", session | {"session_id": sid})
        self._call(
            "ledger_upsert_hypothesis", dict(session_id=sid, hypothesis_id=hid, title="trend", plan=plan)
        )
        base = dict(
            session_id=sid,
            hypothesis_id=hid,
            strategy="ma_cross.MaCross",
            params={"fast": 2, "slow": 4},
            symbols=["SHFE/rb"],
            first_day=start,
            last_day=dev,
        )
        self._call("lab_run_backtest", base | {"id": "short-dev"})
        module = self.repo / "strategies/ma_cross.py"
        original = module.read_bytes()
        module.write_bytes(original + b"\n# Alternative research revision\n")
        # Non-capacity slippage sweeps count as development sweeps and cannot satisfy stress evidence.
        self._call("lab_run_sweep", base | {"id": "wrong-source", "stress_slippage_ticks": [1, 2],
                                            "competing_flow_multiple": 1, "processes": 1})
        self.assertIn("stress sweep", self._call_error(
            "lab_red_team_audit",
            dict(session_id=sid, hypothesis_id=hid, run_id="short-dev", sweep_id="wrong-source"),
        ))
        self.assertIsNone(self.server.ledger.holdout_use(sid))
        module.write_bytes(original)
        self._call("lab_capacity_curve", dict(id="short-stress", run_id="short-dev", session_id=sid,
                                              hypothesis_id=hid, competing_flow_multiples=[1],
                                              slippage_ticks=[1, 2], processes=1))
        result = self._call(
            "lab_red_team_audit",
            dict(session_id=sid, hypothesis_id=hid, run_id="short-dev", sweep_id="short-stress"),
        )
        self.assertFalse(result["passed"])
        self.assertEqual(result["failure_tags"], ["holdout_decay"])
        self.assertEqual(result["checks"][-1]["oos_days"], 3)
        self._call_error("ledger_transition_hypothesis", dict(hypothesis_id=hid, stage="candidate"))
        self.server.ledger.delete_session(sid)
        self.assertIn("holdout", self._call_error("ledger_create_session", session | {"session_id": sid}))
        self._call("ledger_create_session", session | {"session_id": "rs-clone"})
        self.assertIn("previously opened", self._call_error("ledger_upsert_hypothesis",
                      dict(session_id="rs-clone", hypothesis_id="H-clone", title="clone", plan=plan)))
        self.server.session_id = "rs-clone"
        self.assertEqual(len(self._call("ledger_search_graveyard", {"session_id": ""})["matches"]), 0)
        self.assertIn("outside", self._call_error("lab_get_run", {"kind": "run", "id": "short-dev"}))
        self.assertIn("bound", self._call_error("lab_run_backtest", base))

    def test_stopping_runner_waits_for_its_trial_record_and_leaves_other_work_running(self):
        import os
        from asterion.lab_pb2 import Request
        from asterion_lab.__main__ import run as serve
        first, last = DAYS[0].isoformat(), DAYS[-1].isoformat()
        (self.repo / "strategies/slow.py").write_text(
            "from asterion_strategy import Strategy\nimport time\n"
            "class Slow(Strategy):\n    def on_bar(self, ctx, bar): time.sleep(45)\n"
        )
        self._call("ledger_create_session", {"session_id": "managed", "title": "work",
                                            "dataset_version": self.dataset_version})
        self._call("ledger_upsert_hypothesis", {
            "session_id": "managed", "hypothesis_id": "H-slow", "title": "slow",
            "plan": {"first_day": first, "development_end": last, "period": "day", "primary_horizon": 1},
        })

        async def run():
            args = dict(strategy="slow.Slow", first_day=first, last_day=last, symbols=["SHFE/rb"], wait=False)
            await self.server.call_tool("lab_run_backtest", {**args, "id": "independent"})
            await self.server.call_tool("lab_run_backtest", {
                **args, "id": "owned", "session_id": "managed", "hypothesis_id": "H-slow",
            })
            empty = await self.service.reply(Request(reset_research_seats={"cancel_trials": True}))
            self.assertTrue(empty.HasField("error"))
            stopped = await self.client.call(Request(reset_research_seats={
                "session_id": "managed", "reason": "Codex stopped", "cancel_trials": True,
            }))
            self.assertEqual(stopped.reset_research_seats.trials_used, 1)
            self.assertEqual(self.service.runs.get("owned")["state"], "interrupted")
            self.assertEqual(self.service.runs.get("independent")["state"], "running")
            monitor = self.service.recording["independent"]
            await serve(self.service, os.getpid(), [])
            independent = self.service.runs.get("independent")
            self.assertEqual((independent["state"], independent["error"]), ("interrupted", "the lab service stopped"))
            await monitor

        self.runner.run(run())

    def test_seat_recovery_on_restart_reset_rpc_and_stale_expiry(self):
        from asterion.lab_pb2 import Request
        from asterion_lab.ledger import SEAT_STALE_MS

        self._call(
            "ledger_create_session",
            {
                "session_id": "rs-seat-rec",
                "title": "Seat recovery test",
                "dataset_version": self.dataset_version,
            },
        )
        thinker = self._call(
            "ledger_update_seat",
            {
                "session_id": "rs-seat-rec",
                "seat": "thinker",
                "role": "thinker",
                "state": "working",
                "task": "Drafting hypotheses",
            },
        )
        self._call(
            "ledger_update_seat",
            {
                "session_id": "rs-seat-rec",
                "seat": "builder",
                "role": "builder",
                "state": "waiting",
                "task": "Awaiting barrier",
            },
        )

        # Reset with before_ms earlier than seat update leaves fresher seats untouched
        before_old = int(thinker["updated_ms"]) - 10_000
        kept = self.runner.run(
            self.service.reply(
                Request(
                    id=20,
                    reset_research_seats={
                        "session_id": "rs-seat-rec",
                        "before_ms": before_old,
                    },
                )
            )
        ).reset_research_seats
        self.assertEqual(kept.seats_active, 1)

        # Reset with before_ms >= seat update idles all seats and records a deduplicated failure note
        finished_ms = int(thinker["updated_ms"]) + 5_000
        reset_req = {
            "session_id": "rs-seat-rec",
            "seat": "Antigravity",
            "reason": "Antigravity exited unexpectedly: exit 1",
            "before_ms": finished_ms,
        }
        cleared = self.runner.run(
            self.service.reply(Request(id=21, reset_research_seats=reset_req))
        ).reset_research_seats
        self.assertEqual(cleared.seats_active, 0)
        # Re-sending the same finished_ms must not duplicate the failure event
        self.runner.run(self.service.reply(Request(id=22, reset_research_seats=reset_req)))

        detail = self._call("ledger_get_session", {"session_id": "rs-seat-rec"})
        self.assertEqual([s["state"] for s in detail["seats"]], ["idle", "idle"])
        self.assertEqual([s["task"] for s in detail["seats"]], ["", ""])
        fail_events = [ev for ev in detail["events"] if "exited unexpectedly" in ev["summary"]]
        self.assertEqual(len(fail_events), 1)
        self.assertEqual(fail_events[0]["seat"], "Antigravity")

        # Stale external seat expires to idle on read; post_event refreshes liveness
        self._call(
            "ledger_update_seat",
            {
                "session_id": "rs-seat-rec",
                "seat": "thinker",
                "role": "thinker",
                "state": "working",
                "task": "Long external step",
            },
        )
        stale_ts = int(thinker["updated_ms"]) - SEAT_STALE_MS - 60_000
        self.server.ledger.db.execute(
            "update seats set updated_ms = ? where session_id = ? and seat = 'thinker'",
            (stale_ts, "rs-seat-rec"),
        )
        expired = self._call("ledger_get_session", {"session_id": "rs-seat-rec"})
        self.assertEqual(expired["session"]["seats_active"], 0)
        thinker_row = next(s for s in expired["seats"] if s["seat"] == "thinker")
        self.assertEqual(thinker_row["state"], "idle")
        self.assertEqual(thinker_row["task"], "")

        # A real event posted by the seat refreshes updated_ms and keeps it active
        self._call(
            "ledger_post_event",
            {
                "session_id": "rs-seat-rec",
                "seat": "thinker",
                "summary": "Still working on factor synthesis",
            },
        )
        refreshed = self._call("ledger_get_session", {"session_id": "rs-seat-rec"})
        self.assertEqual(refreshed["session"]["seats_active"], 1)
        session_updated_before_restart = refreshed["session"]["updated_ms"]

        # Starting a fresh Lab Service (simulating Terminal/Lab restart) resets leftover seats
        restarted = Service("lab", self.lab_dir, ProcessLog("ledger_restart", self.lab_home))
        try:
            restarted.initialized = True
            after_restart = self.runner.run(
                restarted.reply(
                    Request(id=23, get_research_session={"session_id": "rs-seat-rec", "event_limit": 20})
                )
            ).get_research_session
            self.assertEqual(after_restart.session.seats_active, 0)
            self.assertEqual(after_restart.session.updated_ms, session_updated_before_restart)
            self.assertTrue(all(s.state == "idle" and s.task == "" for s in after_restart.seats))
        finally:
            if restarted._ledger is not None:
                restarted._ledger.close()
            restarted.reads.shutdown(wait=True)

    def test_hardening_guards_dsr_concurrency_capacity_cancel_blowup_and_outdated_ledger(self):
        import concurrent.futures
        import sqlite3
        from unittest.mock import AsyncMock, patch
        from asterion.lab_pb2 import Request
        from asterion_lab.ledger import OutdatedResearchLedger, ResearchLedger
        from asterion_lab.service import Service
        from asterion_lab.log import ProcessLog

        # 1. MCP annotations mark destructive tools and null/numeric capacity inputs are normalized.
        tools = {t["name"]: t["annotations"] for t in self.server.all_tools()}
        self.assertTrue(tools["lab_save_source"]["destructiveHint"])
        self.assertTrue(tools["lab_red_team_audit"]["destructiveHint"])

        sid, hid = "rs-hard", "H-hard"
        plan = {
            "first_day": DAYS[0].isoformat(),
            "development_end": DAYS[21].isoformat(),
            "final_day": DAYS[29].isoformat(),
            "period": "day",
            "primary_horizon": 5,
            "competing_flow_multiple": 1,
        }
        self._call("ledger_create_session", {
            "session_id": sid, "title": "hardening", "dataset_version": self.dataset_version,
            "holdout_begin": DAYS[22].isoformat(), "trial_budget": 30,
        })
        self._call("ledger_upsert_hypothesis", {"session_id": sid, "hypothesis_id": hid, "title": "h", "plan": plan})

        # 2. Unfrozen lab_run_sweep(stress_slippage_ticks=...) charges full cost and counts in DSR/PBO.
        bt_args = {
            "id": "bt-hard", "strategy": "ma_cross.MaCross", "params": {"fast": 2, "slow": 4, "lots": 1},
            "symbols": ["SHFE/rb"], "first_day": DAYS[0].isoformat(), "last_day": DAYS[21].isoformat(),
            "slippage_ticks": 1, "competing_flow_multiple": None, "session_id": sid, "hypothesis_id": hid,
        }
        self.assertEqual(self._call("lab_run_backtest", bt_args)["state"], "succeeded")
        self._call("lab_run_sweep", {
            "id": "sw-unfrozen", "strategy": "ma_cross.MaCross", "params": {"fast": 2, "slow": 4, "lots": 1},
            "symbols": ["SHFE/rb"], "first_day": DAYS[0].isoformat(), "last_day": DAYS[21].isoformat(),
            "stress_slippage_ticks": [0, 1], "processes": 1, "session_id": sid, "hypothesis_id": hid,
        })
        trials = {t["id"]: t for t in self.server.ledger.trials(sid)}
        self.assertEqual((trials["sw-unfrozen"]["kind"], trials["sw-unfrozen"]["cost"]), ("sweep", 2))
        self.assertEqual(self.server.ledger.get_session_summary(sid)["trials_used"], 3)

        # Capacity curve accepts explicit null optional fields and numeric deposits.
        cap = self._call("lab_capacity_curve", {
            "id": "cap-hard", "run_id": "bt-hard", "deposits": [50000],
            "competing_flow_multiples": [1], "slippage_ticks": [0, 2],
            "processes": None, "session_id": sid, "hypothesis_id": hid,
        })
        self.assertEqual(len(cap["runs"]), 6)
        audit = self._call("lab_red_team_audit", {
            "session_id": sid, "hypothesis_id": hid, "run_id": "bt-hard", "sweep_id": "cap-hard",
        })
        # attempts must include both bt-hard (1) and sw-unfrozen (2).
        dsr_check = next(c for c in audit["checks"] if c["name"] == "deflated_sharpe_ratio")
        self.assertEqual(dsr_check["attempts"], 3)
        self.assertTrue(any(ev["seat"] == "redteam" for ev in self.server.ledger.get_session(sid)["events"]))

        # 3. Concurrent ResearchLedger transactions across threads do not collide.
        self._call("ledger_create_session", {
            "session_id": "rs-conc", "title": "conc", "dataset_version": self.dataset_version,
        })
        def worker(i):
            self.server.ledger.update_seat(
                session_id="rs-conc", seat=f"s-{i % 2}", role="thinker", state="working", task=f"t-{i}"
            )
            self.server.ledger.interrupt_seats("rs-conc", seat="lab-checker", reason="")
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(worker, range(24)))

        # 4. reset_research_seats(cancel_trials=True) cancels active 'capacity' sweeps.
        sid_cap = "rs-cap-cancel"
        self._call("ledger_create_session", {
            "session_id": sid_cap, "title": "cap-cancel", "dataset_version": self.dataset_version,
        })
        self._call("ledger_upsert_hypothesis", {
            "session_id": sid_cap, "hypothesis_id": "H-cap-c", "title": "h",
            "plan": {"first_day": DAYS[0].isoformat(), "development_end": DAYS[21].isoformat(),
                     "final_day": "", "period": "day", "primary_horizon": 5},
        })
        self._call("lab_run_backtest", {
            "id": "bt-cap-c", "strategy": "ma_cross.MaCross", "params": {"fast": 2, "slow": 4, "lots": 1},
            "symbols": ["SHFE/rb"], "first_day": DAYS[0].isoformat(), "last_day": DAYS[21].isoformat(),
            "session_id": sid_cap, "hypothesis_id": "H-cap-c",
        })
        async def cancel_capacity():
            with patch.object(self.service, "start_waiting", new_callable=AsyncMock):
                start = await self.service.reply(Request(id=1, start_sweep={
                    "id": "cap-queued", "slippage_ticks": [1],
                    "capacity_curve": {
                        "run_id": "bt-cap-c",
                        "research": {"session_id": sid_cap, "hypothesis_id": "H-cap-c"},
                    },
                }))
                self.assertFalse(start.HasField("error"), start.error.message)
                self.assertEqual(self.service.activity["cap-queued"]["kind"], "capacity")
            reset = await self.service.reply(Request(id=2, reset_research_seats={
                "session_id": sid_cap, "cancel_trials": True,
            }))
            self.assertFalse(reset.HasField("error"), reset.error.message)
            self.assertNotIn("cap-queued", self.service.activity)
            self.assertFalse(any(item[0] == "cap-queued" for item in self.service.waiting))
        self.runner.run(cancel_capacity())

        # 5. Blown-up development run (non-positive equity) does not crash red_team_audit.
        (self.repo / "strategies/blowup.py").write_text(
            "from asterion_strategy import Strategy\n"
            "class Blowup(Strategy):\n"
            "    def ready(self, ctx): return True\n"
            "    def on_bar(self, ctx, bar): ctx.target(bar.symbol, -200)\n"
        )
        sid_bu = "rs-blowup"
        self._call("ledger_create_session", {
            "session_id": sid_bu, "title": "bu", "dataset_version": self.dataset_version,
            "holdout_begin": DAYS[22].isoformat(),
        })
        self._call("ledger_upsert_hypothesis", {
            "session_id": sid_bu, "hypothesis_id": "H-bu", "title": "bu", "plan": plan,
        })
        self._call("lab_run_backtest", {
            "id": "bt-bu-bad", "strategy": "blowup.Blowup", "symbols": ["SHFE/rb"],
            "deposit": "5000", "max_order_lots": "500", "max_contract_lots": "500", "max_gross_lots": "500",
            "first_day": DAYS[0].isoformat(), "last_day": DAYS[21].isoformat(),
            "session_id": sid_bu, "hypothesis_id": "H-bu",
        })
        self._call("lab_run_backtest", {
            "id": "bt-bu-ok", "strategy": "ma_cross.MaCross", "params": {"fast": 2, "slow": 4, "lots": 1},
            "symbols": ["SHFE/rb"], "first_day": DAYS[0].isoformat(), "last_day": DAYS[21].isoformat(),
            "session_id": sid_bu, "hypothesis_id": "H-bu",
        })
        self._call("lab_capacity_curve", {
            "id": "cap-bu", "run_id": "bt-bu-ok", "competing_flow_multiples": [1],
            "slippage_ticks": [0, 2], "processes": 1, "session_id": sid_bu, "hypothesis_id": "H-bu",
        })
        bu_audit = self._call("lab_red_team_audit", {
            "session_id": sid_bu, "hypothesis_id": "H-bu", "run_id": "bt-bu-ok", "sweep_id": "cap-bu",
        })
        self.assertIn("checks", bu_audit)

        # 6. Outdated schema in non-trials tables raises OutdatedResearchLedger and standalone delete still works.
        outdated_dir = self.root / "outdated-lab"
        outdated_dir.mkdir()
        conn = sqlite3.connect(outdated_dir / "research_ledger.sqlite")
        conn.execute("create table holdout_uses (session_id text primary key)")
        conn.commit()
        conn.close()
        with self.assertRaises(OutdatedResearchLedger):
            ResearchLedger(outdated_dir)

        from asterion_lab.repository import Revision
        from asterion_lab.runs import Plan

        svc = Service("lab", outdated_dir, ProcessLog("outdated_del", self.lab_home))
        try:
            svc.initialized = True
            svc.runs.start("solo-del", Plan(
                repository=str(self.repo), strategy="ma_cross.MaCross",
                revision=Revision("", False), params={}, dataset_version=self.dataset_version,
                symbols=("SHFE/rb",), begin_day=DAYS[0].isoformat(), end_day=DAYS[5].isoformat(),
                costs={}, risk={}, statistics={},
            ))
            svc.runs.end("solo-del", "failed", "stop")
            reply = self.runner.run(svc.reply(Request(id=3, delete_run={"id": "solo-del"})))
            self.assertFalse(reply.HasField("error"), reply.error.message)
            self.assertIsNone(svc.runs.get("solo-del"))
            fac_path = outdated_dir / "factors" / "fac-outdated.binpb"
            fac_path.parent.mkdir(parents=True, exist_ok=True)
            fac_path.write_bytes(b"")
            fac_reply = self.runner.run(svc.reply(Request(id=4, delete_factor_result={"id": "fac-outdated"})))
            self.assertFalse(fac_reply.HasField("error"), fac_reply.error.message)
            self.assertFalse(fac_path.exists())
        finally:
            svc.reads.shutdown(wait=True)


if __name__ == "__main__":
    unittest.main()
