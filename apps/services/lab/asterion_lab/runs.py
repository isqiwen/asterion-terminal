"""Run records: what one backtest ran and what it produced.

    runs/<run>/run.json          what was run: strategy, parameters, data, engine, costs, risk
    runs/<run>/<table>.parquet   equity, orders, fills, positions and daily settlements
    runs.sqlite                  every run's state and metrics, for lists and rankings,
                                 the runs of each parameter sweep with their values, and
                                 the names the user gave runs

run.json is written when the run starts; on success its data gain what the
bars turned out to lack. The tables are written when it succeeds, before the
index says so; a run that stops before
then keeps only what it started with. Amounts have the ledger's eight decimal
places, held exactly.
"""
from dataclasses import dataclass, field
from decimal import Decimal
import io
import json
import math
from pathlib import Path
import re
import shutil
import sqlite3
import time

import polars as pl

from asterion_lab.repository import Revision
from asterion_lab.version import VERSION, COMMIT
from asterion_lab.warehouse import write_durably

AMOUNT = pl.Decimal(19, 8)
TABLES = {
    # Every observation: "mark" after a bar, "settlement" at a day's end.
    "equity": {"time_ns": pl.Int64, "equity": AMOUNT, "event": pl.String},
    # time_ns is when it happened; trading_day the day it belongs to, a Monday for a Friday night.
    "orders": {"order": pl.String, "time_ns": pl.Int64, "trading_day": pl.Date, "symbol": pl.String,
               "contract": pl.String, "side": pl.String, "offset": pl.String,
               "quantity": AMOUNT, "price": AMOUNT, "state": pl.String},
    "fills": {"fill": pl.String, "order": pl.String, "time_ns": pl.Int64, "trading_day": pl.Date,
              "contract": pl.String,
              "side": pl.String, "offset": pl.String, "quantity": AMOUNT, "price": AMOUNT,
              "fee": AMOUNT},
    "positions": {"trading_day": pl.Date, "contract": pl.String, "long": AMOUNT,
                  "short": AMOUNT, "settlement_price": AMOUNT, "margin": AMOUNT},
    "settlements": {"trading_day": pl.Date, "time_ns": pl.Int64, "balance": AMOUNT,
                    "equity": AMOUNT, "realized": AMOUNT, "fees": AMOUNT, "margin": AMOUNT,
                    "available": AMOUNT},
}
IDENTITY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


@dataclass(frozen=True)
class Plan:
    """What a run is asked to do. Costs and risk are the parameters the engine
    applied, recorded as given."""
    repository: str
    strategy: str  # <module>.<class>
    revision: Revision
    params: dict
    dataset_version: str
    symbols: tuple
    begin_day: str
    end_day: str
    costs: dict
    risk: dict
    statistics: dict
    # The bars a run reads: days, or minutes of a period from a source.
    bars: dict = field(default_factory=lambda: {"period": "day"})
    original_id: str = ""


# A batch's run names its strategy here among its swept values.
BATCH_STRATEGY = "__strategy__"
SLIPPAGE_STRESS = "__slippage__"
COMPETING_FLOW = "__competing_flow__"
DEPOSIT = "__deposit__"
RUN_COLUMNS = frozenset({
    "id", "strategy", "commit_id", "changes", "dataset_version", "state", "error",
    "started_ns", "finished_ns", "params", "symbols", "begin_day", "end_day",
    "period", "settings",
})


