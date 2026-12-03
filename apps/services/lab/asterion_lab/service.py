"""Requests of the lab service. One asyncio loop owns the connections; reads of
fixed Warehouse versions run on a small thread pool."""
import asyncio
import collections
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import datetime
from functools import partial
import json
import math
import os
from pathlib import Path
import shutil
import tempfile
import time
import uuid

from asterion.common_pb2 import ErrorCode, Offset, Period, Side
from asterion.lab_pb2 import (
    AdmittedFactor,
    AdmittedRun,
    FactorResult,
    ReconcileLive,
    ReconcileResult,
    Request,
    Response,
    RunId,
    RunState,
)

from asterion_lab import (
    backtest,
    chart,
    data as lab_data,
    optimize,
    package,
    pool,
    repository,
    rolling,
    sweeps,
    warmup,
    wire,
    worker,
)
from asterion_lab.ledger import OutdatedResearchLedger, ResearchLedger
from asterion_lab.pool import PooledWorker as _PooledWorker
from asterion_lab.runs import IDENTITY, Runs
from asterion_lab.warehouse import write_durably
from asterion_lab.warehouse_client import Client, Dataset, WarehouseError
from asterion_lab.wire import (
    PERIODS,
    decimal,
    error_code,
    factor_label,
    parameters,
    summary,
)

MODULE = "lab-service"
# Keep synchronous child deadlines inside Terminal's 65 s reply budget.
REPORT_SECONDS = 60


