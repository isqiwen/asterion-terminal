"""Persistent research ledger for AI-assisted quantitative research.

Stores sessions, hypotheses (with lineage, stage funnel, and Graveyard
rejection records), Hub/Checker events, and live agent seat status in
`<lab_data>/research_ledger.sqlite` (SQLite WAL).

Enforces three anti-overfitting guardrails in code:
1. Session-wide trial budget (`trials_used <= trial_budget`) feeding DSR.
2. Sealed holdout boundary (`holdout_begin`) blocked during exploration.
3. Graveyard discipline (rejections require reason + failure tags; promoting
   to `candidate` requires a recorded passing Red-Team audit verdict).
"""
import json
from pathlib import Path
import re
import sqlite3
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
    return text


def _json_loads(raw: str, default):
    if not raw:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


class ResearchLedger:
    """SQLite WAL ledger shared between Lab's read RPCs and external MCP clients."""

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "research_ledger.sqlite"
        # Shared cached statements can lose rows during concurrent reads (CPython #118172).
        self.db = sqlite3.connect(
            self.path,
            check_same_thread=False,
            isolation_level=None,
            cached_statements=0,
        )
        self.db.row_factory = sqlite3.Row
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

    def close(self):
        self.db.close()

    # ── Sessions ─────────────────────────────────────────────────────────────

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

    def delete_session(self, session_id: str) -> None:
        """Delete a session and its hypotheses, events, and seats from the ledger."""
        with self.db:
            self.db.execute("begin immediate")
            cur = self.db.execute("delete from sessions where id = ?", (session_id,))
            if cur.rowcount == 0:
                raise KeyError(f"session not found: {session_id}")

    def get_session_summary(self, session_id: str) -> dict:
        row = self.db.execute("select * from sessions where id = ?", (session_id,)).fetchone()
        if row is None:
            raise KeyError(f"session not found: {session_id}")
        return self._format_session_summary(row)

    def list_sessions(self, *, limit: int = 50) -> list[dict]:
        rows = self.db.execute(
            "select * from sessions order by updated_ms desc, created_ms desc limit ?",
            (max(1, int(limit)),),
        ).fetchall()
        return [self._format_session_summary(row) for row in rows]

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

    def check_holdout_boundary(
        self, session_id: str, last_day: str, *, allow_holdout: bool = False
    ) -> None:
        """Block exploration runs from reading past the session's sealed holdout date."""
        row = self.db.execute(
            "select holdout_begin from sessions where id = ?", (session_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"session not found: {session_id}")
        holdout = row["holdout_begin"]
        if holdout and not allow_holdout and str(last_day or "") >= holdout:
            raise ValueError(
                f"holdout boundary violation: last_day {last_day} reaches sealed "
                f"holdout_begin {holdout} for session {session_id}; keep exploration "
                f"strictly before {holdout}, or set allow_holdout=true only for final Red-Team audit"
            )

    def consume_trial(
        self, session_id: str, count: int = 1, *, allow_over_budget: bool = False
    ) -> dict:
        """Atomically charge `count` trial(s) against the session's trial_budget."""
        delta = max(1, int(count))
        now = _now_ms()
        with self.db:
            self.db.execute("begin immediate")
            row = self.db.execute(
                "select trial_budget, trials_used, status from sessions where id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"session not found: {session_id}")
            if row["status"] == "completed":
                raise ValueError(f"session {session_id} is completed; cannot consume new trials")
            used = int(row["trials_used"])
            budget = int(row["trial_budget"])
            if not allow_over_budget and used + delta > budget:
                raise ValueError(
                    f"trial budget exhausted for session {session_id}: "
                    f"{used} used + {delta} requested > budget {budget}"
                )
            new_used = used + delta
            self.db.execute(
                "update sessions set trials_used = ?, updated_ms = ? where id = ?",
                (new_used, now, session_id),
            )
        return {"trials_used": new_used, "trial_budget": budget}

    # ── Hypotheses & Graveyard ───────────────────────────────────────────────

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
        factor_id: str = "",
        run_id: str = "",
        sweep_id: str = "",
        metrics: dict | None = None,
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
            existing = self.db.execute(
                "select * from hypotheses where id = ?", (hid,)
            ).fetchone()
            if existing is None:
                self.db.execute(
                    """
                    insert into hypotheses
                        (id, session_id, parent_id, title, thesis, family, stage,
                         verdict_reason, failure_tags, module_ref, factor_id, run_id,
                         sweep_id, metrics, created_ms, updated_ms)
                    values (?, ?, ?, ?, ?, ?, 'proposed', '', '[]', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        hid,
                        session_id,
                        str(parent_id or "").strip(),
                        clean_title,
                        str(thesis or "").strip(),
                        str(family or "").strip(),
                        str(module_ref or "").strip(),
                        str(factor_id or "").strip(),
                        str(run_id or "").strip(),
                        str(sweep_id or "").strip(),
                        json.dumps(metrics or {}, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
                self.db.execute(
                    """
                    insert into events
                        (session_id, hypothesis_id, seat, kind, summary, detail,
                         run_id, factor_id, sweep_id, accepted, time_ms)
                    values (?, ?, 'thinker', 'hub', ?, ?, ?, ?, ?, null, ?)
                    """,
                    (
                        session_id,
                        hid,
                        f"{hid} → proposed: {clean_title}",
                        json.dumps({"stage": "proposed"}, ensure_ascii=False),
                        str(run_id or "").strip(),
                        str(factor_id or "").strip(),
                        str(sweep_id or "").strip(),
                        now,
                    ),
                )
            else:
                if existing["session_id"] != session_id:
                    raise ValueError(f"hypothesis {hid} belongs to another session")
                merged_metrics = _json_loads(existing["metrics"], {})
                if metrics:
                    merged_metrics.update(metrics)
                self.db.execute(
                    """
                    update hypotheses
                    set parent_id = ?, title = ?, thesis = ?, family = ?,
                        module_ref = ?, factor_id = ?, run_id = ?, sweep_id = ?,
                        metrics = ?, updated_ms = ?
                    where id = ?
                    """,
                    (
                        str(parent_id).strip() if parent_id else existing["parent_id"],
                        clean_title,
                        str(thesis).strip() if thesis else existing["thesis"],
                        str(family).strip() if family else existing["family"],
                        str(module_ref).strip() if module_ref else existing["module_ref"],
                        str(factor_id).strip() if factor_id else existing["factor_id"],
                        str(run_id).strip() if run_id else existing["run_id"],
                        str(sweep_id).strip() if sweep_id else existing["sweep_id"],
                        json.dumps(merged_metrics, ensure_ascii=False),
                        now,
                        hid,
                    ),
                )
            self.db.execute("update sessions set updated_ms = ? where id = ?", (now, session_id))
        return self.get_hypothesis(hid)

    def link_artifact(
        self,
        hypothesis_id: str,
        *,
        factor_id: str = "",
        run_id: str = "",
        sweep_id: str = "",
        metrics: dict | None = None,
    ) -> dict:
        now = _now_ms()
        with self.db:
            self.db.execute("begin immediate")
            row = self.db.execute(
                "select * from hypotheses where id = ?", (hypothesis_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"hypothesis not found: {hypothesis_id}")
            merged_metrics = _json_loads(row["metrics"], {})
            if metrics:
                merged_metrics.update(metrics)
            self.db.execute(
                """
                update hypotheses
                set factor_id = ?, run_id = ?, sweep_id = ?, metrics = ?, updated_ms = ?
                where id = ?
                """,
                (
                    factor_id or row["factor_id"],
                    run_id or row["run_id"],
                    sweep_id or row["sweep_id"],
                    json.dumps(merged_metrics, ensure_ascii=False),
                    now,
                    hypothesis_id,
                ),
            )
            self.db.execute(
                "update sessions set updated_ms = ? where id = ?", (now, row["session_id"])
            )
        return self.get_hypothesis(hypothesis_id)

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

            if stage == "candidate":
                passed = self.db.execute(
                    """
                    select 1 from events
                    where session_id = ? and hypothesis_id = ?
                      and kind = 'verdict' and accepted = 1
                    limit 1
                    """,
                    (row["session_id"], hypothesis_id),
                ).fetchone()
                if passed is None:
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

    def get_hypothesis(self, hypothesis_id: str) -> dict:
        row = self.db.execute(
            "select * from hypotheses where id = ?", (hypothesis_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"hypothesis not found: {hypothesis_id}")
        return self._format_hypothesis(row)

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
            "select stage, count(*) as n from hypotheses where session_id = ? group by stage",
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
            "seats_total": int(seat_counts["total"] or 0),
            "seats_active": int(seat_counts["active"] or 0),
            "checker_accepted": int(checker_counts["accepted"] or 0),
            "checker_rejected": int(checker_counts["rejected"] or 0),
        }

    @staticmethod
    def _format_hypothesis(row: sqlite3.Row) -> dict:
        return {
            "id": row["id"],
            "session_id": row["session_id"],
            "parent_id": row["parent_id"] or None,
            "title": row["title"],
            "thesis": row["thesis"],
            "family": row["family"],
            "stage": row["stage"],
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