class Runs:
    def __init__(self, directory: Path):
        self.root = directory / "runs"
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = directory / "runs.sqlite"
        # Shared cached statements can lose rows during concurrent reads (CPython #118172).
        self.index = sqlite3.connect(self.path, check_same_thread=False,
                                     isolation_level=None, cached_statements=0)
        self.index.executescript("""
            pragma journal_mode = wal;
            pragma synchronous = full;
            create table if not exists runs (
                id text primary key, strategy text not null, commit_id text not null,
                changes text not null, dataset_version text not null, state text not null,
                error text not null default '', started_ns integer not null,
                finished_ns integer, params text not null default '{}',
                symbols text not null default '[]', begin_day text not null default '',
                end_day text not null default '', period text not null default '',
                settings text not null default '{}');
            create table if not exists metrics (
                run text not null references runs(id), name text not null, value real,
                primary key (run, name));
            create table if not exists sweeps (
                sweep text not null, position integer not null, run text not null unique,
                params text not null, primary key (sweep, position));
            create table if not exists capacity_scenarios (
                run text primary key references sweeps(run), source_run text not null,
                source_started_ns integer not null, reference_deposit text not null, net_pnl text, unfilled_closes integer);
            create index if not exists capacity_source on capacity_scenarios(source_run);
            create table if not exists labels (run text primary key, label text not null);
            create index if not exists runs_started on runs(started_ns desc, id desc);""")
        columns = {row[1] for row in self.index.execute("pragma table_info(runs)")}
        self._schema_error = "" if RUN_COLUMNS.issubset(columns) else \
            f"lab runs database schema is outdated: {self.path}"

    def _require_schema(self):
        if self._schema_error:
            raise RuntimeError(self._schema_error)

    def used(self, identity: str) -> bool:
        """An admitted run keeps its identity, even if its sweep was cancelled
        before the child started or the service restarted."""
        self._require_schema()
        return (self.root / identity).exists() or self.index.execute(
            "select 1 from runs where id = ? union all "
            "select 1 from sweeps where run = ? limit 1", (identity, identity)).fetchone() is not None

    def start(self, identity: str, plan: Plan):
        self._require_schema()
        if not IDENTITY.fullmatch(identity):
            raise ValueError(f"invalid run id: {identity}")
        directory = self.root / identity
        if directory.exists():
            raise ValueError(f"run {identity} already exists")
        self._insert(self._write_record(identity, plan), "running")

    def _write_record(self, identity: str, plan: Plan) -> dict:
        started = time.time_ns()
        record = {"id": identity, "started_ns": started,
                  "strategy": {"repository": plan.repository, "id": plan.strategy,
                               "commit": plan.revision.commit, "changes": plan.revision.changes},
                  "params": plan.params,
                  "data": {"dataset_version": plan.dataset_version,
                           "symbols": list(plan.symbols), "begin_day": plan.begin_day,
                           "end_day": plan.end_day, "bars": plan.bars},
                  "engine": {"version": VERSION, "commit": COMMIT},
                  "costs": plan.costs, "risk": plan.risk, "statistics": plan.statistics}
        if plan.original_id:
            record["data"]["original_run"] = plan.original_id
        write_durably(self.root / identity / "run.json",
                      json.dumps(record, indent=2, ensure_ascii=False).encode() + b"\n")
        return record

    def _insert(self, record: dict, state: str, error: str = ""):
        strategy = record["strategy"]
        data = record["data"]
        settings = {"costs": record["costs"], "risk": record["risk"],
                    "statistics": record["statistics"]}
        self.index.execute(
            "insert into runs (id, strategy, commit_id, changes, dataset_version, state, error,"
            " started_ns, finished_ns, params, symbols, begin_day, end_day, period, settings)"
            " values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (record["id"], strategy["id"], strategy["commit"], strategy["changes"],
             data["dataset_version"], state, error, record["started_ns"],
             None if state == "running" else time.time_ns(),
             json.dumps(record["params"], ensure_ascii=False),
             json.dumps(data["symbols"], ensure_ascii=False),
             data["begin_day"], data["end_day"], data["bars"]["period"],
             json.dumps(settings, ensure_ascii=False)))

    def fail_start(self, identity: str, plan: Plan, error: str, state: str = "failed"):
        self._require_schema()
        # The child may have written run.json before dying at its index insert.
        record = self.record(identity) if (self.root / identity / "run.json").exists() \
            else self._write_record(identity, plan)
        self._insert(record, state, error)

    def succeed(self, identity: str, tables: dict, metrics: dict, data: dict = {}):
        """Write the run's tables, each a polars frame of exactly its schema, then
        its metrics; a metric without a value (a ratio of nothing) is None.
        `data` joins the record's data."""
        if set(tables) != set(TABLES):
            raise ValueError(f"a run writes exactly the tables {', '.join(TABLES)}")
        for name, frame in tables.items():
            if dict(frame.schema) != TABLES[name]:
                raise ValueError(f"{name} does not have the run schema: {dict(frame.schema)}")
        for name, value in metrics.items():
            if value is not None and not math.isfinite(value):
                raise ValueError(f"metric {name} is not finite")
        directory = self.root / identity
        for name, frame in tables.items():
            stream = io.BytesIO()
            frame.write_parquet(stream, compression="zstd", statistics=True)
            write_durably(directory / f"{name}.parquet", stream.getvalue())
        if data:
            record = self.record(identity)
            record["data"].update(data)
            write_durably(directory / "run.json",
                          json.dumps(record, indent=2, ensure_ascii=False).encode() + b"\n")
        metrics = {**metrics, "fills": tables["fills"].height}
        with self.index:
            self.index.execute("begin")
            self.index.executemany("insert into metrics (run, name, value) values (?, ?, ?)",
                                   [(identity, name, value) for name, value in metrics.items()])
            if "capacity" in data.get("diagnostics", {}) and tables["settlements"].height:
                net = tables["settlements"]["equity"][-1] - Decimal(record["costs"]["deposit"])
                self.index.execute(
                    "update capacity_scenarios set net_pnl = ?, unfilled_closes = ? where run = ?",
                    (str(net), data["diagnostics"]["capacity"]["unfilled_close_orders"], identity))
            self.finish(identity, "succeeded", "")

    def end(self, identity: str, state: str, error: str):
        """How a run ended without results: failed, interrupted from outside,
        or, a live instance, stopped by its owner."""
        if state not in ("failed", "interrupted", "stopped"):
            raise ValueError(f"a run ends failed, interrupted or stopped, not {state}")
        self.finish(identity, state, error)

    def finish(self, identity: str, state: str, error: str):
        changed = self.index.execute(
            "update runs set state = ?, error = ?, finished_ns = ? where id = ? and state = 'running'",
            (state, error, time.time_ns(), identity)).rowcount
        if changed != 1:
            raise ValueError(f"run {identity} is not running")

    def record(self, identity: str) -> dict:
        return json.loads((self.root / identity / "run.json").read_text())

    def table(self, identity: str, name: str) -> pl.DataFrame:
        if name not in TABLES:
            raise ValueError(f"no run table {name}")
        return pl.read_parquet(self.root / identity / f"{name}.parquet")

    def sweep_ids(self) -> set:
        return {row[0] for row in self.index.execute("select distinct sweep from sweeps")}

    def ids(self) -> set:
        return {row[0] for row in self.index.execute("select id from runs")}

    def delete(self, identities: list):
        """Removes ended runs: their index rows, metrics, sweep places and results."""
        self._require_schema()
        with self.index:
            self.index.execute("begin")
            for run in identities:
                self.index.execute("delete from metrics where run = ?", (run,))
                self.index.execute("delete from runs where id = ?", (run,))
                self.index.execute("delete from capacity_scenarios where run = ?", (run,))
                self.index.execute("delete from sweeps where run = ?", (run,))
                self.index.execute("delete from labels where run = ?", (run,))
        for run in identities:
            if (self.root / run).exists():
                shutil.rmtree(self.root / run)

    def interrupt(self, identities=None):
        """End active runs on shutdown or recover them at the next startup."""
        if self._schema_error:
            return
        update = ("update runs set state = 'interrupted', error = 'the lab service stopped',"
                  " finished_ns = ? where state = 'running'")
        now = time.time_ns()
        if identities is None:
            self.index.execute(update, (now,))
        else:
            self.index.executemany(update + " and id = ?", ((now, key) for key in identities))

    def plan_sweep(self, sweep: str, runs: list, capacity=None):
        """The runs of a sweep, each (run id, parameter values), before any starts."""
        self._require_schema()
        if self.index.execute("select 1 from sweeps where sweep = ?", (sweep,)).fetchone():
            raise ValueError(f"sweep {sweep} already exists")
        with self.index:
            self.index.execute("begin")
            self.index.executemany(
                "insert into sweeps (sweep, position, run, params) values (?, ?, ?, ?)",
                [(sweep, n, run, json.dumps(params, sort_keys=True))
                 for n, (run, params) in enumerate(runs)])
            if capacity:
                self.index.executemany(
                    "insert into capacity_scenarios (run, source_run, source_started_ns, reference_deposit) values (?, ?, ?, ?)",
                    [(run, *capacity) for run, _ in runs])

    def capacity_sweeps(self, source: str, started_ns: int) -> list:
        return [row[0] for row in self.index.execute(
            "select distinct s.sweep from capacity_scenarios c join sweeps s on s.run = c.run "
            "join runs r on r.id = s.run "
            "where c.source_run = ? and c.source_started_ns = ? order by s.sweep", (source, started_ns))]

    def append_sweep(self, sweep: str, offset: int, runs: list):
        """Append subsequent wave candidates (e.g. Bayesian optimization) to an existing sweep."""
        self._require_schema()
        with self.index:
            self.index.execute("begin")
            self.index.executemany(
                "insert into sweeps (sweep, position, run, params) values (?, ?, ?, ?)",
                [(sweep, offset + n, run, json.dumps(params, sort_keys=True))
                 for n, (run, params) in enumerate(runs)])

    def sweep(self, sweep: str) -> list:
        """A sweep's runs in order, each with its parameter values; a run not
        started yet, or never started, has no state."""
        self._require_schema()
        rows = self.index.execute(
            "select s.run, s.params, c.source_run, c.reference_deposit, origin.id is not null "
            "from sweeps s left join capacity_scenarios c on c.run = s.run "
            "left join runs origin on origin.id = c.source_run and origin.started_ns = c.source_started_ns "
            "where s.sweep = ? order by s.position", (sweep,)).fetchall()
        if not rows:
            raise ValueError(f"no sweep {sweep}")
        listed = {row["id"]: row for row in self.list([row[0] for row in rows])}
        return [{**listed.get(run, {"id": run, "state": "", "metrics": {}}),
                 "params": json.loads(params), "capacity_source": source, "reference_deposit": deposit,
                 "source_available": available} for run, params, source, deposit, available in rows]

    def rename(self, identity: str, label: str):
        """Names a run; an empty label gives it back its id."""
        self._require_schema()
        label = label.strip()
        if len(label) > 64:
            raise ValueError("a run name has at most 64 characters")
        if self.index.execute("select 1 from runs where id = ?", (identity,)).fetchone() is None:
            raise ValueError(f"no run {identity}")
        if label:
            self.index.execute("insert into labels (run, label) values (?, ?) on conflict (run)"
                               " do update set label = excluded.label", (identity, label))
        else:
            self.index.execute("delete from labels where run = ?", (identity,))

    def get(self, identity: str):
        return next(iter(self.list([identity])), None)

    def strategy_trials(self, strategy: str, identity: str, holdout_day: str) -> dict:
        """Completed strategy trials and the current choice, excluding execution stress scenarios."""
        self._require_schema()
        trials = self.index.execute(f"""
            select json_extract(r.settings, '$.statistics.holdout_day'), m.value from runs r
            left join metrics m on m.run = r.id and m.name = 'sharpe' and r.state = 'succeeded'
            left join sweeps s on s.run = r.id
            where r.strategy = ? and (r.id = ? or r.state in ('succeeded', 'failed'))
              and json_extract(s.params, '$.{SLIPPAGE_STRESS}') is null""", (strategy, identity)).fetchall()
        sharpes = [value for _, value in trials if value is not None and math.isfinite(value)]
        sharpe_std = None
        sr_variance = None
        if len(sharpes) >= 2:
            mean = sum(sharpes) / len(sharpes)
            var = max(0.0, sum((x - mean) ** 2 for x in sharpes) / (len(sharpes) - 1))
            sr_variance = round(var, 6)
            sharpe_std = round(math.sqrt(var), 4)
        return {
            "strategy_runs": len(trials),
            "holdout_runs": sum(day == holdout_day for day, _ in trials) if holdout_day else 0,
            "sharpe_std": sharpe_std,
            "sr_variance": sr_variance,
            "sharpes": sharpes,
        }

    def return_correlations(self, run_ids: list[str], labels: list[str] | None = None) -> dict | None:
        """Pairwise daily equity-return correlation matrix across `run_ids` on overlapping settlement days."""
        from asterion_lab import statistics as lab_stats

        if len(run_ids) < 2:
            return None
        chosen_labels = list(labels) if labels and len(labels) == len(run_ids) else list(run_ids)
        kept_labels = []
        series_by_run = []
        common_days = None
        for identity, label in zip(run_ids, chosen_labels):
            try:
                record = self.record(identity)
                deposit = float(record["costs"]["deposit"])
                if deposit <= 0:
                    continue
                settlements = self.table(identity, "settlements")
                days = [d.isoformat() for d in settlements["trading_day"]]
                equities = [float(e) for e in settlements["equity"]]
            except (OSError, KeyError, ValueError):
                continue
            if len(days) < 4:
                continue
            rets = {}
            prev = deposit
            for d_str, eq in zip(days, equities):
                rets[d_str] = (eq / prev - 1.0) if prev > 0 else 0.0
                prev = eq
            kept_labels.append(label)
            series_by_run.append(rets)
            day_set = set(rets)
            common_days = day_set if common_days is None else (common_days & day_set)
        if len(series_by_run) < 2 or not common_days or len(common_days) < 4:
            return None
        ordered_days = sorted(common_days)
        matrix = [[s[d] for s in series_by_run] for d in ordered_days]
        corr = lab_stats.return_correlation_matrix(matrix)
        if corr is None:
            return None
        return {
            "labels": kept_labels,
            "days": len(ordered_days),
            "correlations": corr.ravel().tolist(),
        }

    def recent(self):
        """Each strategy's last three runs outside parameter sweeps and, under each
        settings, its latest outcome and success, so a ranking can return to them."""
        self._require_schema()
        places, outcomes, measured, kept = {}, set(), set(), []
        for identity, strategy, state, symbols_json, begin_day, end_day, period, settings_json in \
                self.index.execute(f"""
                select id, strategy, state, symbols, begin_day, end_day, period, settings from runs
                where id not in (select run from sweeps
                                 where json_extract(params, '$.{BATCH_STRATEGY}') is null)
                    and id not in (select sweep || '-rolling' from sweeps)
                order by started_ns desc, id desc""").fetchall():
            places[strategy] = places.get(strategy, 0) + 1
            latest = places[strategy] <= 3
            if state in ("succeeded", "failed"):
                cfg = json.loads(settings_json)
                settings = json.dumps([strategy, sorted(json.loads(symbols_json)), begin_day,
                                       end_day, period, cfg["costs"], cfg["risk"],
                                       cfg["statistics"]], sort_keys=True)
                latest = latest or settings not in outcomes or (
                    state == "succeeded" and settings not in measured)
                outcomes.add(settings)
                if state == "succeeded":
                    measured.add(settings)
            if latest:
                kept.append(identity)
        return self.list(kept)

    def page(self, limit, offset, strategy, search, order_by, ascending):
        self._require_schema()
        direction = "asc" if ascending else "desc"
        order = "r.started_ns" if order_by == "started" else "m.value"
        candidates = self.index.execute(f"""
            with ranked as (
                select r.*, s.sweep, row_number() over (
                    partition by s.sweep, case when s.sweep is null then r.id end
                    order by r.started_ns desc, r.id desc) place
                from runs r left join sweeps s on s.run = r.id)
            select r.id, coalesce(r.sweep, ''), coalesce(l.label, ''), r.symbols from ranked r
            left join metrics m on m.run = r.id and m.name = ?
            left join labels l on l.run = r.id
            where place = 1 and (? = '' or strategy = ?)
            order by {order} is null, {order} {direction}, r.id {direction}
            """, (order_by, strategy, strategy))
        identities, matched, query = [], 0, search.strip().casefold()
        for identity, sweep, label, symbols_json in candidates:
            if query and query not in f"{identity} {sweep} {label}".casefold():
                if sweep:
                    member_symbols = [
                        r[0] for r in self.index.execute(
                            "select r.symbols from sweeps s join runs r on r.id = s.run"
                            " where s.sweep = ?", (sweep,))
                    ]
                else:
                    member_symbols = [symbols_json]
                if not any(query in " ".join(json.loads(s)).casefold() for s in member_symbols):
                    continue
            matched += 1
            if matched <= offset:
                continue
            identities.append(identity)
            if len(identities) > limit:
                break
        listed = {row["id"]: row for row in self.list(identities[:limit])}
        rows = [listed[identity] for identity in identities[:limit] if identity in listed]
        for row in rows:
            if row["sweep"]:
                count, succeeded, running, compared, interrupted = self.index.execute(f"""
                    select count(*), sum(r.state = 'succeeded'), sum(r.state = 'running'),
                        count(json_extract(s.params, '$.{BATCH_STRATEGY}')),
                        sum(r.state in ('interrupted', 'stopped') or r.id is null)
                    from sweeps s left join runs r on r.id = s.run where s.sweep = ?
                    """, (row["sweep"],)).fetchone()
                members = self.index.execute(
                    "select r.symbols, r.begin_day, r.end_day from sweeps s"
                    " join runs r on r.id = s.run where s.sweep = ? order by s.position",
                    (row["sweep"],)).fetchall()
                if members:
                    seen = []
                    for symbols_json, _, _ in members:
                        for symbol in json.loads(symbols_json):
                            if symbol not in seen:
                                seen.append(symbol)
                    row["symbols"] = seen
                    row["begin_day"] = min(begin for _, begin, _ in members)
                    row["end_day"] = max(end for _, _, end in members)
                row.update(sweep_size=count, sweep_succeeded=succeeded or 0,
                           sweep_running=bool(running), sweep_strategies=compared)
                row["state"] = ("running" if running else "interrupted" if interrupted else
                                "succeeded" if succeeded == count else "failed")
        strategies = [row[0] for row in self.index.execute("select distinct strategy from runs order by strategy")]
        return rows, len(identities) > limit, strategies

    def list(self, identities=None) -> list:
        self._require_schema()
        if identities == []:
            return []
        selected = "" if identities is None else \
            f" where id in ({','.join('?' for _ in identities)})"
        rows = self.index.execute(
            "select id, strategy, commit_id, changes, dataset_version, state, error, started_ns,"
            " finished_ns, params, symbols, begin_day, end_day, period, settings,"
            " c.source_run, c.net_pnl, c.unfilled_closes from runs left join capacity_scenarios c on c.run = runs.id"
            + selected + " order by started_ns desc, id desc",
            identities or ()).fetchall()
        selected = " where run in (select id from runs" + selected + ")"
        metrics = {}
        for run, name, value in self.index.execute("select run, name, value from metrics" + selected,
                                                  identities or ()):
            metrics.setdefault(run, {})[name] = value
        sweeps = dict(self.index.execute("select run, sweep from sweeps" + selected, identities or ()))
        labels = dict(self.index.execute("select run, label from labels" + selected, identities or ()))
        names = ("id", "strategy", "commit", "changes", "dataset_version", "state", "error",
                 "started_ns", "finished_ns")
        return [{**dict(zip(names, row[:9])), "metrics": metrics.get(row[0], {}),
                 "sweep": sweeps.get(row[0], ""), "label": labels.get(row[0], ""),
                 "params": json.loads(row[9]), "symbols": json.loads(row[10]),
                 "begin_day": row[11], "end_day": row[12], "period": row[13],
                 "settings": json.loads(row[14]), "capacity_source": row[15],
                 "net_pnl": row[16], "unfilled_closes": row[17]} for row in rows]
