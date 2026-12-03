"""Persistent research ledger for AI-assisted quantitative research.

Stores sessions, hypotheses (with lineage, stage funnel, and Graveyard
rejection records), Hub/Checker events, and live agent seat status in
`<lab_data>/research_ledger.sqlite` (SQLite WAL).

Enforces three anti-overfitting guardrails in code:
1. Session-wide trial budget charged at development admission.
2. Sealed holdout boundary (`holdout_begin`) blocked during exploration.
3. Graveyard discipline (rejections require reason + failure tags; promoting
   to `candidate` requires a recorded passing Red-Team audit verdict).
"""
from datetime import date
import functools
import json
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid

STAGES = ("proposed", "screening", "building", "red_team", "candidate", "rejected")
SESSION_STATUSES = ("active", "paused", "completed")
SEAT_ROLES = ("thinker", "barrier", "builder", "red_team")
SEAT_STATES = ("idle", "working", "waiting", "blocked")
EVENT_KINDS = ("hub", "checker", "verdict", "note")
# Non-idle seats without any seat/event activity past this window are treated as idle so
# crashed external MCP clients cannot leave topics permanently showing live activity.
SEAT_STALE_MS = 30 * 60 * 1000

IDENTITY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
ISO_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _gen_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _validate_id(value: str, label: str) -> str:
    text = str(value).strip()
    if not IDENTITY.match(text):
        raise ValueError(f"invalid {label}: {value!r}")
    return text


def _validate_day(value: str, label: str) -> str:
    text = str(value or "").strip()
    if text and not ISO_DAY.match(text):
        raise ValueError(f"invalid {label} (expected YYYY-MM-DD): {value!r}")
    if text:
        date.fromisoformat(text)
    return text


def _json_loads(raw: str, default):
    if not raw:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


class OutdatedResearchLedger(RuntimeError):
    pass


_REQUIRED_SCHEMA = {
    "sessions": {
        "id", "title", "goal", "dataset_version", "holdout_begin", "trial_budget",
        "trials_used", "status", "created_ms", "updated_ms",
    },
    "hypotheses": {
        "id", "session_id", "parent_id", "title", "thesis", "family", "stage",
        "verdict_reason", "failure_tags", "module_ref", "factor_id", "run_id",
        "sweep_id", "metrics", "created_ms", "updated_ms",
    },
    "research_plans": {
        "hypothesis_id", "first_day", "development_end", "final_day", "period", "primary_horizon",
    },
    "research_crowding": {"hypothesis_id", "multiple"},
    "research_trials": {"id", "hypothesis_id", "kind", "cost", "state"},
    "holdout_uses": {
        "session_id", "dataset_version", "first_day", "last_day", "hypothesis_id",
        "run_id", "started_ns", "sweep_id", "replay_id", "result",
    },
    "events": {
        "id", "session_id", "hypothesis_id", "seat", "kind", "summary", "detail",
        "run_id", "factor_id", "sweep_id", "accepted", "time_ms",
    },
    "seats": {"session_id", "seat", "role", "state", "hypothesis_id", "task", "updated_ms"},
}


def _locked(fn):
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return wrapper