class Service:
    def __init__(self, name: str, directory: Path, log, warehouse=None):
        self.name = name
        self.log = log
        self.initialized = False
        self.directory = directory
        self.warehouse = warehouse
        self.reads = ThreadPoolExecutor(max_workers=2, thread_name_prefix="warehouse-read")
        self.runs = Runs(directory)
        self._ledger: ResearchLedger | None = None
        # Runs and agent seats a stopped service left active ended with it.
        self.runs.interrupt()
        try:
            ledger = self._open_ledger()
        except OutdatedResearchLedger as error:
            log.write("error", MODULE, "ledger.unavailable", message=str(error))
            ledger = None
        if ledger is not None:
            ledger.interrupt_seats()
            for trial in ledger.pending_submissions():
                ledger.resolve_submission(trial["session_id"], trial["hypothesis_id"], trial["id"], trial["kind"],
                                          trial["cost"], self.has_research_artifact(trial["kind"], trial["id"]))
        self.prune_sources()
        self.backtests = {}  # run id -> its child process or _PooledWorker, while it runs
        self.waiting = collections.deque()  # (sweep, AdmittedRun, limit) not started yet
        self.sweep_workers = {}  # sweep id -> idle _PooledWorker list
        self.factors = {}  # factor eval id -> its child process or _PooledWorker, while it runs
        self.factor_waiting = collections.deque()  # (batch_id, AdmittedFactor, limit) not started yet
        self.factor_workers = {}  # batch id -> idle _PooledWorker list
        self.factor_task = {}  # child factor eval id -> owning batch id
        self.factor_batches = {}  # batch_id -> running/completed member counters
        self.processes = max(1, (os.cpu_count() or 2) - 1)
        self.rolling = {}  # sweep -> its Rolling, until every candidate has ended
        self.bayes = {}  # sweep -> active BayesSweep state across waves
        self.activity = {}  # run, sweep or factor task id -> metadata while active
        self.run_task = {}  # child run id -> owning sweep id
        self.recording = {}
        self.recent_tasks = collections.deque(maxlen=12)  # session-completed tasks, newest first
        # Checks, version selection and child startup form one admission. Reads
        # stay independent while filesystem/process work awaits.
        self.admission = asyncio.Lock()
        self.reconciliation = None

    async def reply(self, request: Request) -> Response:
        """The result of one call, in the field of the call's name."""
        response = Response(id=request.id)
        call = request.WhichOneof("call")
        try:
            if call is None:
                raise ValueError("request has no call")
            handler = getattr(self, f"on_{call}")
            result = getattr(response, call)
            if call in (
                "start_backtest",
                "start_research_replay",
                "rerun_backtest",
                "start_sweep",
                "cancel_run",
                "cancel_sweep",
                "start_factor",
                "start_factor_batch",
                "cancel_factor",
                "build_package",
            ):
                async with self.admission:
                    job = getattr(request, call)
                    base = job.base if call == "start_sweep" else job
                    if call == "start_sweep" and job.HasField("capacity_curve"):
                        await self.start_capacity_curve(job, result)
                    elif call in ("start_sweep", "start_factor", "start_backtest") and base.HasField("research"):
                        await self.start_research_trial(call, job, base, handler, result)
                    else:
                        await handler(job, result)
            else:
                await handler(getattr(request, call), result)
            result.SetInParent()
        except WarehouseError as error:
            response.error.code, response.error.message = error_code(error.code), str(error)
        except ValueError as error:
            response.error.code, response.error.message = ErrorCode.ERROR_CODE_INVALID_REQUEST, str(error)
        except Exception as error:
            self.log.write("error", MODULE, "request.failed", operation=call, message=str(error))
            response.error.code = ErrorCode.ERROR_CODE_OPERATION_FAILED
            response.error.message = str(error)
        return response

    def has_research_artifact(self, kind, identity):
        if kind == "factor":
            return self.factor_path(identity).exists()
        if kind == "run":
            return self.runs.get(identity) is not None
        return identity in self.runs.sweep_ids()

    async def start_research_trial(self, call, job, base, handler, result):
        kind, cost = ("factor" if call == "start_factor" else "run"), 1
        if call == "start_sweep" and job.HasField("capacity_curve"):
            kind = "stress"
        elif call == "start_sweep":
            parsed = sweeps.validate_sweep(job, self.waiting)
            kind = "sweep"
            cost = (
                parsed["max_trials"]
                or len(job.strategies)
                or len(parsed["symbol_items"])
                * len(parsed["slippage_items"])
                * len(parsed["flow_items"])
                * math.prod(parsed["axis_lengths"])
            )
        if not IDENTITY.fullmatch(job.id) or self.task_id_active(job.id) or self.has_research_artifact(kind, job.id):
            raise ValueError("research artifact id is invalid or already used")
        sid, hid = base.research.session_id, base.research.hypothesis_id
        period = PERIODS.get(base.period, "day")
        with closing(ResearchLedger(self.directory)) as ledger:
            base.dataset_version = ledger.reserve_trial(
                sid,
                hid,
                job.id,
                kind,
                cost,
                base.first_day,
                base.last_day,
                f"{period}m" if isinstance(period, int) else period,
                getattr(base, "horizons", ()),
            )
            try:
                await handler(job, result)
            except BaseException:
                ledger.resolve_submission(
                    sid, hid, job.id, kind, cost, self.has_research_artifact(kind, job.id)
                )
                raise
            ledger.resolve_submission(sid, hid, job.id, kind, cost, True)

    async def read(self, function, *arguments):
        return await asyncio.get_running_loop().run_in_executor(self.reads, function, *arguments)

    async def on_build_package(self, request, result):
        result.CopyFrom(await self.read(self.build_package, request))

    def build_package(self, request):
        if not request.run_id:
            root = Path(request.repository)
            fields = repository.inspect_required_fields(root, request.strategy)
            return package.build(root, request.strategy, required_fields=fields)
        if request.repository or request.strategy:
            raise ValueError("choose a backtest or the current strategy directory")
        row = self.runs.get(request.run_id)
        if row is None or row["state"] != "succeeded":
            raise ValueError("a strategy package requires a successful backtest")
        record = self.runs.record(request.run_id)
        if "rolling" in record["statistics"]:
            raise ValueError("choose a single backtest from the rolling validation candidates")
        source = self.frozen_source(row)
        fields = repository.inspect_required_fields(source, row["strategy"], row["params"])
        result = package.build(source, row["strategy"], required_fields=fields)
        research = result.manifest.research
        research.run_id = request.run_id
        research.dataset_version = row["dataset_version"]
        research.symbols.extend(row["symbols"])
        research.period = next(
            key
            for key, value in PERIODS.items()
            if value == ("day" if row["period"] == "day" else int(row["period"][:-1]))
        )
        parameters(research.params, row["params"])
        research.weight_limits.gross.text = record["risk"]["max_gross_weight"]
        research.weight_limits.net.text = record["risk"]["max_net_weight"]
        if record["risk"].get("max_margin_ratio", "0") != "0":
            research.weight_limits.max_margin_ratio.text = record["risk"]["max_margin_ratio"]
        if record["risk"].get("min_rebalance_weight", "0") != "0":
            research.weight_limits.min_rebalance_weight.text = record["risk"]["min_rebalance_weight"]
        return result

    def build_warmup(self, request):
        return warmup.build_warmup(request, dataset=self.dataset, data_version=self.data_version)

    def frozen_source(self, row):
        name = f"sweep-{row['sweep']}" if row["sweep"] else f"run-{row['id']}"
        copies = [path for path in (self.directory / "sources").glob(f"{name}-*")
                  if path.name.rsplit("-", 1)[0] == name]
        if len(copies) != 1:
            raise ValueError(f"the frozen source of run {row['id']} is missing or ambiguous")
        return copies[0]

    async def on_build_warmup(self, request, result):
        result.CopyFrom(await self.read(self.build_warmup, request))

    async def on_get_health(self, _, result):
        result.ready = self.initialized

    def dataset(self):
        return Dataset(self.directory, self.warehouse)

    def data_version(self, identity, tables):
        """The research dataset's version, which must hold each of `tables`."""
        dataset = self.dataset()
        version = dataset.version(identity) if identity else dataset.current()
        if not version.identity:
            raise ValueError("Warehouse has no research dataset yet")
        for table in tables:
            if not any(key.startswith(table + "/") for key in version.manifest["partitions"]):
                raise ValueError(f"research version {version.identity} has no {table} partitions")
        return version.identity

    def task_id_active(self, identity: str) -> bool:
        return (
            identity in self.activity
            or identity in self.recording
            or identity in self.run_task
            or identity in self.factor_task
        )

    def pin_factor(self, request, *, version: str = "", span_cache: dict | None = None):
        """The evaluation with the research dataset version it reads and its own
        copy of the repository's code."""
        if (
            not IDENTITY.fullmatch(request.id)
            or self.factor_path(request.id).exists()
            or self.task_id_active(request.id)
        ):
            raise ValueError("factor result id is invalid or already used")
        is_minutes = request.period not in (Period.PERIOD_UNSPECIFIED, Period.PERIOD_DAY)
        if is_minutes and PERIODS.get(request.period) not in chart.MINUTES:
            raise ValueError("factor evaluation supports daily or 1 to 60 minute bars")
        if (
            not request.horizons
            or any(h < 1 for h in request.horizons)
            or len(set(request.horizons)) != len(request.horizons)
        ):
            raise ValueError("horizons are distinct whole numbers of bars, at least one")
        if request.groups < 2:
            raise ValueError("a factor is split into at least two groups")
        if not request.symbols:
            raise ValueError("a factor is evaluated over one or more symbols")
        if request.return_mode not in ("", "close", "open"):
            raise ValueError(f"unknown factor return mode: {request.return_mode!r}")
        if request.standardize not in ("", "none", "zscore", "rank"):
            raise ValueError(f"unknown factor standardization: {request.standardize!r}")
        if request.neutralize not in ("", "none", "sector"):
            raise ValueError(f"unknown factor neutralization: {request.neutralize!r}")
        if request.combination not in ("", "equal", "ic_weighted"):
            raise ValueError(f"unknown factor combination: {request.combination!r}")
        if not math.isfinite(request.min_volume) or request.min_volume < 0:
            raise ValueError("min_volume must be a non-negative finite number")
        if not math.isfinite(request.min_open_interest) or request.min_open_interest < 0:
            raise ValueError("min_open_interest must be a non-negative finite number")
        if not math.isfinite(request.cost_bps) or request.cost_bps < 0:
            raise ValueError("cost_bps must be a non-negative finite number")
        admitted = AdmittedFactor(evaluation=request)
        tables = ("daily", "minutes") if is_minutes else ("daily",)
        admitted.pinned.dataset_version = self.data_version(version or request.dataset_version, tables)
        if request.symbols and (not request.first_day or not request.last_day):
            exchanges = frozenset(s.split("/")[0] for s in request.symbols if s)
            cache_key = (admitted.pinned.dataset_version, exchanges, is_minutes)
            if span_cache is not None and cache_key in span_cache:
                found = span_cache[cache_key]
            else:
                _, found, _ = self.stored_contracts(
                    pinned=admitted.pinned.dataset_version,
                    exchanges=set(exchanges),
                    include_daily=not is_minutes,
                    include_names=False,
                )
                if span_cache is not None:
                    span_cache[cache_key] = found
            first, last = lab_data.stored_span(found, request.symbols, is_minutes)
            if not admitted.evaluation.first_day:
                admitted.evaluation.first_day = first
            if not admitted.evaluation.last_day:
                admitted.evaluation.last_day = last
        admitted.source, revision = self.copy_source(
            request.repository,
            f"factor-{request.id}",
            f"factors/{request.factor.partition('.')[0]}.py",
        )
        try:
            for extra in (*request.extra_factors, *request.orthogonalize_against):
                repository.snapshot(
                    Path(request.repository),
                    Path(admitted.source),
                    f"factors/{extra.factor.partition('.')[0]}.py",
                )
        except Exception:
            shutil.rmtree(admitted.source, True)
            raise
        admitted.pinned.commit, admitted.pinned.changes = revision.commit, revision.changes
        return admitted

    def factor_path(self, identity):
        return self.directory / "factors" / f"{identity}.binpb"

    def save_factor(self, admitted, result):
        modules = []
        for fid in [admitted.evaluation.factor, *(e.factor for e in admitted.evaluation.extra_factors)]:
            mod = fid.partition(".")[0]
            if mod not in modules:
                modules.append(mod)
        result.id = admitted.evaluation.id
        result.evaluation.CopyFrom(admitted.evaluation)
        result.code = "\n\n".join(
            (Path(admitted.source) / "factors" / f"{mod}.py").read_text() for mod in modules
        )
        result.evaluated_ms = int(datetime.datetime.now().timestamp() * 1000)
        write_durably(self.factor_path(result.id), result.SerializeToString())

    def factor_results(self):
        results = []
        for path in (self.directory / "factors").glob("*.binpb"):
            result = FactorResult()
            result.ParseFromString(path.read_bytes())
            del (
                result.days[:],
                result.development_horizons[:],
                result.correlations[:],
            )
            results.append(result)
        return sorted(results, key=lambda item: item.evaluated_ms, reverse=True)

    def factor_result(self, identity):
        path = self.factor_path(identity)
        if not IDENTITY.fullmatch(identity) or not path.exists():
            raise ValueError(f"no factor result {identity}")
        result = FactorResult()
        result.ParseFromString(path.read_bytes())
        return result

    async def on_list_factor_results(self, _, result):
        result.results.extend(await self.read(self.factor_results))

    async def on_get_factor_result(self, request, result):
        result.CopyFrom(await self.read(self.factor_result, request.id))

    def pin_backtest(self, request, version="", resolve_dates=True):
        """The run with the research dataset version it reads."""
        tables = ("daily",) if request.period == Period.PERIOD_DAY else ("daily", "minutes")
        admitted = AdmittedRun(backtest=request)
        admitted.pinned.dataset_version = self.data_version(version or request.dataset_version, tables)
        if resolve_dates and request.symbols and (not request.first_day or not request.last_day):
            is_minutes = request.period != Period.PERIOD_DAY
            exchanges = {s.split("/")[0] for s in request.symbols if s}
            _, found, _ = self.stored_contracts(
                pinned=admitted.pinned.dataset_version,
                exchanges=exchanges,
                include_daily=not is_minutes,
                include_names=False,
            )
            first, last = lab_data.stored_span(found, request.symbols, is_minutes)
            if not admitted.backtest.first_day:
                admitted.backtest.first_day = first
            if not admitted.backtest.last_day:
                admitted.backtest.last_day = last
        return admitted

    async def on_get_dataset_summary(self, _, result):
        def read_summary():
            if self.warehouse is None:
                raise WarehouseError("not_found", "no Warehouse is configured")
            with Client(self.warehouse.selected()) as client:
                return client.call("get_dataset_summary")

        result.CopyFrom(await self.read(read_summary))

    def chart_bars(self, request):
        exchange = request.contract.split("/")[0]
        period = PERIODS.get(request.period)
        if period is None:
            raise ValueError("a chart needs a period")
        warehouse = self.dataset()
        with warehouse:
            version = (
                warehouse.version(request.dataset_version)
                if request.dataset_version
                else warehouse.current()
            )
            if period in chart.CALENDAR:
                rows = warehouse.query(
                    version,
                    """
                    select day, open, high, low, close, volume from daily
                    where contract = ? order by day""",
                    ("daily",),
                    (request.contract,),
                    exchange=exchange,
                )
                return version, chart.calendar_bars(rows, period)
            rows = warehouse.query(
                version,
                """
                select day, start_ms, partial, open, high, low, close, volume from minutes
                where contract = ? order by start_ms""",
                ("minutes",),
                (request.contract,),
                contract=request.contract,
            )
        return version, chart.minute_bars(rows, period, request.contract)

    async def on_get_chart_bars(self, request, result):
        version, bars = await self.read(self.chart_bars, request)
        result.dataset_version = version.identity
        for bar, indicator in zip(bars, chart.macd(bar["close"] for bar in bars)):
            item = result.bars.add(
                end_ms=bar["time_ms"],
                trading_day=bar["trading_day"].isoformat(),
                partial=bar["partial"],
                **{name: decimal(bar[name]) for name in ("open", "high", "low", "close", "volume")},
            )
            if indicator:
                item.macd_diff, item.macd_signal, item.macd_histogram = indicator

    def stored_contracts(self, only="", pinned="", exchanges=None, include_daily=True, include_names=True):
        warehouse = self.dataset()
        with warehouse:
            version = warehouse.version(pinned) if pinned else warehouse.current()
            found = {}
            if include_daily:
                for contract, coverage in warehouse.daily_coverage(version, only, exchanges).items():
                    found.setdefault(contract, {})["daily"] = coverage
            for contract, coverage in version.minute_coverage(only).items():
                found.setdefault(contract, {})["minutes"] = coverage
            names = {}
            if include_names:
                name_exchanges = (
                    [only.split("/")[0]] if only else (sorted(exchanges) if exchanges else [""])
                )
                for exchange in name_exchanges:
                    names.update(
                        warehouse.query(
                            version,
                            "select contract, name from contracts",
                            ("contracts",),
                            exchange=exchange,
                        )
                    )
        return version, found, names

    async def on_list_stored_contracts(self, request, result):
        version, found, names = await self.read(
            self.stored_contracts, request.contract, request.dataset_version
        )
        result.dataset_version = version.identity
        for contract in sorted(found):
            item = result.contracts.add(contract=contract, name=names.get(contract) or "")
            for table, coverage in (("daily", item.daily), ("minutes", item.minutes)):
                if table in found[contract]:
                    coverage.first_day, coverage.last_day, coverage.days = found[contract][table]

    async def on_list_strategies(self, request, result):
        result.CopyFrom(await asyncio.to_thread(repository.list_strategies, request.path))

    async def on_read_source(self, request, result):
        result.CopyFrom(repository.read_source(Path(request.repository), request.path))

    async def on_save_source(self, request, _):
        repository.write_source(
            Path(request.source.repository), request.source.path, request.content, request.create
        )

    async def on_delete_source(self, request, _):
        repository.delete_source(Path(request.repository), request.path)

    async def _acquire_worker(self, pool_map: dict, key: str, module: str, cwd: str) -> _PooledWorker:
        return await pool.acquire_worker(pool_map, key, module, self.directory, cwd)

    async def _close_idle_workers(self, pool_map: dict, key: str, *, force: bool = False):
        await pool.close_idle_workers(pool_map, key, force=force)

    async def launch_factor(self, admitted, batch_id: str | None = None):
        """Starts the child of an AdmittedFactor asynchronously, reusing a pooled worker in batches."""
        identity = admitted.evaluation.id
        if batch_id is not None:
            pooled = None
            try:
                pooled = await self._acquire_worker(
                    self.factor_workers, batch_id, "asterion_lab.factor", admitted.source
                )
                pooled.reset_tail()
                await worker.async_write_frame(pooled.process.stdin, admitted.SerializeToString())
            except Exception:
                if pooled is not None:
                    pooled.kill_and_close()
                await asyncio.to_thread(shutil.rmtree, admitted.source, True)
                raise
            self.factors[identity] = pooled
            self.track_recording(identity, self.watch_pooled_factor(batch_id, admitted, pooled))
            self.log.write("info", MODULE, "factor.started", factor=identity)
            return
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                *worker.command("asterion_lab.factor"),
                str(self.directory),
                cwd=admitted.source,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            process.stdin.write(admitted.SerializeToString())
            process.stdin.close()
        except Exception:
            if process is not None:
                if process.returncode is None:
                    process.kill()
                await process.communicate()
            await asyncio.to_thread(shutil.rmtree, admitted.source, True)
            raise
        self.factors[identity] = process
        self.track_recording(identity, self.watch_factor(admitted, process))
        self.log.write("info", MODULE, "factor.started", factor=identity)

    async def watch_pooled_factor(self, batch_id: str, admitted, pooled: _PooledWorker):
        identity = admitted.evaluation.id
        frame = None
        try:
            frame = await worker.async_read_frame(pooled.process.stdout)
        except (asyncio.IncompleteReadError, EOFError, OSError):
            frame = None
        state, message = "failed", ""
        reusable = False
        try:
            if frame is None:
                await pooled.process.wait()
                await pooled.drain_task
                code = pooled.process.returncode
                error_text = pooled.error_text()
                if code is not None and code < 0:
                    state, message = "interrupted", "cancelled"
                    await asyncio.to_thread(shutil.rmtree, admitted.source, True)
                    self.log.write("info", MODULE, "factor.cancelled", factor=identity)
                else:
                    lines = error_text.splitlines()
                    message = lines[-1] if lines else f"factor exited with {code}"
                    await asyncio.to_thread(shutil.rmtree, admitted.source, True)
                    self.log.write(
                        "warning",
                        MODULE,
                        "factor.failed",
                        factor=identity,
                        exit_code=code,
                        stack=error_text,
                    )
            elif frame and frame[0] == 0:
                reusable = pooled.alive()
                result = FactorResult()
                result.ParseFromString(frame[1:])
                await self.read(self.save_factor, admitted, result)
                state = "succeeded"
                self.log.write("info", MODULE, "factor.finished", factor=identity)
            else:
                reusable = pooled.alive()
                message = frame[1:].decode(errors="replace").strip() if frame else "factor failed"
                await asyncio.to_thread(shutil.rmtree, admitted.source, True)
                self.log.write(
                    "warning",
                    MODULE,
                    "factor.failed",
                    factor=identity,
                    stack=pooled.error_text(),
                )
        except Exception as failure:
            state, message = "failed", str(failure)
            await asyncio.to_thread(shutil.rmtree, admitted.source, True)
            self.log.write("error", MODULE, "factor.record_failed", factor=identity, message=message)
        finally:
            has_more = any(item[0] == batch_id for item in self.factor_waiting)
            if reusable and has_more:
                self.factor_workers.setdefault(batch_id, []).append(pooled)
            elif frame is not None:
                await pooled.close_and_wait()
            self.factors.pop(identity, None)
            await self.pump()
            if not any(item[0] == batch_id for item in self.factor_waiting):
                await self._close_idle_workers(self.factor_workers, batch_id)
            self._complete_factor_activity(identity, state, message)

    async def watch_factor(self, admitted, process):
        identity = admitted.evaluation.id

        async def read_all(stream):
            chunks = []
            while chunk := await stream.read(65536):
                chunks.append(chunk)
            return b"".join(chunks)

        async def tail(stream):
            kept = b""
            while chunk := await stream.read(65536):
                kept = (kept + chunk)[-65536:]
            return kept

        output, raw_error = await asyncio.gather(read_all(process.stdout), tail(process.stderr))
        error_text = raw_error.decode(errors="replace").strip()
        await process.wait()
        code = process.returncode
        state, message = "failed", ""
        try:
            if code == 0:
                result = FactorResult()
                result.ParseFromString(output)
                await self.read(self.save_factor, admitted, result)
                state = "succeeded"
                self.log.write("info", MODULE, "factor.finished", factor=identity)
            elif code < 0:
                state, message = "interrupted", "cancelled"
                await asyncio.to_thread(shutil.rmtree, admitted.source, True)
                self.log.write("info", MODULE, "factor.cancelled", factor=identity)
            else:
                lines = error_text.splitlines()
                message = lines[-1] if lines else f"factor exited with {code}"
                await asyncio.to_thread(shutil.rmtree, admitted.source, True)
                self.log.write(
                    "warning",
                    MODULE,
                    "factor.failed",
                    factor=identity,
                    exit_code=code,
                    stack=error_text,
                )
        except Exception as failure:
            state, message = "failed", str(failure)
            await asyncio.to_thread(shutil.rmtree, admitted.source, True)
            self.log.write("error", MODULE, "factor.record_failed", factor=identity, message=message)
        finally:
            self.factors.pop(identity, None)
            self._complete_factor_activity(identity, state, message)
            await self.pump()

    async def on_start_factor(self, request, _):
        admitted = await self.read(self.pin_factor, request)
        self.activity[request.id] = dict(
            id=request.id,
            kind="factor",
            session_id=request.research.session_id,
            strategy=factor_label(request),
            symbols=list(admitted.evaluation.symbols),
            total=1,
            started_ms=int(time.time() * 1000),
        )
        try:
            await self.launch_factor(admitted)
        except Exception:
            self.activity.pop(request.id, None)
            raise

    def pin_factor_batch(self, request):
        if not IDENTITY.fullmatch(request.id) or self.task_id_active(request.id):
            raise ValueError("factor batch id is invalid or already used")
        if not request.evaluations:
            raise ValueError("a factor batch requires one or more evaluations")
        if any(item.HasField("research") for item in request.evaluations):
            raise ValueError("submit registered factor evaluations individually")
        versions = {item.dataset_version for item in request.evaluations if item.dataset_version}
        if len(versions) > 1:
            raise ValueError("a factor batch uses one dataset version")
        seen = set()
        for item in request.evaluations:
            if item.id in seen:
                raise ValueError("factor batch contains duplicate evaluation ids")
            seen.add(item.id)
        needs_minutes = any(
            item.period not in (Period.PERIOD_UNSPECIFIED, Period.PERIOD_DAY)
            for item in request.evaluations
        )
        version = self.data_version(next(iter(versions), ""), ("daily", "minutes") if needs_minutes else ("daily",))
        admitted_list, span_cache = [], {}
        try:
            for item in request.evaluations:
                admitted_list.append(self.pin_factor(item, version=version, span_cache=span_cache))
        except Exception:
            for admitted in admitted_list:
                shutil.rmtree(admitted.source, True)
            raise
        return admitted_list

    async def on_start_factor_batch(self, request, _):
        admitted_list = await self.read(self.pin_factor_batch, request)
        limit = min(request.processes, os.cpu_count() or 1) if request.processes else self.processes
        self.activity[request.id] = dict(
            id=request.id,
            kind="factor_batch",
            strategy="",
            symbols=list(admitted_list[0].evaluation.symbols),
            total=len(admitted_list),
            started_ms=int(time.time() * 1000),
        )
        self.factor_batches[request.id] = dict(done=0, succeeded=0, failed=0, interrupted=0, error="")
        for admitted in admitted_list:
            self.factor_task[admitted.evaluation.id] = request.id
            self.factor_waiting.append((request.id, admitted, limit))
        await self.start_waiting()

    async def on_cancel_factor(self, request, _):
        if request.id in self.factors:
            self.factors[request.id].terminate()
            return
        if request.id not in self.factor_batches:
            raise ValueError("no such factor evaluation is running")
        kept = collections.deque()
        dropped = []
        for item in self.factor_waiting:
            if item[0] == request.id:
                dropped.append(item[1])
            else:
                kept.append(item)
        self.factor_waiting = kept
        for admitted in dropped:
            self.factor_task.pop(admitted.evaluation.id, None)
            await asyncio.to_thread(shutil.rmtree, admitted.source, True)
        await self._close_idle_workers(self.factor_workers, request.id, force=True)
        running_members = [
            fid for fid, bid in list(self.factor_task.items()) if bid == request.id and fid in self.factors
        ]
        for fid in running_members:
            self.factors[fid].terminate()
        if not running_members:
            meta = self.activity.pop(request.id, None)
            stats = self.factor_batches.pop(request.id, None)
            if meta is not None and stats is not None:
                info = self._factor_batch_info(request.id, meta, stats, 0, 0)
                if info["state"] == "running":
                    info["state"] = "interrupted"
                info["finished_ms"] = int(time.time() * 1000)
                self._record_recent(info)

    async def on_get_run_report(self, request, reply):
        """QuantStats figures of a finished run, computed in a child process."""
        if not IDENTITY.fullmatch(request.id):
            raise ValueError("run id is invalid")
        try:
            output = await worker.output(
                "asterion_lab.report", str(self.directory), request.id, timeout=REPORT_SECONDS
            )
        except TimeoutError:
            raise ValueError(f"QuantStats took longer than {REPORT_SECONDS} s")
        result = json.loads(output)
        reply.quantstats_version = result["version"]
        reply.figures.update(result["figures"])

    def pin_reconcile(self, request):
        if request.trading_connection and (request.steps or request.recorded_bars or request.live_fills
                or request.initial_positions or request.day_accounts or request.strategy_orders
                or request.HasField("opening_account") or request.HasField("publication") or request.account_id):
            raise ValueError("paired reconciliation reads its evidence directly from Trading")
        if not request.trading_connection and (not request.HasField("instance") or not request.steps):
            raise ValueError("reconciliation requires a strategy instance and recorded steps")
        period = PERIODS.get(request.instance.period)
        if not request.trading_connection and period != "day" and period not in chart.MINUTES:
            raise ValueError("unsupported strategy period")
        tables = ("daily",) if request.trading_connection or period == "day" else ("daily", "minutes")
        admitted = ReconcileLive()
        admitted.CopyFrom(request)
        admitted.dataset_version = self.data_version(request.dataset_version, tables)
        return admitted

    async def on_reconcile_live(self, request, reply):
        admitted = await self.read(self.pin_reconcile, request)

        async def run(timeout):
            output = await worker.output(
                "asterion_lab.reconcile", "--rpc", str(self.directory),
                *(("--terminal-data", str(self.warehouse.directory)) if self.warehouse else ()),
                input=admitted.SerializeToString(), timeout=timeout,
            )
            return ReconcileResult.FromString(output)

        if admitted.trading_connection:
            if self.warehouse is None:
                raise ValueError("a paired Trading connection requires Terminal data")

            async def replay():
                result = await run(None)
                return await self.read(json.loads, result.report)

            async with self.admission:
                if self.reconciliation:
                    _, previous = self.reconciliation
                    previous.cancel()
                    await asyncio.gather(previous, return_exceptions=True)
                reply.report_id = uuid.uuid4().hex
                self.reconciliation = (reply.report_id, asyncio.create_task(replay()))
            return
        try:
            reply.CopyFrom(await run(REPORT_SECONDS))
        except TimeoutError:
            raise ValueError(f"reconciliation took longer than {REPORT_SECONDS} s")

    async def on_get_reconcile_page(self, request, reply):
        if not self.reconciliation or request.report_id != self.reconciliation[0]:
            raise ValueError("reconciliation report is no longer open")
        task = self.reconciliation[1]
        reply.report_id = request.report_id
        await asyncio.wait([task], timeout=15)
        if task.cancelled():
            raise ValueError("reconciliation report was replaced")
        if not task.done():
            return
        report = task.result()
        totals = {key: len(value) for key, value in report.items() if isinstance(value, list)}
        reply.pages = max(1, (max(totals.values(), default=0) + 49) // 50)
        if request.page >= reply.pages:
            raise ValueError("reconciliation page out of range")
        start = request.page * 50
        reply.ok = report["ok"]
        reply.report = json.dumps({**report, "totals": totals, **{
            key: report[key][start:start + 50] for key in totals}}, ensure_ascii=False)

    def check_run_id(self, identity):
        if (
            not IDENTITY.fullmatch(identity)
            or self.task_id_active(identity)
            or self.runs.used(identity)
        ):
            raise ValueError("run id is invalid or already used")

    async def checked_run(self, request):
        """A run that can start: an unused id, valid settings, a Git work tree."""
        self.check_run_id(request.id)
        backtest.config_of(AdmittedRun(backtest=request))
        root = Path(request.repository)
        if not root.is_absolute() or not root.is_dir():
            raise ValueError(f"strategy repository is not a directory: {root}")
        await asyncio.to_thread(lambda: repository.revision(repository.checked(root)))

    def copy_source(self, root, name, entry, *others):
        """A copy of the code `entry` needs for one admission alone, and the
        repository's revision."""
        (self.directory / "sources").mkdir(exist_ok=True)
        destination = Path(tempfile.mkdtemp(prefix=f"{name}-", dir=self.directory / "sources"))
        try:
            taken = repository.snapshot(Path(root), destination, entry)
            for path in others:
                repository.snapshot(Path(root), destination, path)
        except Exception:
            shutil.rmtree(destination)
            raise
        return str(destination), taken

    def with_source(self, admitted, name, others=()):
        """The run with its strategy's code, and that of `others`, copied for it alone."""
        entries = [f"strategies/{strategy.partition('.')[0]}.py" for strategy in (admitted.backtest.strategy, *others)]
        admitted.source, taken = self.copy_source(admitted.backtest.repository, name, *entries)
        admitted.pinned.commit, admitted.pinned.changes = taken.commit, taken.changes
        return admitted

    async def launch(self, request, module="asterion_lab.backtest", source=None):
        """Starts the child of an AdmittedRun, or with `source` of a RollingRun."""
        identity = request.id if source else request.backtest.id
        config = backtest.config_of(request.base if source else request)
        plan = backtest.plan(config, config.dataset_version)
        if source:
            members = await self.read(self.runs.sweep, request.sweep_id)
            plan = rolling.plan(
                config,
                config.dataset_version,
                request.sweep_id,
                members,
                request.walk_forward.training_days,
                request.walk_forward.validation_days,
                [],
                request.walk_forward.embargo_days,
                request.walk_forward.objective,
                request.walk_forward.anchored,
            )
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                *worker.command(module),
                str(self.directory),
                cwd=source or request.source,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            process.stdin.write(request.SerializeToString())
            process.stdin.close()
        except Exception as error:
            if process is not None:
                if process.returncode is None:
                    process.kill()
                await process.communicate()
            self.finish_child(identity, plan, "failed", str(error))
            raise
        self.backtests[identity] = process
        started = asyncio.get_running_loop().create_future()
        self.track_recording(identity, self.watch(identity, process, started, plan))
        self.log.write("info", MODULE, "backtest.started", run=identity)
        return started

    def track_recording(self, identity, watch):
        task = asyncio.create_task(watch)
        self.recording[identity] = task
        task.add_done_callback(lambda _: self.recording.pop(identity, None))

    @staticmethod
    def kill_worker(proc):
        child = proc.process if isinstance(proc, _PooledWorker) else proc
        if child.returncode is None:
            child.kill()

    def stop_workers(self):
        for proc in (*self.backtests.values(), *self.factors.values()):
            self.kill_worker(proc)
        self.runs.interrupt(self.backtests)

    async def pump(self):
        async with self.admission:
            await self.start_waiting()

    async def launch_pooled_backtest(self, sweep_id: str, request):
        """Dispatches one sweep AdmittedRun onto a pooled worker process."""
        identity = request.backtest.id
        config = backtest.config_of(request)
        plan = backtest.plan(config, config.dataset_version)
        pooled = None
        try:
            pooled = await self._acquire_worker(
                self.sweep_workers, sweep_id, "asterion_lab.backtest", request.source
            )
            pooled.reset_tail()
            await worker.async_write_frame(pooled.process.stdin, request.SerializeToString())
        except Exception as error:
            if pooled is not None:
                pooled.kill_and_close()
            self.finish_child(identity, plan, "failed", str(error))
            raise
        self.backtests[identity] = pooled
        self.track_recording(identity, self.watch_pooled_backtest(sweep_id, identity, pooled, plan))
        self.log.write("info", MODULE, "backtest.started", run=identity)

    async def watch_pooled_backtest(self, sweep_id: str, identity: str, pooled: _PooledWorker, plan):
        async def next_frame():
            try:
                return await worker.async_read_frame(pooled.process.stdout)
            except (asyncio.IncompleteReadError, EOFError, OSError):
                return None

        frame = await next_frame()
        if frame == b"S":
            frame = await next_frame()
        reusable = False
        final_state, final_error = "failed", ""
        try:
            if frame is None:
                await pooled.process.wait()
                await pooled.drain_task
                code = pooled.process.returncode
                error = pooled.error_text()
                message = "cancelled" if (code is not None and code < 0) else (
                    error or f"exited with {code} before completing its run"
                )
                state = self.finish_child(
                    identity, plan, "interrupted" if (code is not None and code < 0) else "failed", message
                )
                final_state = state
                final_error = "" if state == "succeeded" else message
                if state == "succeeded":
                    self.log.write("info", MODULE, "backtest.finished", run=identity)
                else:
                    self.log.write(
                        "warning", MODULE, "backtest.failed", run=identity, exit_code=code, stack=error
                    )
            elif frame == b"D":
                reusable = pooled.alive()
                state = self.finish_child(identity, plan, "failed", "completed without result")
                final_state = state
                final_error = "" if state == "succeeded" else "completed without result"
                self.log.write("info", MODULE, "backtest.finished", run=identity)
            else:
                reusable = pooled.alive()
                message = frame[1:].decode(errors="replace").strip() if frame else "backtest failed"
                state = self.finish_child(identity, plan, "failed", message)
                final_state = state
                final_error = "" if state == "succeeded" else message
                self.log.write(
                    "warning",
                    MODULE,
                    "backtest.failed",
                    run=identity,
                    stack=pooled.error_text(),
                )
        except Exception as failure:
            final_state, final_error = "failed", str(failure)
            self.log.write("error", MODULE, "backtest.record_failed", run=identity, message=final_error)
        finally:
            has_more = any(item[0] == sweep_id for item in self.waiting) or sweep_id in self.bayes
            if reusable and has_more:
                self.sweep_workers.setdefault(sweep_id, []).append(pooled)
            elif frame is not None:
                await pooled.close_and_wait()
            del self.backtests[identity]
            await self.pump()
            if not any(item[0] == sweep_id for item in self.waiting) and sweep_id not in self.bayes:
                await self._close_idle_workers(self.sweep_workers, sweep_id)
            await self._complete_activity(identity, final_state, final_error)

    async def start_waiting(self):
        """Starts waiting runs while fewer than the allowed number run, advances
        active Bayesian optimization sweeps between waves, and starts a sweep's
        rolling validation once all its candidates have ended.
        Called with the admission lock held."""
        while True:
            while self.waiting and len(self.backtests) + len(self.factors) < self.waiting[0][2]:
                sweep_id, run, _ = self.waiting[0]
                try:
                    await self.launch_pooled_backtest(sweep_id, run)
                except Exception as error:
                    self.log.write(
                        "error", MODULE, "backtest.not_started", run=run.backtest.id, message=str(error)
                    )
                self.waiting.popleft()

            while (
                self.factor_waiting
                and len(self.backtests) + len(self.factors) < self.factor_waiting[0][2]
            ):
                batch_id, admitted, _ = self.factor_waiting.popleft()
                try:
                    await self.launch_factor(admitted, batch_id=batch_id)
                except Exception as error:
                    self.log.write(
                        "error",
                        MODULE,
                        "factor.not_started",
                        factor=admitted.evaluation.id,
                        message=str(error),
                    )
                    self._complete_factor_activity(admitted.evaluation.id, "failed", str(error))

            advanced = False
            for sweep, bayes in list(self.bayes.items()):
                if bayes.advancing:
                    continue
                if any(item[0] == sweep for item in self.waiting):
                    continue
                if any(self.run_task.get(r) == sweep for r in self.backtests):
                    continue
                bayes.advancing = True
                try:
                    rows = await self.read(self.runs.sweep, sweep)
                    sweeps.observe_bayes_rows(rows, bayes)
                    remaining = bayes.max_trials - len(bayes.tried)
                    if remaining <= 0:
                        if sweep in self.rolling:
                            self.rolling[sweep].candidates = bayes.next_index
                        del self.bayes[sweep]
                        await self._close_idle_workers(self.sweep_workers, sweep)
                        continue
                    wave = min(bayes.limit, remaining)
                    next_combos = await asyncio.to_thread(
                        optimize.gp_suggest,
                        bayes.axis_coords,
                        list(bayes.observed.items()),
                        wave,
                        tried=bayes.tried,
                        seed=bayes.seed + len(bayes.tried),
                    )
                    if not next_combos:
                        if sweep in self.rolling:
                            self.rolling[sweep].candidates = bayes.next_index
                        del self.bayes[sweep]
                        await self._close_idle_workers(self.sweep_workers, sweep)
                        continue
                    offset, new_runs, new_planned = sweeps.materialize_bayes_wave(
                        sweep, bayes, next_combos
                    )
                    await asyncio.to_thread(self.runs.append_sweep, sweep, offset, new_planned)
                    for run in new_runs:
                        self.run_task[run.backtest.id] = sweep
                    self.waiting.extend((sweep, run, bayes.limit) for run in new_runs)
                    advanced = True
                finally:
                    bayes.advancing = False
            if not advanced:
                break

        for sweep, pending in list(self.rolling.items()):
            if sweep in self.bayes:
                continue
            members = {f"{sweep}-{n}" for n in range(pending.candidates)}
            if (
                pending.starting
                or any(item[0] == sweep for item in self.waiting)
                or members & set(self.backtests)
            ):
                continue
            # Kept until its process runs, so the sweep never looks finished before.
            pending.starting = True
            try:
                states = {row["state"] for row in await self.read(self.runs.sweep, sweep)}
                if states != {"succeeded"}:
                    self.log.write(
                        "warning",
                        MODULE,
                        "rolling.skipped",
                        sweep=sweep,
                        message="not every candidate succeeded",
                    )
                else:
                    await self.launch(
                        pending.request, "asterion_lab.rolling", pending.request.base.source
                    )
            except Exception as error:
                self.log.write(
                    "error", MODULE, "backtest.not_started", run=pending.request.id, message=str(error)
                )
            finally:
                del self.rolling[sweep]

    async def on_start_backtest(self, request, _):
        await self.checked_run(request)
        admitted = await self.read(self.pin_backtest, request)
        admitted = await asyncio.to_thread(self.with_source, admitted, f"run-{request.id}")
        await self.start_admitted_backtest(admitted, request.research.session_id)

    def research_replay(self, used):
        row = self.runs.get(used["run_id"])
        if row is None or row["state"] != "succeeded":
            raise ValueError("a research replay requires a successful development run")
        if row["started_ns"] != used["started_ns"]:
            raise ValueError("development record has changed")
        if not row["end_day"] < used["first_day"] <= used["last_day"]:
            raise ValueError("holdout must follow development")
        admitted = self.copy_run(row, used["replay_id"], row["dataset_version"])
        admitted.backtest.last_day = used["last_day"]
        admitted.backtest.holdout_day = used["first_day"]
        return admitted

    def frozen_run(self, row, identity, version):
        admitted = AdmittedRun()
        bt = admitted.backtest
        bt.id, bt.strategy = identity, row["strategy"]
        record = self.runs.record(row["id"])
        if record["started_ns"] != row["started_ns"] or "rolling" in record["statistics"]:
            raise ValueError("the frozen run record has changed or is a rolling selector")
        bt.repository = record["strategy"]["repository"]
        bt.first_day, bt.last_day = row["begin_day"], row["end_day"]
        bt.symbols.extend(row["symbols"])
        bt.period = next(k for k, v in PERIODS.items() if str(v) == row["period"].removesuffix("m"))
        parameters(bt.params, record["params"])
        wire.run_settings(bt, row["settings"])
        admitted.pinned.dataset_version = version
        admitted.pinned.commit, admitted.pinned.changes = row["commit"], row["changes"]
        admitted.source = str(self.frozen_source(row))
        return admitted

    def copy_frozen_source(self, admitted, name):
        source = Path(admitted.source)
        admitted.source = tempfile.mkdtemp(prefix=f"{name}-", dir=source.parent)
        try:
            shutil.copytree(source, admitted.source, dirs_exist_ok=True)
        except OSError:
            shutil.rmtree(admitted.source)
            raise
        return admitted

    def copy_run(self, row, identity, version):
        return self.copy_frozen_source(self.frozen_run(row, identity, version), f"run-{identity}")

    async def on_rerun_backtest(self, request, _):
        self.check_run_id(request.id)
        row = await self.read(self.runs.get, request.original_id)
        if not row or row["state"] != "failed":
            raise ValueError("a failed strategy backtest is required")
        if not request.dataset_version:
            raise ValueError("a fixed dataset version is required")
        tables = ("daily",) if row["period"] == "day" else ("daily", "minutes")
        version = await self.read(self.data_version, request.dataset_version, tables)
        admitted = await self.read(self.copy_run, row, request.id, version)
        admitted.original_id = request.original_id
        await self.start_admitted_backtest(admitted)

    async def on_start_research_replay(self, request, _):
        # Concurrent audit readers resume the single run allocated by the ledger.
        ledger = self._open_ledger()
        if ledger is None:
            raise ValueError("no holdout admission for this replay")
        used = ledger.authorized_replay(request.id)
        if await self.read(self.runs.get, request.id) is not None:
            return
        self.check_run_id(request.id)
        await self.start_admitted_backtest(await self.read(self.research_replay, used), used["session_id"])

    async def start_admitted_backtest(self, admitted, session_id=None):
        request = admitted.backtest
        self.activity[request.id] = dict(
            id=request.id,
            kind="backtest",
            session_id=session_id,
            strategy=request.strategy,
            symbols=list(admitted.backtest.symbols),
            total=1,
            started_ms=int(time.time() * 1000),
            has_rolling=False,
        )
        # Accepted once recorded: whoever asked can read the run at once.
        try:
            started = await self.launch(admitted)
        except Exception:
            self.activity.pop(request.id, None)
            raise
        error = await asyncio.shield(started)
        if error:
            raise ValueError(error)

    async def start_capacity_curve(self, request, result):
        if request.HasField("base"):
            raise ValueError("capacity curves use the source run's frozen settings")
        curve = request.capacity_curve
        row = await self.read(self.runs.get, curve.run_id)
        if not row or row["state"] != "succeeded":
            raise ValueError("capacity curves require a successful strategy run")
        default_flow = 1
        if curve.HasField("research"):
            sid, hid = curve.research.session_id, curve.research.hypothesis_id
            with closing(ResearchLedger(self.directory)) as ledger:
                own = {t["id"]: t["kind"] for t in ledger.trials(sid)
                       if t["hypothesis_id"] == hid and t["state"] == "admitted"}
                if own.get(row["id"]) != "run" and own.get(row["sweep"]) != "sweep":
                    raise ValueError("capacity source is outside this hypothesis's development runs")
                if ledger.get_session_summary(sid)["dataset_version"] != row["dataset_version"]:
                    raise ValueError("capacity source differs from the registered dataset")
                default_flow = ledger.get_hypothesis(hid)["plan"]["competing_flow_multiple"]
        base = await self.read(self.frozen_run, row, request.id, row["dataset_version"])
        base.original_id = row["id"]
        bt = base.backtest
        if bt.holdout_day:
            before = (datetime.date.fromisoformat(bt.holdout_day) - datetime.timedelta(days=1)).isoformat()
            if before < bt.first_day:
                raise ValueError("capacity curves require a development window before the holdout")
            bt.last_day = min(bt.last_day, before) if bt.last_day else before
            bt.ClearField("holdout_day")
        if not curve.deposits:
            for amount in ("50000", "100000", "300000", "1000000"):
                curve.deposits.add(text=amount)
        if not curve.competing_flow_multiples:
            curve.competing_flow_multiples.extend([1, 10, 100, default_flow, bt.competing_flow_multiple])
        if not request.slippage_ticks:
            request.slippage_ticks.extend([1, 2, bt.slippage_ticks])
        request.base.CopyFrom(bt)
        submit = partial(self.on_start_sweep, base=base, capacity=(row["id"], row["started_ns"], wire.text(bt.deposit.text)))
        if curve.HasField("research"):
            request.base.research.CopyFrom(curve.research)
            await self.start_research_trial("start_sweep", request, request.base, submit, result)
        else:
            await submit(request, result)

    async def on_start_sweep(self, request, _, base=None, capacity=None):
        if self.task_id_active(request.id):
            raise ValueError("sweep id is invalid or already used")
        frozen = base is not None
        parsed = sweeps.validate_sweep(request, self.waiting)
        symbols, batch, slippages = parsed["symbols"], parsed["batch"], parsed["slippages"]
        if not frozen:
            base = await self.read(self.pin_backtest, request.base, "", not symbols)
        is_minutes = request.base.period != Period.PERIOD_DAY
        found = None
        if symbols and (not request.base.first_day or not request.base.last_day):
            exchanges = {s.split("/")[0] for s in symbols if s}
            _, found, _ = await self.read(
                self.stored_contracts,
                "",
                base.pinned.dataset_version,
                exchanges,
                not is_minutes,
                False,
            )
        limit = min(request.processes, os.cpu_count() or 1) if request.processes else self.processes
        runs, planned, bayes_state = sweeps.plan_runs(request, base, found, limit, parsed)
        for run in runs:
            self.check_run_id(run.backtest.id)
            backtest.config_of(run)
        rolling_run = sweeps.build_rolling_run(request, base, runs, bayes_state)
        if rolling_run is not None:
            self.check_run_id(rolling_run.id)
        if frozen:
            await asyncio.to_thread(self.copy_frozen_source, base, f"sweep-{request.id}")
        else:
            base = await asyncio.to_thread(self.with_source, base, f"sweep-{request.id}", [item.strategy for item in batch])
        for run in runs:
            run.source = base.source
            run.pinned.CopyFrom(base.pinned)
        if rolling_run is not None:
            rolling_run.base.CopyFrom(base)
        try:
            await asyncio.to_thread(self.runs.plan_sweep, request.id, planned, capacity)
        except Exception:
            await asyncio.to_thread(shutil.rmtree, base.source)
            raise
        kind = "capacity" if frozen else "batch" if batch else "slippage" if slippages else "sweep"
        total_planned = bayes_state.max_trials if bayes_state else len(runs)
        self.activity[request.id] = dict(
            id=request.id,
            kind=kind,
            session_id=request.base.research.session_id,
            strategy="" if batch else request.base.strategy,
            symbols=list(symbols or request.base.symbols),
            total=total_planned + (1 if rolling_run else 0),
            started_ms=int(time.time() * 1000),
            has_rolling=bool(rolling_run),
        )
        for run in runs:
            self.run_task[run.backtest.id] = request.id
        if bayes_state:
            self.bayes[request.id] = bayes_state
        if rolling_run:
            self.run_task[rolling_run.id] = request.id
            self.rolling[request.id] = sweeps.Rolling(rolling_run, total_planned)
        self.waiting.extend((request.id, run, limit) for run in runs)
        await self.start_waiting()

    async def on_cancel_sweep(self, request, _):
        rows = await self.read(self.runs.sweep, request.id)
        members = {row["id"] for row in rows}
        members.add(f"{request.id}-rolling")
        self.waiting = collections.deque(item for item in self.waiting if item[0] != request.id)
        self.bayes.pop(request.id, None)
        self.rolling.pop(request.id, None)
        await self._close_idle_workers(self.sweep_workers, request.id, force=True)
        running_members = members & set(self.backtests)
        for identity in members - running_members:
            self.run_task.pop(identity, None)
        for identity in running_members:
            self.backtests[identity].terminate()
        if not running_members:
            meta = self.activity.pop(request.id, None)
            if meta is not None:
                info = await self.read(sweeps.sweep_info, self.runs, request.id, meta, 0, 0)
                if info["state"] == "running":
                    info["state"] = "interrupted"
                info["finished_ms"] = int(time.time() * 1000)
                self._record_recent(info)
            if not any(row["state"] for row in rows) and not (meta and meta.get("session_id")):
                await asyncio.to_thread(self.runs.delete, list(members))
                await asyncio.to_thread(self.remove_sources, f"sweep-{request.id}")

    async def on_get_sweep(self, request, reply):
        was_active = request.id in self.activity
        rows = await self.read(self.runs.sweep, request.id)
        if rows[0]["capacity_source"]:
            reply.capacity_curve.run_id = rows[0]["capacity_source"]
            reply.capacity_curve.deposit.text = rows[0]["reference_deposit"]
            reply.capacity_curve.source_available = bool(rows[0]["source_available"])
        waiting = any(item[0] == request.id for item in self.waiting)
        waiting_symbols = {
            item[1].backtest.id: list(item[1].backtest.symbols)
            for item in self.waiting
            if item[0] == request.id
        }
        best = None
        for row in rows:
            item = summary(reply.runs.add(), row)
            if not item.symbols and row["id"] in waiting_symbols:
                item.symbols.extend(waiting_symbols[row["id"]])
            # Only the swept values: they name the run within its sweep.
            item.params.clear()
            parameters(item.params, row["params"])
            sharpe = row["metrics"].get("development_sharpe")
            if not row["capacity_source"] and sharpe is not None and (best is None or sharpe > best[1]):
                best = (row["id"], sharpe)
        reply.selected_id = best[0] if best else ""
        rolling_row = await self.read(self.runs.get, f"{request.id}-rolling")
        if rolling_row:
            summary(reply.rolling, rolling_row)
        members = {row["id"] for row in rows} | {f"{request.id}-rolling"}
        reply.active = bool(
            waiting
            or members & set(self.backtests)
            or request.id in self.rolling
            or request.id in self.bayes
            or (was_active and any(row["state"] in ("", "running") for row in rows))
        )
        if not reply.active:
            for item in reply.runs:
                if item.state == RunState.RUN_STATE_UNSPECIFIED:
                    item.state = RunState.RUN_STATE_INTERRUPTED
            if reply.HasField("capacity_curve"):
                return
            pbo_res = await self.read(sweeps.compute_sweep_pbo, self.runs, rows)
            if pbo_res is not None:
                reply.pbo = pbo_res["pbo"]
                if pbo_res["is_oos_rank_corr"] is not None:
                    reply.pbo_rank_corr = pbo_res["is_oos_rank_corr"]
            batch_corr = await self.read(sweeps.compute_batch_correlations, self.runs, rows)
            if batch_corr is not None:
                reply.correlation_labels.extend(batch_corr["labels"])
                reply.correlations.extend(batch_corr["correlations"])
                reply.correlation_days = batch_corr["days"]

    def finish_child(self, identity, plan, state, error):
        row = self.runs.get(identity)
        if row is None:
            self.runs.fail_start(identity, plan, error, state)
        elif row["state"] == "running":
            self.runs.end(identity, state, error)
        else:
            return row["state"]
        return state

    async def watch(self, identity, process, started, plan):
        """Resolves `started` with "" once the child has written its run's
        record, or with why it ended before it could."""
        # What the strategy prints is read and dropped, so the child never blocks on
        # it; only the end of standard error is kept, for the failure message.
        async def drain(stream):
            while await stream.read(65536):
                pass

        async def tail(stream):
            kept = b""
            while chunk := await stream.read(65536):
                kept = (kept + chunk)[-65536:]
            return kept

        if await process.stdout.readline() == b"started\n":
            started.set_result("")
        _, error = await asyncio.gather(drain(process.stdout), tail(process.stderr))
        error = error.decode(errors="replace").strip()
        await process.wait()
        code = process.returncode
        message = "cancelled" if code < 0 else error or f"exited with {code} before completing its run"
        final_state, final_error = "failed", message
        try:
            state = self.finish_child(identity, plan, "interrupted" if code < 0 else "failed", message)
            final_state = state
            final_error = "" if state == "succeeded" else message
            if state == "succeeded":
                self.log.write("info", MODULE, "backtest.finished", run=identity)
            else:
                self.log.write(
                    "warning", MODULE, "backtest.failed", run=identity, exit_code=code, stack=error
                )
        except Exception as failure:
            message = str(failure)
            final_state, final_error = "failed", message
            self.log.write("error", MODULE, "backtest.record_failed", run=identity, message=message)
        finally:
            if not started.done():
                started.set_result(message.splitlines()[-1])
            del self.backtests[identity]
            await self.pump()
            await self._complete_activity(identity, final_state, final_error)

    def _record_recent(self, info: dict):
        self.recent_tasks = collections.deque(
            (item for item in self.recent_tasks if item["id"] != info["id"]),
            maxlen=self.recent_tasks.maxlen,
        )
        self.recent_tasks.appendleft(info)

    async def _complete_activity(self, identity: str, state: str, error: str):
        sweep_id = self.run_task.pop(identity, None)
        if sweep_id is None:
            meta = self.activity.pop(identity, None)
            if meta is None:
                return
            self._record_recent(
                dict(
                    id=identity,
                    kind=meta["kind"],
                    strategy=meta["strategy"],
                    symbols=meta["symbols"],
                    total=1,
                    done=1,
                    succeeded=1 if state == "succeeded" else 0,
                    failed=0 if state == "succeeded" else 1,
                    running=0,
                    queued=0,
                    started_ms=meta["started_ms"],
                    finished_ms=int(time.time() * 1000),
                    state=state,
                    error=error,
                )
            )
            return
        still_running = any(self.run_task.get(r) == sweep_id for r in self.backtests)
        still_queued = (
            any(item[0] == sweep_id for item in self.waiting)
            or sweep_id in self.rolling
            or sweep_id in self.bayes
        )
        if still_running or still_queued:
            return
        meta = self.activity.pop(sweep_id, None)
        if meta is None:
            return
        info = await self.read(sweeps.sweep_info, self.runs, sweep_id, meta, 0, 0)
        info["finished_ms"] = int(time.time() * 1000)
        self._record_recent(info)

    _write_task = staticmethod(wire.write_task)

    def _factor_batch_info(self, batch_id: str, meta: dict, stats: dict, running: int, queued: int) -> dict:
        total = meta["total"]
        succeeded = stats["succeeded"]
        failed = stats["failed"] + stats["interrupted"]
        done = succeeded + failed
        if running or queued:
            state = "running"
        elif succeeded == total and total > 0:
            state = "succeeded"
        elif stats["interrupted"] > 0 or done < total:
            state = "interrupted"
        else:
            state = "failed"
        return dict(
            id=batch_id,
            kind="factor_batch",
            strategy=meta["strategy"],
            symbols=meta["symbols"],
            total=total,
            done=done,
            succeeded=succeeded,
            failed=failed,
            running=running,
            queued=queued,
            started_ms=meta["started_ms"],
            finished_ms=0,
            state=state,
            error="" if state == "succeeded" else stats["error"],
        )

    def _complete_factor_activity(self, identity: str, state: str, error: str):
        batch_id = self.factor_task.pop(identity, None)
        if batch_id is None:
            meta = self.activity.pop(identity, None)
            if meta is None:
                return
            self._record_recent(
                dict(
                    id=identity,
                    kind=meta["kind"],
                    strategy=meta["strategy"],
                    symbols=meta["symbols"],
                    total=1,
                    done=1,
                    succeeded=1 if state == "succeeded" else 0,
                    failed=0 if state == "succeeded" else 1,
                    running=0,
                    queued=0,
                    started_ms=meta["started_ms"],
                    finished_ms=int(time.time() * 1000),
                    state=state,
                    error="" if state == "succeeded" else error,
                )
            )
            return
        stats = self.factor_batches.get(batch_id)
        if stats is not None:
            stats["done"] += 1
            if state == "succeeded":
                stats["succeeded"] += 1
            elif state == "interrupted":
                stats["interrupted"] += 1
            else:
                stats["failed"] += 1
                if error and not stats["error"]:
                    stats["error"] = error
        still_running = any(self.factor_task.get(fid) == batch_id for fid in self.factors)
        still_queued = any(item[0] == batch_id for item in self.factor_waiting)
        if still_running or still_queued:
            return
        meta = self.activity.pop(batch_id, None)
        stats = self.factor_batches.pop(batch_id, None)
        if meta is None or stats is None:
            return
        info = self._factor_batch_info(batch_id, meta, stats, 0, 0)
        info["finished_ms"] = int(time.time() * 1000)
        self._record_recent(info)

    async def on_get_activity(self, _, reply):
        reply.running_processes = len(self.backtests) + len(self.factors)
        reply.max_processes = self.processes
        reply.queued_runs = len(self.waiting) + len(self.factor_waiting)
        for task_id, meta in list(self.activity.items()):
            if meta["kind"] in ("backtest", "factor"):
                running = 1 if (task_id in self.backtests or task_id in self.factors) else 0
                info = dict(
                    id=task_id,
                    kind=meta["kind"],
                    strategy=meta["strategy"],
                    symbols=meta["symbols"],
                    total=1,
                    done=0,
                    succeeded=0,
                    failed=0,
                    running=running,
                    queued=0,
                    started_ms=meta["started_ms"],
                    finished_ms=0,
                    state="running",
                    error="",
                )
            elif meta["kind"] == "factor_batch":
                running = sum(1 for fid in self.factors if self.factor_task.get(fid) == task_id)
                queued = sum(1 for item in self.factor_waiting if item[0] == task_id)
                stats = self.factor_batches.get(
                    task_id, dict(done=0, succeeded=0, failed=0, interrupted=0, error="")
                )
                info = self._factor_batch_info(task_id, meta, stats, running, queued)
            else:
                running = sum(1 for r in self.backtests if self.run_task.get(r) == task_id)
                bayes_rem = (
                    max(0, self.bayes[task_id].max_trials - len(self.bayes[task_id].tried))
                    if task_id in self.bayes
                    else 0
                )
                queued = (
                    sum(1 for item in self.waiting if item[0] == task_id)
                    + bayes_rem
                    + (1 if task_id in self.rolling else 0)
                )
                info = await self.read(sweeps.sweep_info, self.runs, task_id, meta, running, queued)
            self._write_task(reply.active.add(), info)
        for info in list(self.recent_tasks):
            self._write_task(reply.recent.add(), info)

    def prune_sources(self):
        """Removes code copies no record refers to: those of deleted records, and
        of admissions that never recorded. Only at start, when nothing is queued."""
        kept = {f"run-{identity}" for identity in self.runs.ids()}
        kept |= {f"sweep-{sweep}" for sweep in self.runs.sweep_ids()}
        kept |= {f"factor-{path.stem}" for path in (self.directory / "factors").glob("*.binpb")}
        # Each copy is named "<kind>-<record id>-<random>".
        for path in (self.directory / "sources").glob("*"):
            if (
                path.name.split("-", 1)[0] in ("run", "sweep", "factor")
                and path.name.rsplit("-", 1)[0] not in kept
            ):
                shutil.rmtree(path)

    def remove_sources(self, *names):
        for name in names:
            for path in (self.directory / "sources").glob(f"{name}-*"):
                if path.name.rsplit("-", 1)[0] == name:
                    shutil.rmtree(path)

    async def on_delete_run(self, request, _):
        async with self.admission:
            row = await self.read(self.runs.get, request.id)
            if row is None:
                if request.id not in await self.read(self.runs.sweep_ids):
                    raise ValueError(f"no run {request.id}")
                sweep = request.id
                members = [item["id"] for item in await self.read(self.runs.sweep, sweep)]
                members.append(f"{sweep}-rolling")
            else:
                sweep = row["sweep"]
                members = [request.id]
                if sweep:
                    members = [item["id"] for item in await self.read(self.runs.sweep, sweep)]
                    members.append(f"{sweep}-rolling")
            if set(members) & set(self.backtests) or (
                sweep
                and (
                    sweep in self.rolling
                    or sweep in self.bayes
                    or any(item[0] == sweep for item in self.waiting)
                )
            ):
                raise ValueError("a running or waiting run cannot be deleted")
            try:
                ledger = self._open_ledger()
            except OutdatedResearchLedger as error:
                self.log.write("warning", MODULE, "ledger.unavailable", message=str(error))
                ledger = None
            if ledger:
                await self.read(ledger.discard_evidence, members, "run")
                if sweep:
                    await self.read(ledger.discard_evidence, [sweep], "sweep")
            await asyncio.to_thread(self.runs.delete, members)
            await asyncio.to_thread(
                self.remove_sources,
                *[f"run-{item}" for item in members],
                *([f"sweep-{sweep}"] if sweep else []),
            )
            removed = set(members) | ({sweep} if sweep else set())
            self.recent_tasks = collections.deque(
                (item for item in self.recent_tasks if item["id"] not in removed),
                maxlen=self.recent_tasks.maxlen,
            )

    async def on_delete_factor_result(self, request, _):
        async with self.admission:
            if self.task_id_active(request.id):
                raise ValueError("a running or waiting factor evaluation cannot be deleted")
            path = self.factor_path(request.id)
            if not IDENTITY.fullmatch(request.id) or not path.exists():
                raise ValueError(f"no factor result {request.id}")
            try:
                ledger = self._open_ledger()
            except OutdatedResearchLedger as error:
                self.log.write("warning", MODULE, "ledger.unavailable", message=str(error))
                ledger = None
            if ledger:
                await self.read(ledger.discard_evidence, [request.id], "factor")
            path.unlink()
            await asyncio.to_thread(self.remove_sources, f"factor-{request.id}")
            self.recent_tasks = collections.deque(
                (item for item in self.recent_tasks if item["id"] != request.id),
                maxlen=self.recent_tasks.maxlen,
            )

    async def on_cancel_run(self, request, _):
        process = self.backtests.get(request.id)
        if process is None:
            raise ValueError("no such run is running")
        process.terminate()

    def run_detail(self, identity, settlements_only=False):
        row = self.runs.get(identity)
        if row is None:
            raise ValueError(f"no run {identity}")
        record = (self.runs.root / identity / "run.json").read_text()
        if row["state"] != "succeeded":
            return row, record, None
        names = ("settlements",) if settlements_only else ("equity", "settlements", "fills")
        return row, record, {name: self.runs.table(identity, name) for name in names}

    async def on_get_run(self, request, reply):
        row, record, tables = await self.read(self.run_detail, request.id, request.settlements_only)
        summary(reply.summary, row)
        reply.record = record
        reply.capacity_sweep_ids.extend(await self.read(self.runs.capacity_sweeps, request.id, row["started_ns"]))
        if tables is None:
            return
        for day in tables["settlements"].iter_rows(named=True):
            reply.days.add(
                trading_day=day["trading_day"].isoformat(),
                settled_ms=day["time_ns"] // 1_000_000,
                equity=decimal(day["equity"]),
                balance=decimal(day["balance"]),
                fees=decimal(day["fees"]),
                margin=decimal(day["margin"]),
            )
        if request.settlements_only:
            return
        for point in tables["equity"].iter_rows(named=True):
            reply.equity.add(
                time_ms=point["time_ns"] // 1_000_000,
                equity=decimal(point["equity"]),
                settlement=point["event"] == "settlement",
            )
        for fill in tables["fills"].iter_rows(named=True):
            reply.fills.add(
                id=fill["fill"],
                order_id=fill["order"],
                time_ms=fill["time_ns"] // 1_000_000,
                trading_day=fill["trading_day"].isoformat(),
                contract=fill["contract"],
                side=Side.Value(f"SIDE_{fill['side'].upper()}"),
                offset=Offset.Value(f"OFFSET_{fill['offset'].upper()}"),
                lots=decimal(fill["quantity"]),
                price=decimal(fill["price"]),
                fee=decimal(fill["fee"]),
            )

    async def on_rename_run(self, request, _):
        await asyncio.to_thread(self.runs.rename, request.id, request.label)

    async def on_get_run_summary(self, request, result):
        row = await self.read(self.runs.get, request.id)
        if row is None:
            raise ValueError(f"no run {request.id}")
        summary(result, row)

    async def on_list_recent_runs(self, _, result):
        for row in await self.read(self.runs.recent):
            summary(result.runs.add(), row)

    async def on_list_runs(self, request, result):
        limit, order = request.limit or 50, request.order_by or "started"
        if not 1 <= limit <= 200:
            raise ValueError("run pages contain 1 to 200 records")
        if order not in ("started", "total_return", "annual_return", "sharpe", "max_drawdown", "calmar", "fills"):
            raise ValueError(f"unknown run sort: {order}")
        rows, result.has_more, strategies = await self.read(
            self.runs.page, limit, request.offset, request.strategy, request.search, order, request.ascending
        )
        result.strategies.extend(strategies)
        for row in rows:
            row["sweep_running"] = (
                row.get("sweep_running", False)
                or any(item[0] == row["sweep"] for item in self.waiting)
                or row["sweep"] in self.rolling
                or row["sweep"] in self.bayes
            )
            if row["sweep"] and row["sweep_running"]:
                row["state"] = "running"
            summary(result.runs.add(), row)

    def _open_ledger(self, *, create: bool = False) -> ResearchLedger | None:
        if self._ledger is None:
            if not create and not (self.directory / "research_ledger.sqlite").exists():
                return None
            self._ledger = ResearchLedger(self.directory)
        return self._ledger

    @staticmethod
    def _fill_research_session(target, item: dict):
        target.id = item["id"]
        target.title = item["title"]
        target.goal = item["goal"]
        target.dataset_version = item["dataset_version"]
        target.holdout_begin = item["holdout_begin"] or ""
        target.trial_budget = item["trial_budget"]
        target.trials_used = item["trials_used"]
        target.status = item["status"]
        target.created_ms = item["created_ms"]
        target.updated_ms = item["updated_ms"]
        for stage, count in item["stage_counts"].items():
            target.stage_counts[stage] = count
        target.seats_total = item["seats_total"]
        target.seats_active = item["seats_active"]
        target.checker_accepted = item["checker_accepted"]
        target.checker_rejected = item["checker_rejected"]
        target.opened_holdout_end = item["opened_holdout_end"] or ""

    async def on_list_research_sessions(self, request, result):
        ledger = self._open_ledger()
        if ledger is None:
            return
        limit = request.limit or 50
        for item in await self.read(lambda: ledger.list_sessions(limit=limit)):
            self._fill_research_session(result.sessions.add(), item)

    @staticmethod
    def _fill_research_hypothesis(entry, hyp: dict):
        entry.id = hyp["id"]
        entry.parent_id = hyp["parent_id"] or ""
        entry.title = hyp["title"]
        entry.thesis = hyp["thesis"]
        entry.family = hyp["family"]
        entry.stage = hyp["stage"]
        entry.verdict_reason = hyp["verdict_reason"]
        entry.failure_tags.extend(hyp["failure_tags"])
        entry.module_ref = hyp["module_ref"] or ""
        entry.factor_id = hyp["factor_id"] or ""
        entry.run_id = hyp["run_id"] or ""
        entry.sweep_id = hyp["sweep_id"] or ""
        entry.holdout_run_id = hyp["holdout_run_id"] or ""
        if plan := hyp["plan"]:
            for field in entry.plan.DESCRIPTOR.fields:
                setattr(entry.plan, field.name, plan[field.name])
        for k, v in hyp["metrics"].items():
            if isinstance(v, (int, float)) and math.isfinite(float(v)):
                entry.metrics[k] = float(v)
        entry.created_ms = hyp["created_ms"]
        entry.updated_ms = hyp["updated_ms"]

    async def on_get_research_session(self, request, result):
        ledger = self._open_ledger()
        if ledger is None:
            raise ValueError(f"session not found: {request.session_id}")
        limit = request.event_limit or 100
        try:
            detail = await self.read(
                lambda: ledger.get_session(request.session_id, event_limit=limit)
            )
        except KeyError as err:
            raise ValueError(str(err)) from None
        self._fill_research_session(result.session, detail["session"])
        for seat in detail["seats"]:
            entry = result.seats.add()
            entry.seat = seat["seat"]
            entry.role = seat["role"]
            entry.state = seat["state"]
            entry.hypothesis_id = seat["hypothesis_id"] or ""
            entry.task = seat["task"]
            entry.updated_ms = seat["updated_ms"]
        for hyp in detail["hypotheses"]:
            self._fill_research_hypothesis(result.hypotheses.add(), hyp)
        for ev in detail["events"]:
            entry = result.events.add()
            entry.id = ev["id"]
            entry.hypothesis_id = ev["hypothesis_id"] or ""
            entry.seat = ev["seat"]
            entry.kind = ev["kind"]
            entry.summary = ev["summary"]
            entry.detail_json = json.dumps(ev["detail"], ensure_ascii=False)
            entry.run_id = ev["run_id"] or ""
            entry.factor_id = ev["factor_id"] or ""
            entry.sweep_id = ev["sweep_id"] or ""
            if ev["accepted"] is not None:
                entry.accepted = ev["accepted"]
            entry.time_ms = ev["time_ms"]

    async def on_create_research_session(self, request, result):
        version = request.dataset_version.strip()
        if not version:
            version = await self.read(self.data_version, "", ())
        ledger = self._open_ledger(create=True)
        assert ledger is not None
        item = await self.read(
            lambda: ledger.create_session(
                title=request.title,
                dataset_version=version,
                goal=request.goal,
                holdout_begin=request.holdout_begin,
                trial_budget=request.trial_budget or 50,
                session_id=request.session_id or None,
            )
        )
        self._fill_research_session(result, item)

    async def on_update_research_session_status(self, request, result):
        ledger = self._open_ledger()
        if ledger is None:
            raise ValueError(f"session not found: {request.session_id}")
        try:
            item = await self.read(
                lambda: ledger.update_session_status(request.session_id, request.status)
            )
        except KeyError as err:
            raise ValueError(str(err)) from None
        self._fill_research_session(result, item)

    async def on_reset_research_seats(self, request, result):
        ledger = self._open_ledger()
        if not request.session_id or ledger is None:
            raise ValueError(f"session not found: {request.session_id}")
        if request.cancel_trials:
            async with self.admission:
                owned = {key for key, task in self.activity.items() if task.get("session_id") == request.session_id}
                sweeps = {key for key in owned if self.activity[key]["kind"] in ("sweep", "slippage", "batch", "capacity")}
                members = owned | {key for key, owner in self.run_task.items() if owner in sweeps}
                recording = [self.recording[key] for key in members if key in self.recording]
                workers = [
                    proc for key in members if (proc := self.backtests.get(key) or self.factors.get(key))
                ]
                for key in sweeps:
                    await self.on_cancel_sweep(RunId(id=key), None)
                for proc in workers:
                    self.kill_worker(proc)
            await asyncio.gather(*recording)
        try:
            item = await self.read(
                lambda: ledger.interrupt_seats(
                    request.session_id,
                    seat=request.seat or "lab-checker",
                    reason=request.reason,
                    before_ms=int(request.before_ms),
                )
            )
        except KeyError as err:
            raise ValueError(str(err)) from None
        self._fill_research_session(result, item)

    async def on_delete_research_session(self, request, _):
        ledger = self._open_ledger()
        if ledger is None:
            raise ValueError(f"session not found: {request.session_id}")
        try:
            await self.read(ledger.delete_session, request.session_id)
        except KeyError as err:
            raise ValueError(str(err)) from None

    async def on_list_research_graveyard(self, request, result):
        ledger = self._open_ledger()
        if ledger is None:
            return
        limit = request.limit or 200
        matches = await self.read(
            lambda: ledger.search_graveyard(
                session_id=request.session_id,
                tag=request.tag,
                query=request.query,
                limit=limit,
            )
        )
        for item in matches:
            entry = result.entries.add()
            entry.session_id = item["session_id"]
            entry.session_title = item["session_title"]
            entry.derived_count = item["derived_count"]
            self._fill_research_hypothesis(entry.hypothesis, item)
