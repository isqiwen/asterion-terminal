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
        self.service = Service("lab", self.lab_dir, ProcessLog("ledger_test", self.lab_home))
        self.service.initialized = True
        self.client = LabClient(self.root, repository=self.repo, service=self.service)
        self.server = LabMCPServer(self.client)
        self.dataset_version = self._call("lab_dataset_info")["dataset_version"]

    def tearDown(self):
        self.server.close()
        self.service.reads.shutdown(wait=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _raw_call(self, name: str, arguments: dict | None = None) -> dict:
        reply = asyncio.run(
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
                "session_id": "rs-guard",
            },
        )
        self.assertIn("holdout boundary violation", err)
        self.assertEqual(self._call("ledger_get_session", {"session_id": "rs-guard"})["session"]["trials_used"], 0)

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
                    "session_id": "rs-guard",
                },
            )
            self.assertEqual(bt["state"], "succeeded")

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
                "session_id": "rs-guard",
            },
        )
        self.assertIn("trial budget exhausted", err)

        # Final Red-Team holdout run with allow_holdout=True is explicitly allowed
        final_bt = self._call(
            "lab_run_backtest",
            {
                "id": "bt-oos-final",
                "strategy": "ma_cross.MaCross",
                "params": {"fast": 2, "slow": 5, "lots": 1},
                "symbols": ["SHFE/rb"],
                "first_day": DAYS[0].isoformat(),
                "last_day": DAYS[-1].isoformat(),
                "session_id": "rs-guard",
                "allow_holdout": True,
            },
        )
        self.assertEqual(final_bt["state"], "succeeded")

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
                "session_id": "rs-bar",
            },
        )
        self.assertEqual(fac["state"], "succeeded")
        dup_check = self._call(
            "lab_barrier_check",
            {
                "session_id": "rs-bar",
                "factor_id": "fac-dup-1",
                "max_corr": 0.75,
            },
        )
        self.assertFalse(dup_check["passed"], dup_check)
        self.assertIn("redundant_factor", dup_check["failure_tags"])

    def test_red_team_audit_unlocks_candidate_and_tracks_seats(self):
        self._call(
            "ledger_create_session",
            {
                "session_id": "rs-full",
                "title": "MA Cross full loop",
                "dataset_version": self.dataset_version,
                "trial_budget": 10,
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
        self._call(
            "ledger_upsert_hypothesis",
            {
                "session_id": "rs-full",
                "hypothesis_id": "H-ma-1",
                "title": "Short-window trend on rb",
                "family": "trend",
                "module_ref": "strategies/ma_cross.py",
            },
        )
        bt = self._call(
            "lab_run_backtest",
            {
                "id": "bt-rt-1",
                "strategy": "ma_cross.MaCross",
                "params": {"fast": 2, "slow": 4, "lots": 1},
                "symbols": ["SHFE/rb"],
                "first_day": DAYS[0].isoformat(),
                "last_day": DAYS[-1].isoformat(),
                "slippage_ticks": 1,
                "session_id": "rs-full",
                "hypothesis_id": "H-ma-1",
                "seat": "builder-1",
            },
        )
        self.assertEqual(bt["state"], "succeeded")

        sw = self._call(
            "lab_run_sweep",
            {
                "id": "sw-rt-slip",
                "strategy": "ma_cross.MaCross",
                "params": {"fast": 2, "slow": 4, "lots": 1},
                "symbols": ["SHFE/rb"],
                "first_day": DAYS[0].isoformat(),
                "last_day": DAYS[-1].isoformat(),
                "stress_slippage_ticks": [0, 2],
                "processes": 1,
                "session_id": "rs-full",
                "hypothesis_id": "H-ma-1",
                "seat": "redteam-1",
            },
        )
        self.assertFalse(sw["active"])

        # Strict threshold audit should pass on the rising fixture trend (or adjust min_dsr=0.50 for 29-day fixture)
        audit = self._call(
            "lab_red_team_audit",
            {
                "session_id": "rs-full",
                "hypothesis_id": "H-ma-1",
                "run_id": "bt-rt-1",
                "sweep_id": "sw-rt-slip",
                "min_dsr": 0.50,
                "min_breakeven_slippage_ticks": 2,
                "max_cap_hit_rate": 1.0,
            },
        )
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
        self.assertEqual(len(run_events), 2)
        self.assertTrue(all(ev["accepted"] is None for ev in run_events))
        self.assertEqual(detail["seats"][0]["seat"], "builder-1")

        # Verify read-only Lab Protobuf RPCs used by Terminal AutoResearch view
        from asterion.lab_pb2 import Request

        listed_pb = asyncio.run(
            self.service.reply(Request(id=10, list_research_sessions={"limit": 10}))
        ).list_research_sessions
        self.assertEqual(len(listed_pb.sessions), 1)
        self.assertEqual(listed_pb.sessions[0].id, "rs-full")
        self.assertEqual(listed_pb.sessions[0].stage_counts["candidate"], 1)

        detail_pb = asyncio.run(
            self.service.reply(
                Request(id=11, get_research_session={"session_id": "rs-full", "event_limit": 20})
            )
        ).get_research_session
        self.assertEqual(detail_pb.session.id, "rs-full")
        self.assertEqual(len(detail_pb.seats), 1)
        self.assertEqual(len(detail_pb.hypotheses), 1)
        self.assertEqual(detail_pb.hypotheses[0].stage, "candidate")
        self.assertGreater(detail_pb.hypotheses[0].metrics["dsr"], 0.0)
        self.assertGreaterEqual(len(detail_pb.events), 3)

        # Completing a session idles any seats still marked working so stopped topics do not stay active.
        completed = self._call(
            "ledger_update_session_status", {"session_id": "rs-full", "status": "completed"}
        )
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["seats_active"], 0)

        # Verify Terminal session creation (auto-pinning dataset_version) and status updates over RPC
        created_pb = asyncio.run(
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

        paused_pb = asyncio.run(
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
        del_reply = asyncio.run(
            self.service.reply(
                Request(id=14, delete_research_session={"session_id": created_pb.id})
            )
        )
        self.assertEqual(del_reply.WhichOneof("result"), "delete_research_session")
        after_del = asyncio.run(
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
        grave_pb = asyncio.run(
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

        filtered_grave = asyncio.run(
            self.service.reply(
                Request(id=17, list_research_graveyard={"tag": "overfit_dsr", "limit": 50})
            )
        ).list_research_graveyard
        self.assertEqual(len(filtered_grave.entries), 0)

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
        kept = asyncio.run(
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
        cleared = asyncio.run(
            self.service.reply(Request(id=21, reset_research_seats=reset_req))
        ).reset_research_seats
        self.assertEqual(cleared.seats_active, 0)
        # Re-sending the same finished_ms must not duplicate the failure event
        asyncio.run(self.service.reply(Request(id=22, reset_research_seats=reset_req)))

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
            after_restart = asyncio.run(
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


if __name__ == "__main__":
    unittest.main()