class ResearchLedger:
    """SQLite WAL ledger shared between Lab's read RPCs and external MCP clients."""

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "research_ledger.sqlite"
        self._lock = threading.RLock()
        # Shared cached statements can lose rows during concurrent reads (CPython #118172).
        self.db = sqlite3.connect(
            self.path,
            check_same_thread=False,
            isolation_level=None,
            cached_statements=0,
        )
        self.db.row_factory = sqlite3.Row
        try:
            for table, required in _REQUIRED_SCHEMA.items():
                columns = {r["name"] for r in self.db.execute(f"pragma table_info({table})")}
                if columns and not required <= columns:
                    raise OutdatedResearchLedger(f"research ledger schema is outdated: {self.path}")
            self.db.executescript(
                """
                pragma journal_mode = wal;
                pragma synchronous = full;
                pragma foreign_keys = on;
                pragma busy_timeout = 5000;

                create table if not exists sessions (
                    id text primary key,
                    title text not null,
                    goal text not null default '',
                    dataset_version text not null,
                    holdout_begin text not null default '',
                    trial_budget integer not null default 50,
                    trials_used integer not null default 0,
                    status text not null default 'active',
                    created_ms integer not null,
                    updated_ms integer not null
                );

                create table if not exists hypotheses (
                    id text primary key,
                    session_id text not null references sessions(id) on delete cascade,
                    parent_id text not null default '',
                    title text not null,
                    thesis text not null default '',
                    family text not null default '',
                    stage text not null default 'proposed',
                    verdict_reason text not null default '',
                    failure_tags text not null default '[]',
                    module_ref text not null default '',
                    factor_id text not null default '',
                    run_id text not null default '',
                    sweep_id text not null default '',
                    metrics text not null default '{}',
                    created_ms integer not null,
                    updated_ms integer not null
                );

                create table if not exists research_plans (
                    hypothesis_id text primary key references hypotheses(id) on delete cascade,
                    first_day text not null, development_end text not null, final_day text not null,
                    period text not null, primary_horizon integer not null
                );
                create table if not exists research_crowding (
                    hypothesis_id text primary key references research_plans(hypothesis_id) on delete cascade,
                    multiple integer not null
                );
                create table if not exists research_trials (
                    id text primary key, hypothesis_id text not null references hypotheses(id) on delete cascade,
                    kind text not null, cost integer not null, state text not null default 'pending'
                );
                create table if not exists holdout_uses (
                    session_id text primary key, dataset_version text not null, first_day text not null,
                    last_day text not null, hypothesis_id text not null, run_id text not null,
                    started_ns integer not null, sweep_id text not null, replay_id text not null unique,
                    result text
                );

                create view if not exists research_stages as
                    select h.id, h.session_id,
                           case when h.stage = 'candidate' and a.session_id is null then 'red_team' else h.stage end as stage
                    from hypotheses h left join holdout_uses a on h.session_id = a.session_id and h.id = a.hypothesis_id
                        and h.run_id = a.run_id and h.sweep_id = a.sweep_id and json_extract(a.result, '$.passed') = 1;

                create table if not exists events (
                    id integer primary key autoincrement,
                    session_id text not null references sessions(id) on delete cascade,
                    hypothesis_id text not null default '',
                    seat text not null,
                    kind text not null,
                    summary text not null,
                    detail text not null default '{}',
                    run_id text not null default '',
                    factor_id text not null default '',
                    sweep_id text not null default '',
                    accepted integer,
                    time_ms integer not null
                );

                create table if not exists seats (
                    session_id text not null references sessions(id) on delete cascade,
                    seat text not null,
                    role text not null,
                    state text not null,
                    hypothesis_id text not null default '',
                    task text not null default '',
                    updated_ms integer not null,
                    primary key (session_id, seat)
                );

                create index if not exists hypotheses_session_stage
                    on hypotheses(session_id, stage, updated_ms desc);
                create index if not exists events_session_time
                    on events(session_id, id desc);
                """
            )
        except BaseException:
            self.db.close()
            raise

    @_locked
    def close(self):
        self.db.close()

    # ── Sessions ─────────────────────────────────────────────────────────────

    @_locked
    def create_session(
        self,
        *,
        title: str,
        dataset_version: str,
        goal: str = "",
        holdout_begin: str = "",
        trial_budget: int = 50,
        session_id: str | None = None,
    ) -> dict:
        sid = _validate_id(session_id or _gen_id("rs"), "session_id")
        clean_title = str(title).strip()
        if not clean_title:
            raise ValueError("session title is required")
        clean_version = str(dataset_version).strip()
        if not clean_version:
            raise ValueError("dataset_version is required to pin research data")
        holdout = _validate_day(holdout_begin, "holdout_begin")
        budget = int(trial_budget)
        if budget < 1:
            raise ValueError("trial_budget must be >= 1")
        now = _now_ms()
        with self.db:
            self.db.execute("begin immediate")
            if self.holdout_use(sid):
                raise ValueError(f"session id {sid} already has an opened holdout record")
            self.db.execute(
                """
                insert into sessions
                    (id, title, goal, dataset_version, holdout_begin, trial_budget,
                     trials_used, status, created_ms, updated_ms)
                values (?, ?, ?, ?, ?, ?, 0, 'active', ?, ?)
                """,
                (sid, clean_title, str(goal or "").strip(), clean_version, holdout, budget, now, now),
            )
        return self.get_session_summary(sid)

    @_locked
    def update_session_status(self, session_id: str, status: str) -> dict:
        if status not in SESSION_STATUSES:
            raise ValueError(f"invalid status: {status!r}; expected one of {SESSION_STATUSES}")
        now = _now_ms()
        with self.db:
            self.db.execute("begin immediate")
            cur = self.db.execute(
                "update sessions set status = ?, updated_ms = ? where id = ?",
                (status, now, session_id),
            )
            if cur.rowcount == 0:
                raise KeyError(f"session not found: {session_id}")
            if status in ("paused", "completed"):
                self.db.execute(
                    "update seats set state = 'idle', hypothesis_id = '', task = '', updated_ms = ? "
                    "where session_id = ? and state != 'idle'",
                    (now, session_id),
                )
        return self.get_session_summary(session_id)

    @_locked
    def interrupt_seats(
        self,
        session_id: str | None = None,
        *,
        seat: str = "lab-checker",
        reason: str = "",
        before_ms: int = 0,
    ) -> int | dict:
        """Reset non-idle seats left behind when Lab or a Terminal-managed runner stops."""
        now = _now_ms()
        with self.db:
            self.db.execute("begin immediate")
            if session_id is None:
                cur = self.db.execute(
                    "update seats set state = 'idle', hypothesis_id = '', task = '', updated_ms = ? "
                    "where state != 'idle'",
                    (now,),
                )
                return int(cur.rowcount)
            if self.db.execute("select 1 from sessions where id = ?", (session_id,)).fetchone() is None:
                raise KeyError(f"session not found: {session_id}")
            if before_ms > 0:
                self.db.execute(
                    "update seats set state = 'idle', hypothesis_id = '', task = '', updated_ms = ? "
                    "where session_id = ? and state != 'idle' and updated_ms <= ?",
                    (now, session_id, int(before_ms)),
                )
            else:
                self.db.execute(
                    "update seats set state = 'idle', hypothesis_id = '', task = '', updated_ms = ? "
                    "where session_id = ? and state != 'idle'",
                    (now, session_id),
                )
            clean_reason = str(reason or "").strip()
            if clean_reason:
                detail = (
                    json.dumps({"runner_finished_ms": int(before_ms)}, ensure_ascii=False)
                    if before_ms > 0
                    else "{}"
                )
                duplicate = (
                    before_ms > 0
                    and self.db.execute(
                        "select 1 from events where session_id = ? and kind = 'hub' and detail = ? limit 1",
                        (session_id, detail),
                    ).fetchone()
                    is not None
                )
                if not duplicate:
                    self.db.execute(
                        """
                        insert into events
                            (session_id, hypothesis_id, seat, kind, summary, detail,
                             run_id, factor_id, sweep_id, accepted, time_ms)
                        values (?, '', ?, 'hub', ?, ?, '', '', '', null, ?)
                        """,
                        (
                            session_id,
                            str(seat or "lab-checker").strip() or "lab-checker",
                            clean_reason,
                            detail,
                            now,
                        ),
                    )
                    self.db.execute(
                        "update sessions set updated_ms = ? where id = ?", (now, session_id)
                    )
        return self.get_session_summary(session_id)

    @_locked
    def delete_session(self, session_id: str) -> None:
        """Delete a session and its hypotheses, events, and seats from the ledger."""
        with self.db:
            self.db.execute("begin immediate")
            cur = self.db.execute("delete from sessions where id = ?", (session_id,))
            if cur.rowcount == 0:
                raise KeyError(f"session not found: {session_id}")

    @_locked
    def get_session_summary(self, session_id: str) -> dict:
        row = self.db.execute("select * from sessions where id = ?", (session_id,)).fetchone()
        if row is None:
            raise KeyError(f"session not found: {session_id}")
        return self._format_session_summary(row)

    @_locked
    def list_sessions(self, *, limit: int = 50) -> list[dict]:
        rows = self.db.execute(
            "select * from sessions order by updated_ms desc, created_ms desc limit ?",
            (max(1, int(limit)),),
        ).fetchall()
        return [self._format_session_summary(row) for row in rows]

    @_locked
    def get_session(self, session_id: str, *, event_limit: int = 100) -> dict:
        summary = self.get_session_summary(session_id)
        hyp_rows = self.db.execute(
            "select * from hypotheses where session_id = ? order by updated_ms desc, id desc",
            (session_id,),
        ).fetchall()
        seat_rows = self.db.execute(
            "select * from seats where session_id = ? and role in ('thinker', 'barrier', 'builder', 'red_team') "
            "order by role, seat",
            (session_id,),
        ).fetchall()
        event_rows = self.db.execute(
            "select * from events where session_id = ? order by id desc limit ?",
            (session_id, max(1, int(event_limit))),
        ).fetchall()
        cutoff = _now_ms() - SEAT_STALE_MS
        return {
            "session": summary,
            "seats": [self._format_seat(r, cutoff=cutoff) for r in seat_rows],
            "hypotheses": [self._format_hypothesis(r) for r in hyp_rows],
            "events": [self._format_event(r) for r in event_rows],
        }

    # ── Guardrails ───────────────────────────────────────────────────────────

    @_locked
    def study_plan(self, hypothesis_id):
        row = self.db.execute(
            "select p.*, coalesce(c.multiple, 1) as competing_flow_multiple from research_plans p "
            "left join research_crowding c using(hypothesis_id) where p.hypothesis_id = ?", (hypothesis_id,)
        ).fetchone()
        return dict(row) if row else None

    @_locked
    def trials(self, session_id):
        rows = self.db.execute(
            "select t.* from research_trials t join hypotheses h on h.id = t.hypothesis_id "
            "where h.session_id = ? order by t.id",
            (session_id,),
        )
        return [dict(row) for row in rows]

    @_locked
    def pending_submissions(self):
        return self.db.execute(
            "select t.*, h.session_id from research_trials t join hypotheses h "
            "on h.id = t.hypothesis_id where t.state = 'pending'"
        ).fetchall()

    @_locked
    def reserve_trial(
        self, session_id, hypothesis_id, identity, kind, cost, first, last, period, horizons=()
    ):
        with self.db:
            self.db.execute("begin immediate")
            session = self.get_session_summary(session_id)
            if session["status"] != "active":
                raise ValueError("research session is not active")
            if not first or not last or (session["holdout_begin"] and last >= session["holdout_begin"]):
                raise ValueError(
                    "holdout boundary violation: explicit development dates must precede holdout_begin"
                )
            hyp = self.get_hypothesis(hypothesis_id)
            if hyp["session_id"] != session_id:
                raise ValueError("hypothesis belongs to another session")
            if hyp["stage"] == "rejected":
                raise ValueError("register a new hypothesis to revisit a rejection")
            plan = hyp["plan"]
            if not plan or (first, last, period) != (
                plan["first_day"],
                plan["development_end"],
                plan["period"],
            ):
                raise ValueError("trial must use the preregistered development dates and bar period")
            if horizons and horizons[0] != plan["primary_horizon"]:
                raise ValueError("the first factor horizon must be the preregistered primary horizon")
            if self.holdout_use(session_id):
                raise ValueError("development is closed after opening the holdout")
            if self.db.execute(
                "select 1 from holdout_uses where dataset_version = ? and first_day <= ? and last_day >= ?",
                (session["dataset_version"], last, first),
            ).fetchone():
                raise ValueError("development overlaps an opened holdout on this dataset")
            if session["trials_used"] + cost > session["trial_budget"]:
                raise ValueError(
                    f"trial budget exhausted: {session['trials_used']} + {cost} > {session['trial_budget']}"
                )
            if self.db.execute("select 1 from research_trials where id = ?", (identity,)).fetchone():
                raise ValueError(f"trial id is already reserved: {identity}")
            self.db.execute(
                "insert into research_trials values (?, ?, ?, ?, 'pending')",
                (identity, hypothesis_id, kind, cost),
            )
            self.db.execute(
                "update sessions set trials_used = trials_used + ?, updated_ms = ? where id = ?",
                (cost, _now_ms(), session_id),
            )
        return session["dataset_version"]

    @_locked
    def resolve_submission(self, session_id, hypothesis_id, identity, kind, cost, accepted):
        with self.db:
            self.db.execute("begin immediate")
            if accepted:
                self.db.execute("update research_trials set state = 'admitted' where id = ?", (identity,))
                column = {"factor": "factor_id", "run": "run_id", "sweep": "sweep_id", "stress": "sweep_id"}[
                    kind
                ]
                self.db.execute(
                    f"update hypotheses set {column} = ?, updated_ms = ? where id = ?",
                    (identity, _now_ms(), hypothesis_id),
                )
            else:
                self.db.execute("delete from research_trials where id = ?", (identity,))
                self.db.execute(
                    "update sessions set trials_used = trials_used - ? where id = ?", (cost, session_id)
                )

    @_locked
    def discard_evidence(self, identities, kind):
        with self.db:
            self.db.execute("begin immediate")
            targets = json.dumps(identities)
            kinds = ("sweep", "stress") if kind == "sweep" else (kind, kind)
            self.db.execute(
                "update research_trials set state = 'deleted' where id in (select value from json_each(?)) "
                "and kind in (?, ?)",
                (targets, *kinds),
            )
            column = {"run": "run_id", "sweep": "sweep_id", "factor": "factor_id"}[kind]
            self.db.execute(
                f"update hypotheses set {column} = '' where {column} in (select value from json_each(?))",
                (targets,),
            )
            if kind == "run":
                self.db.execute(
                    "update hypotheses set run_id = '' where id in "
                    "(select hypothesis_id from holdout_uses where replay_id in (select value from json_each(?)))",
                    (targets,),
                )

    @_locked
    def holdout_use(self, session_id):
        row = self.db.execute("select * from holdout_uses where session_id = ?", (session_id,)).fetchone()
        return dict(row) if row else None

    @_locked
    def check_unused_holdout(self, version, first, last):
        if self.db.execute("select 1 from holdout_uses where dataset_version = ? and first_day <= ? and last_day >= ?",
                           (version, last, first)).fetchone():
            raise ValueError("this dataset interval overlaps a previously opened holdout")

    @_locked
    def authorized_replay(self, identity):
        row = self.db.execute("select * from holdout_uses where replay_id = ?", (identity,)).fetchone()
        if not row:
            raise ValueError("no holdout admission for this replay")
        return dict(row)

    @_locked
    def open_holdout(self, session, hyp, run_id, started_ns, sweep_id, trials):
        with self.db:
            self.db.execute("begin immediate")
            sid, hid = session["id"], hyp["id"]
            used = self.holdout_use(sid)
            if used:
                if (used["hypothesis_id"], used["run_id"], used["started_ns"], used["sweep_id"]) != (
                    hid,
                    run_id,
                    started_ns,
                    sweep_id,
                ):
                    raise ValueError("holdout was opened for a different candidate")
                return used
            if (
                self.get_session_summary(sid)["status"] != "active"
                or self.trials(sid) != trials
                or self.get_hypothesis(hid)["stage"] == "rejected"
            ):
                raise ValueError("development changed during audit; repeat the development checks")
            begin, end = session["holdout_begin"], hyp["plan"]["final_day"]
            self.check_unused_holdout(session["dataset_version"], begin, end)
            self.db.execute(
                "insert into holdout_uses values (?, ?, ?, ?, ?, ?, ?, ?, ?, null)",
                (
                    sid,
                    session["dataset_version"],
                    begin,
                    end,
                    hid,
                    run_id,
                    started_ns,
                    sweep_id,
                    f"oos-{uuid.uuid4().hex}",
                ),
            )
            self.db.execute(
                "update hypotheses set run_id = ?, sweep_id = ? where id = ?", (run_id, sweep_id, hid)
            )
        return self.holdout_use(sid)

    @_locked
    def finish_holdout(self, used, verdict, seat):
        with self.db:
            self.db.execute("begin immediate")
            changed = self.db.execute(
                "update holdout_uses set result = ? where replay_id = ? and result is null",
                (json.dumps(verdict, allow_nan=False), used["replay_id"]),
            ).rowcount
            if changed:
                now = _now_ms()
                self.db.execute(
                    "update hypotheses set metrics = ?, updated_ms = ? where id = ?",
                    (json.dumps(verdict["metrics"]), now, used["hypothesis_id"]),
                )
                self.db.execute(
                    "insert into events (session_id,hypothesis_id,seat,kind,summary,detail,run_id,sweep_id,accepted,time_ms) "
                    "values (?, ?, ?, 'verdict', ?, ?, ?, ?, ?, ?)",
                    (
                        used["session_id"],
                        used["hypothesis_id"],
                        seat,
                        verdict["summary"],
                        json.dumps(verdict),
                        used["run_id"],
                        used["sweep_id"],
                        verdict["passed"],
                        now,
                    ),
                )
                self.db.execute(
                    "update seats set updated_ms = ? where session_id = ? and seat = ? and state != 'idle'",
                    (now, used["session_id"], seat),
                )
                self.db.execute("update sessions set updated_ms = ? where id = ?", (now, used["session_id"]))
        return json.loads(self.holdout_use(used["session_id"])["result"])

    # ── Hypotheses & Graveyard ───────────────────────────────────────────────

    @_locked
    def upsert_hypothesis(
        self,
        *,
        session_id: str,
        title: str,
        hypothesis_id: str | None = None,
        parent_id: str = "",
        thesis: str = "",
        family: str = "",
        module_ref: str = "",
        plan: dict | None = None,
    ) -> dict:
        hid = _validate_id(hypothesis_id or _gen_id("H"), "hypothesis_id")
        clean_title = str(title).strip()
        if not clean_title:
            raise ValueError("hypothesis title is required")
        now = _now_ms()
        with self.db:
            self.db.execute("begin immediate")
            if self.db.execute("select 1 from sessions where id = ?", (session_id,)).fetchone() is None:
                raise KeyError(f"session not found: {session_id}")
            existing = self.db.execute("select * from hypotheses where id = ?", (hid,)).fetchone()
            if existing is None:
                self.db.execute(
                    """
                    insert into hypotheses (id, session_id, parent_id, title, thesis, family, module_ref, created_ms, updated_ms)
                    values (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        hid,
                        session_id,
                        parent_id.strip(),
                        clean_title,
                        thesis.strip(),
                        family.strip(),
                        module_ref.strip(),
                        now,
                        now,
                    ),
                )
                self.db.execute(
                    "insert into events (session_id, hypothesis_id, seat, kind, summary, detail, time_ms) "
                    "values (?, ?, 'thinker', 'hub', ?, ?, ?)",
                    (session_id, hid, f"{hid} → proposed: {clean_title}", '{"stage": "proposed"}', now),
                )
                self.db.execute(
                    "update seats set updated_ms = ? where session_id = ? and seat = 'thinker' and state != 'idle'",
                    (now, session_id),
                )
            else:
                if existing["session_id"] != session_id:
                    raise ValueError(f"hypothesis {hid} belongs to another session")
                proposed = {
                    "parent_id": parent_id,
                    "title": clean_title,
                    "thesis": thesis,
                    "family": family,
                    "module_ref": module_ref,
                }
                if any(
                    value and value != existing[key] for key, value in proposed.items()
                ) and self.study_plan(hid):
                    raise ValueError("the registered hypothesis is frozen; register a new hypothesis")
                self.db.execute(
                    "update hypotheses set parent_id = ?, title = ?, thesis = ?, family = ?, module_ref = ?, updated_ms = ? where id = ?",
                    (
                        parent_id or existing["parent_id"],
                        clean_title,
                        thesis or existing["thesis"],
                        family or existing["family"],
                        module_ref or existing["module_ref"],
                        now,
                        hid,
                    ),
                )
            if plan is not None:
                first, dev, end = (
                    _validate_day(plan.get(k), k) for k in ("first_day", "development_end", "final_day")
                )
                begin = self.get_session_summary(session_id)["holdout_begin"]
                if not first or first > dev or (begin and not dev < begin <= end) or (not begin and end):
                    raise ValueError("expected first_day <= development_end < holdout_begin <= final_day")
                period, horizon = plan["period"], plan["primary_horizon"]
                if (
                    period not in ("day", "1m", "5m", "10m", "15m", "30m", "60m")
                    or type(horizon) is not int
                    or horizon < 1
                ):
                    raise ValueError("invalid registered bar period or primary horizon")
                values = (hid, first, dev, end, period, horizon)
                flow = plan.get("competing_flow_multiple", 1)
                if type(flow) is not int or not 1 <= flow <= 0xFFFFFFFF:
                    raise ValueError("registered competing_flow_multiple must be a positive uint32")
                current = self.study_plan(hid)
                if (
                    current
                    and (
                        current["first_day"],
                        current["development_end"],
                        current["final_day"],
                        current["period"],
                        current["primary_horizon"],
                        current["competing_flow_multiple"],
                    )
                    != (*values[1:], flow)
                ):
                    raise ValueError("a registered plan is immutable; register a new hypothesis")
                if not current:
                    if begin:
                        self.check_unused_holdout(self.get_session_summary(session_id)["dataset_version"], begin, end)
                    self.db.execute("insert into research_plans values (?, ?, ?, ?, ?, ?)", values)
                    if flow > 1:
                        self.db.execute("insert into research_crowding values (?, ?)", (hid, flow))
            self.db.execute("update sessions set updated_ms = ? where id = ?", (now, session_id))
        return self.get_hypothesis(hid)

    @_locked
    def record_metrics(self, hypothesis_id, column, identity, metrics):
        with self.db:
            self.db.execute("begin immediate")
            hyp = self.get_hypothesis(hypothesis_id)
            if hyp[column] == identity and not self.holdout_use(hyp["session_id"]):
                self.db.execute(
                    "update hypotheses set metrics = ? where id = ?",
                    (json.dumps(hyp["metrics"] | metrics), hypothesis_id),
                )

    @_locked
    def transition_hypothesis(
        self,
        *,
        hypothesis_id: str,
        stage: str,
        verdict_reason: str = "",
        failure_tags: list[str] | None = None,
        seat: str = "thinker",
    ) -> dict:
        if stage not in STAGES:
            raise ValueError(f"invalid stage: {stage!r}; expected one of {STAGES}")
        reason = str(verdict_reason or "").strip()
        tags = [str(t).strip() for t in (failure_tags or []) if str(t).strip()]
        if stage == "rejected":
            if not reason:
                raise ValueError("rejecting a hypothesis to Graveyard requires verdict_reason")
            if not tags:
                raise ValueError("rejecting a hypothesis to Graveyard requires at least one failure_tag")

        now = _now_ms()
        with self.db:
            self.db.execute("begin immediate")
            row = self.db.execute(
                "select * from hypotheses where id = ?", (hypothesis_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"hypothesis not found: {hypothesis_id}")

            if row["stage"] == "rejected" and stage != "rejected":
                raise ValueError("register a new hypothesis to revisit a rejection")
            if stage == "candidate":
                audit = self.holdout_use(row["session_id"])
                if not (audit and audit["hypothesis_id"] == hypothesis_id and audit["run_id"] == row["run_id"]
                        and audit["sweep_id"] == row["sweep_id"] and audit["result"] and json.loads(audit["result"])["passed"]):
                    raise ValueError(
                        f"cannot mark hypothesis {hypothesis_id} as candidate without a passing "
                        f"lab_red_team_audit verdict recorded in the ledger"
                    )

            existing_tags = _json_loads(row["failure_tags"], [])
            next_tags = tags if stage == "rejected" else (tags or existing_tags)
            next_reason = reason or row["verdict_reason"]
            self.db.execute(
                """
                update hypotheses
                set stage = ?, verdict_reason = ?, failure_tags = ?, updated_ms = ?
                where id = ?
                """,
                (stage, next_reason, json.dumps(next_tags, ensure_ascii=False), now, hypothesis_id),
            )
            accepted = 1 if stage == "candidate" else (0 if stage == "rejected" else None)
            summary = f"{hypothesis_id} → {stage}" + (f": {reason}" if reason else "")
            clean_seat = str(seat or "thinker").strip()
            self.db.execute(
                """
                insert into events
                    (session_id, hypothesis_id, seat, kind, summary, detail,
                     run_id, factor_id, sweep_id, accepted, time_ms)
                values (?, ?, ?, 'hub', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["session_id"],
                    hypothesis_id,
                    clean_seat,
                    summary,
                    json.dumps({"stage": stage, "failure_tags": next_tags}, ensure_ascii=False),
                    row["run_id"],
                    row["factor_id"],
                    row["sweep_id"],
                    accepted,
                    now,
                ),
            )
            self.db.execute(
                "update seats set updated_ms = ? where session_id = ? and seat = ? and state != 'idle'",
                (now, row["session_id"], clean_seat),
            )
            self.db.execute(
                "update sessions set updated_ms = ? where id = ?", (now, row["session_id"])
            )
        return self.get_hypothesis(hypothesis_id)

    @_locked
    def get_hypothesis(self, hypothesis_id: str) -> dict:
        row = self.db.execute(
            "select * from hypotheses where id = ?", (hypothesis_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"hypothesis not found: {hypothesis_id}")
        return self._format_hypothesis(row)

    @_locked
    def search_graveyard(
        self,
        *,
        query: str = "",
        family: str = "",
        tag: str = "",
        session_id: str = "",
        limit: int = 30,
    ) -> list[dict]:
        clauses = ["h.stage = 'rejected'"]
        params: list = []
        if session_id:
            clauses.append("h.session_id = ?")
            params.append(session_id)
        if family:
            clauses.append("lower(h.family) = lower(?)")
            params.append(family.strip())
        sql = (
            "select h.*, s.title as session_title, "
            "(select count(*) from hypotheses c where c.parent_id = h.id) as derived_count "
            "from hypotheses h join sessions s on s.id = h.session_id "
            f"where {' and '.join(clauses)} order by h.updated_ms desc, h.id desc"
        )
        rows = self.db.execute(sql, params).fetchall()
        q = str(query or "").strip().lower()
        t = str(tag or "").strip().lower()
        matches = []
        for row in rows:
            item = self._format_hypothesis(row)
            item["session_title"] = row["session_title"]
            item["derived_count"] = int(row["derived_count"])
            if t and not any(ft.lower() == t for ft in item["failure_tags"]):
                continue
            if q:
                haystack = " ".join(
                    [
                        item["id"],
                        item["session_title"],
                        item["title"],
                        item["thesis"],
                        item["family"],
                        item["module_ref"],
                        item["verdict_reason"],
                        " ".join(item["failure_tags"]),
                    ]
                ).lower()
                if q not in haystack:
                    continue
            matches.append(item)
            if len(matches) >= max(1, int(limit)):
                break
        return matches

    # ── Events & Seats ───────────────────────────────────────────────────────

    @_locked
    def post_event(
        self,
        *,
        session_id: str,
        seat: str,
        kind: str,
        summary: str,
        hypothesis_id: str = "",
        detail: dict | None = None,
        run_id: str = "",
        factor_id: str = "",
        sweep_id: str = "",
        accepted: bool | None = None,
    ) -> dict:
        if kind not in EVENT_KINDS:
            raise ValueError(f"invalid event kind: {kind!r}; expected one of {EVENT_KINDS}")
        clean_seat = str(seat).strip()
        clean_summary = str(summary).strip()
        if not clean_seat or not clean_summary:
            raise ValueError("seat and summary are required")
        acc_int = None if accepted is None else (1 if accepted else 0)
        now = _now_ms()
        with self.db:
            self.db.execute("begin immediate")
            if self.db.execute("select 1 from sessions where id = ?", (session_id,)).fetchone() is None:
                raise KeyError(f"session not found: {session_id}")
            cur = self.db.execute(
                """
                insert into events
                    (session_id, hypothesis_id, seat, kind, summary, detail,
                     run_id, factor_id, sweep_id, accepted, time_ms)
                values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    str(hypothesis_id or "").strip(),
                    clean_seat,
                    kind,
                    clean_summary,
                    json.dumps(detail or {}, ensure_ascii=False),
                    str(run_id or "").strip(),
                    str(factor_id or "").strip(),
                    str(sweep_id or "").strip(),
                    acc_int,
                    now,
                ),
            )
            self.db.execute(
                "update seats set updated_ms = ? where session_id = ? and seat = ? and state != 'idle'",
                (now, session_id, clean_seat),
            )
            self.db.execute("update sessions set updated_ms = ? where id = ?", (now, session_id))
            event_id = cur.lastrowid
        row = self.db.execute("select * from events where id = ?", (event_id,)).fetchone()
        return self._format_event(row)

    @_locked
    def update_seat(
        self,
        *,
        session_id: str,
        seat: str,
        role: str,
        state: str,
        hypothesis_id: str = "",
        task: str = "",
    ) -> dict:
        clean_seat = str(seat).strip()
        if not clean_seat:
            raise ValueError("seat name is required")
        if role not in SEAT_ROLES:
            raise ValueError(f"invalid seat role: {role!r}; expected one of {SEAT_ROLES}")
        if state not in SEAT_STATES:
            raise ValueError(f"invalid seat state: {state!r}; expected one of {SEAT_STATES}")
        now = _now_ms()
        with self.db:
            self.db.execute("begin immediate")
            if self.db.execute("select 1 from sessions where id = ?", (session_id,)).fetchone() is None:
                raise KeyError(f"session not found: {session_id}")
            self.db.execute(
                """
                insert into seats (session_id, seat, role, state, hypothesis_id, task, updated_ms)
                values (?, ?, ?, ?, ?, ?, ?)
                on conflict(session_id, seat) do update set
                    role = excluded.role,
                    state = excluded.state,
                    hypothesis_id = excluded.hypothesis_id,
                    task = excluded.task,
                    updated_ms = excluded.updated_ms
                """,
                (
                    session_id,
                    clean_seat,
                    role,
                    state,
                    str(hypothesis_id or "").strip(),
                    str(task or "").strip(),
                    now,
                ),
            )
            self.db.execute("update sessions set updated_ms = ? where id = ?", (now, session_id))
        row = self.db.execute(
            "select * from seats where session_id = ? and seat = ?", (session_id, clean_seat)
        ).fetchone()
        return self._format_seat(row)

    # ── Formatters ───────────────────────────────────────────────────────────

    def _format_session_summary(self, row: sqlite3.Row) -> dict:
        sid = row["id"]
        stage_counts = {stage: 0 for stage in STAGES}
        for s_row in self.db.execute(
            "select stage, count(*) as n from research_stages where session_id = ? group by stage",
            (sid,),
        ):
            if s_row["stage"] in stage_counts:
                stage_counts[s_row["stage"]] = int(s_row["n"])
        cutoff = _now_ms() - SEAT_STALE_MS
        seat_counts = self.db.execute(
            """
            select
                count(*) as total,
                sum(case when state = 'working' and updated_ms >= ? then 1 else 0 end) as active
            from seats
            where session_id = ? and role in ('thinker', 'barrier', 'builder', 'red_team')
            """,
            (cutoff, sid),
        ).fetchone()
        checker_counts = self.db.execute(
            """
            select
                sum(case when accepted = 1 then 1 else 0 end) as accepted,
                sum(case when accepted = 0 then 1 else 0 end) as rejected
            from events where session_id = ? and kind in ('checker', 'verdict')
            """,
            (sid,),
        ).fetchone()
        return {
            "id": sid,
            "title": row["title"],
            "goal": row["goal"],
            "dataset_version": row["dataset_version"],
            "holdout_begin": row["holdout_begin"] or None,
            "trial_budget": int(row["trial_budget"]),
            "trials_used": int(row["trials_used"]),
            "status": row["status"],
            "created_ms": int(row["created_ms"]),
            "updated_ms": int(row["updated_ms"]),
            "stage_counts": stage_counts,
            "opened_holdout_end": opened["last_day"] if (opened := self.holdout_use(sid)) else None,
            "seats_total": int(seat_counts["total"] or 0),
            "seats_active": int(seat_counts["active"] or 0),
            "checker_accepted": int(checker_counts["accepted"] or 0),
            "checker_rejected": int(checker_counts["rejected"] or 0),
        }

    def _format_hypothesis(self, row: sqlite3.Row) -> dict:
        used = self.holdout_use(row["session_id"])
        return {
            "id": row["id"],
            "session_id": row["session_id"],
            "parent_id": row["parent_id"] or None,
            "plan": self.study_plan(row["id"]),
            "holdout_run_id": used["replay_id"] if used and used["hypothesis_id"] == row["id"] and used["run_id"] == row["run_id"] else None,
            "title": row["title"],
            "thesis": row["thesis"],
            "family": row["family"],
            "stage": (self.db.execute("select stage from research_stages where id = ?", (row["id"],)).fetchone()[0]
                      if row["stage"] == "candidate" else row["stage"]),
            "verdict_reason": row["verdict_reason"],
            "failure_tags": _json_loads(row["failure_tags"], []),
            "module_ref": row["module_ref"] or None,
            "factor_id": row["factor_id"] or None,
            "run_id": row["run_id"] or None,
            "sweep_id": row["sweep_id"] or None,
            "metrics": _json_loads(row["metrics"], {}),
            "created_ms": int(row["created_ms"]),
            "updated_ms": int(row["updated_ms"]),
        }

    @staticmethod
    def _format_event(row: sqlite3.Row) -> dict:
        acc = row["accepted"]
        return {
            "id": int(row["id"]),
            "session_id": row["session_id"],
            "hypothesis_id": row["hypothesis_id"] or None,
            "seat": row["seat"],
            "kind": row["kind"],
            "summary": row["summary"],
            "detail": _json_loads(row["detail"], {}),
            "run_id": row["run_id"] or None,
            "factor_id": row["factor_id"] or None,
            "sweep_id": row["sweep_id"] or None,
            "accepted": None if acc is None else bool(acc),
            "time_ms": int(row["time_ms"]),
        }

    @staticmethod
    def _format_seat(row: sqlite3.Row, *, cutoff: int | None = None) -> dict:
        updated_ms = int(row["updated_ms"])
        stale = cutoff is not None and row["state"] != "idle" and updated_ms < cutoff
        return {
            "session_id": row["session_id"],
            "seat": row["seat"],
            "role": row["role"],
            "state": "idle" if stale else row["state"],
            "hypothesis_id": None if stale else (row["hypothesis_id"] or None),
            "task": "" if stale else row["task"],
            "updated_ms": updated_ms,
        }
