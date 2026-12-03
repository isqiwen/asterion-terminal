"""Backtests from the warehouse through asterion_engine, and the service's runs.

Run with the bundled interpreter:
python3 -I -B backtest_test.py <source> <generated-python> <engine-directory>
"""
import asyncio
from contextlib import asynccontextmanager, closing
import datetime
from decimal import Decimal
import json
import math
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps/services/common/python"))
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

sys.path[:0] = [sys.argv.pop(1), sys.argv.pop(1), sys.argv.pop(1), str(Path(__file__).parent)]
from asterion.common_pb2 import ErrorCode, Period  # noqa: E402
from asterion.lab_pb2 import AdmittedRun, Request, RunState  # noqa: E402

INVALID = ErrorCode.ERROR_CODE_INVALID_REQUEST
SUCCEEDED = RunState.RUN_STATE_SUCCEEDED
from asterion_lab import backtest, chart, data as lab_data, repository, rolling, worker  # noqa: E402
from asterion_strategy import Bar, FIELDS, Strategy, step  # noqa: E402
from asterion_lab.runs import Runs  # noqa: E402
from service_fixture import Service  # noqa: E402
from warehouse_writer import Dataset, Warehouse  # noqa: E402
from warehouse_fixture import DAYS, daily, price_tick, settlement, warehouse  # noqa: E402

EXAMPLES = Path(__file__).resolve().parents[2] / "research"


def git(root, *arguments):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=test", "-c", "user.email=test@invalid",
                    *arguments], check=True, capture_output=True)


class Chart(unittest.TestCase):
    def test_periods_gather_bars_as_the_old_chart_did(self):
        d = datetime.date
        rows = [(d(2026, 1, 5), *[Decimal(10)] * 4, Decimal(1)), (d(2026, 1, 6), None, None, None,
                                                                 Decimal(9), Decimal(0)),
                (d(2026, 3, 31), Decimal(11), Decimal(14), Decimal(8), Decimal(12), Decimal(2)),
                (d(2026, 4, 1), *[Decimal(13)] * 4, Decimal(3))]
        quarters = chart.calendar_bars(rows, "quarter")
        # The day without an auction is left out; a quarter ends on its last day.
        self.assertEqual([(bar["trading_day"], bar["open"], bar["high"], bar["low"], bar["close"],
                           bar["volume"]) for bar in quarters],
                         [(d(2026, 3, 31), 10, 14, 8, 12, 3), (d(2026, 4, 1), 13, 13, 13, 13, 3)])
        minutes = [("2026-01-06", 60_000 * n, n == 2, *[Decimal(n)] * 4, Decimal(1)) for n in range(4)]
        two = chart.minute_bars(minutes, 5, "SHFE/rb/2026-05")
        self.assertEqual([(bar["time_ms"], bar["open"], bar["close"], bar["volume"], bar["partial"])
                          for bar in two], [(300_000, 0, 3, 4, True)])

    def test_missing_trading_minutes_and_the_scheduled_break(self):
        day = datetime.date(2026, 1, 6)
        midnight = int(datetime.datetime.combine(day, datetime.time(), chart.BEIJING).timestamp()) * 1000
        def minute(slot, traded=True):
            price = Decimal(10) if traded else None
            return (day, midnight + slot * 60_000, False, price, price, price, price, int(traded), slot)

        contract = "SHFE/rb/2026-05"
        slots = [540, 541, 543, 544, 545, 546, 547, 548, 550, 551, 552, 553, 554]
        bars = chart.minute_bars([minute(slot, slot != 554) for slot in slots], 5, contract)
        self.assertEqual([(bar["partial"], bar["volume"]) for bar in bars],
                         [(True, 4), (True, 4), (False, 4)])
        self.assertEqual(bars[-1]["open_interest"], 554)
        slots = [*range(600, 615), *range(630, 660)]
        bar, = chart.minute_bars([minute(slot) for slot in slots], 60, contract)
        self.assertEqual((bar["partial"], bar["volume"]), (False, 45))
        self.assertEqual([item["partial"] for item in chart.minute_bars([minute(539), minute(540)], 1, contract)],
                         [False])

    def test_opening_auction_joins_the_first_period_without_replacing_its_minutes(self):
        day = "2026-01-06"
        midnight = int(datetime.datetime(2026, 1, 6, tzinfo=chart.BEIJING).timestamp()) * 1000
        for contract, opening in (("SHFE/rb/2026-05", 21 * 60), ("CFFEX/ic/2026-06", 9 * 60 + 30)):
            def minute(slot, price, volume):
                return (day, midnight + slot * 60_000, False,
                        *[Decimal(price)] * 4, Decimal(volume), Decimal(1000))
            rows = [minute(opening - 1, 99, 3),
                    *(minute(opening + n, 100 + n, 1) for n in range(5))]
            with self.subTest(contract=contract):
                bar, = chart.minute_bars(rows, 5, contract)
                self.assertEqual((bar["open"], bar["high"], bar["low"], bar["close"], bar["volume"]),
                                 (99, 104, 99, 104, 8))
                self.assertFalse(bar["partial"])
                self.assertEqual(bar["time_ms"], midnight + (opening + 5) * 60_000)
                del rows[1]
                self.assertTrue(chart.minute_bars(rows, 5, contract)[0]["partial"])
                rows = [minute(opening - 1, 99, 0),
                        *(minute(opening + n, 100 + n, 1) for n in range(5))]
                bar, = chart.minute_bars(rows, 5, contract)
                self.assertEqual((bar["open"], bar["low"], bar["volume"]), (100, 100, 5))

    def test_macd_waits_for_33_bars(self):
        values = chart.macd([Decimal(n) for n in range(40)])
        self.assertIsNone(values[32])
        diff, signal, histogram = values[33]
        self.assertAlmostEqual(histogram, 2 * (diff - signal))
        self.assertGreater(diff, 0)

    def test_overnight_gaps_follow_the_session_date_and_exchange_calendar(self):
        day, contract = "2026-01-12", "SHFE/au/2026-06"
        def ms(local):
            return int(datetime.datetime.fromisoformat(local).replace(tzinfo=chart.BEIJING).timestamp()) * 1000
        row = (day, ms("2026-01-10 00:01"), False, *[Decimal(99)] * 4, Decimal(1))
        _, monday = chart.minute_coverage(day, [row], 30, contract, {})
        self.assertFalse(monday["unchecked"])
        self.assertIn(ms("2026-01-09 21:30"), monday["missing"])
        self.assertIn(ms("2026-01-10 02:30"), monday["missing"])
        self.assertEqual(monday["partial"], [ms("2026-01-10 00:30")])
        for calendar, listed, unchecked in (({"2026-01-09": False}, None, False),
                                            ({"2026-01-09": True}, datetime.date.fromisoformat(day), True),
                                            ({}, None, True)):
            with self.subTest(calendar=calendar, listed=listed):
                _, coverage = chart.minute_coverage(day, [], 30, contract, calendar, listed)
                self.assertEqual(len(coverage["missing"]), 8)
                self.assertEqual(coverage["unchecked"], unchecked)


class Readiness(unittest.TestCase):
    def contract(self, symbol, days, closes, times=None):
        r = lab_data.R
        times = times or [lab_data.close_ns(day) for day in days]
        bars = [(day, stamp, close * r, (close + 10) * r, (close - 10) * r,
                 close * r, 1000 * r) for day, stamp, close in zip(days, times, closes)]
        return dict(venue="SHFE", symbol=symbol, price_increment=r, quantity_increment=r,
                    multiplier=10 * r, increments=[], slippage_ticks=0, bars=bars,
                    costs=[dict(effective_from=days[0], source="test",
                                values=[0, 0, 0, 0, r // 10, 0, 0, 0])],
                    settlements=list(dict((day, (day, close * r))
                                          for day, close in zip(days, closes)).values()),
                    open_interest={stamp: 1000 for stamp in times})

    def engine(self, contracts, series=(), order_lots=10):
        import asterion_engine
        r = lab_data.R
        return asterion_engine.Replay(1_000_000 * r, contracts, list(series),
                                     (order_lots * r, 10 * r, 10, 10 * r))

    def test_not_ready_cancels_another_contracts_pending_target(self):
        first, second = "SHFE/rb/2026-05", "SHFE/rb/2026-10"
        day = "2026-01-05"
        minute = 60 * 10 ** 9
        start = lab_data.close_ns(day) - 180 * minute
        contracts = [self.contract(first, [day] * 3, [100] * 3,
                                   [start, start + minute, start + 3 * minute]),
                     self.contract(second, [day] * 2, [100] * 2, [start, start + 2 * minute])]

        class Once(Strategy):
            def __init__(self):
                super().__init__()
                self.count = 0

            def on_bars(self, ctx, bars):
                self.count += 1
                if self.count == 1:
                    ctx.target(second, 1)

            def ready(self, ctx):
                return self.count == 1

        for followed in (False, True):
            with self.subTest(rolling=followed):
                engine = self.engine(contracts)
                if followed:
                    rolling.follow(engine, [Once()], {0: first, 1: second}, contracts, [0])
                else:
                    backtest.replay(engine, Once(), {0: first, 1: second}, contracts, None)
                self.assertEqual(engine.orders(), [])

    def test_not_ready_neither_opens_nor_closes_a_position_at_a_roll(self):
        days = [day.isoformat() for day in DAYS[:4]]

        class Once(Strategy):
            def __init__(self):
                super().__init__()
                self.count = 0

            def on_bar(self, ctx, bar):
                self.count += 1
                if self.count == 1:
                    ctx.target(bar.symbol, 3)

            def ready(self, ctx):
                return self.count == 1

        for filled in (False, True):
            for followed in (False, True):
                with self.subTest(filled=filled, rolling=followed):
                    contracts = [self.contract("SHFE/rb/2026-05", days, [100] * 4),
                                 self.contract("SHFE/rb/2026-10", days, [130] * 4)]
                    contracts[0]["bars"][1] = (*contracts[0]["bars"][1][:6],
                                               (10 if filled else 0) * lab_data.R)
                    contracts[1]["roll_ratio"] = 1.0
                    engine = self.engine(contracts, [[(days[0], 0), (days[2], 1)]], order_lots=1)
                    if followed:
                        rolling.follow(engine, [Once()], {0: "SHFE/rb"}, contracts, [0] * 4)
                    else:
                        backtest.replay(engine, Once(), {0: "SHFE/rb"}, contracts, None)
                    self.assertEqual(len(engine.orders()), 1)
                    self.assertEqual(len(engine.fills()), int(filled))
                    held = [(row[1], row[2], row[3]) for row in engine.positions if row[0] == days[-1]]
                    self.assertEqual(held, [(0, lab_data.R, 0)] if filled else [])

    def test_switching_to_an_unready_candidate_discards_the_previous_target(self):
        symbol = "SHFE/rb/2026-05"
        days = [day.isoformat() for day in DAYS[:4]]
        contracts = [self.contract(symbol, days, [100] * 4)]
        contracts[0]["bars"] = [(*bar[:6], 10 * lab_data.R) for bar in contracts[0]["bars"]]

        class Ready(Strategy):
            def on_bar(self, ctx, bar):
                ctx.target(bar.symbol, 3)

            def ready(self, ctx):
                return True

        class Waiting(Strategy):
            def on_bar(self, ctx, bar):
                pass

            def ready(self, ctx):
                return False

        for followed in ([0, 1, 1, 1], [0, 0, 1, 1]):
            with self.subTest(followed=followed):
                engine = self.engine(contracts, order_lots=1)
                rolling.follow(engine, [Ready(), Waiting()], {0: symbol}, contracts, followed)
                self.assertEqual(len(engine.fills()), followed.count(0) - 1)

    def test_ready_again_waits_for_a_new_target_and_keeps_partial_fills(self):
        symbol = "SHFE/rb/2026-05"
        days = [day.isoformat() for day in DAYS[:8]]
        contracts = [self.contract(symbol, days, [100] * 8)]
        contracts[0]["bars"][1] = (*contracts[0]["bars"][1][:6], 10 * lab_data.R)

        class Resume(Strategy):
            def __init__(self):
                super().__init__()
                self.count = 0

            def on_bar(self, ctx, bar):
                self.count += 1
                if self.count == 1:
                    ctx.target(bar.symbol, 3)
                if self.count == 5:
                    ctx.target(bar.symbol, 2)

            def ready(self, ctx):
                return self.count != 2

        for followed in (False, True):
            with self.subTest(rolling=followed):
                engine = self.engine(contracts, order_lots=1)
                if followed:
                    rolling.follow(engine, [Resume()], {0: symbol}, contracts, [0] * 8)
                else:
                    backtest.replay(engine, Resume(), {0: symbol}, contracts, None)
                self.assertEqual([fill[5] for fill in engine.fills()],
                                 [lab_data.close_ns(days[1]), lab_data.close_ns(days[5])])
                self.assertEqual(engine.positions[-1][2], 2 * lab_data.R)


class BacktestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._template = tempfile.TemporaryDirectory()
        root = Path(cls._template.name)
        cls._template_lab = root / "lab"
        cls._template_lab.mkdir()
        warehouse(cls._template_lab)
        cls._template_repo = root / "strategies"
        shutil.copytree(EXAMPLES, cls._template_repo)
        git(cls._template_repo, "init", "-q")
        git(cls._template_repo, "add", ".")
        git(cls._template_repo, "commit", "-qm", "examples")

    @classmethod
    def tearDownClass(cls):
        cls._template.cleanup()

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name) / "lab"
        shutil.copytree(self._template_lab, self.directory)
        self.repository = Path(self.temporary.name) / "strategies"
        shutil.copytree(self._template_repo, self.repository)

    def tearDown(self):
        self.temporary.cleanup()

    def config(self, symbols, **changes):
        values = dict(repository=str(self.repository), strategy="ma_cross.MaCross",
                      params={"fast": 2, "slow": 4}, symbols=symbols,
                      begin_day=DAYS[0].isoformat(), end_day=DAYS[-1].isoformat(),
                      deposit=Decimal(1_000_000), costs=None, slippage_ticks=0,
                      max_order_lots=Decimal(10), max_gross_lots=Decimal(10),
                      max_contract_lots=Decimal(10), max_working_orders=10)
        values.update(changes)
        values.setdefault("dataset_version", Dataset(self.directory).current().identity)
        if "source" not in values:
            # As the service does at admission: runs import this copy, never the repository.
            source = Path(tempfile.mkdtemp(dir=self.directory))
            taken = repository.snapshot(self.repository, source,
                                        f"strategies/{values['strategy'].split('.')[0]}.py")
            values.update(source=str(source), commit=taken.commit, changes=taken.changes)
        return backtest.Config(**values)

    def publish_incomplete(self):
        writer = Warehouse(self.directory).writer()
        writer.put_rows("daily/SHFE/2026-01", "daily", [], days=[])
        return writer.commit().identity

    def fill(self, run):
        """Daily bars of every day, with the test's deposit and limits."""
        run.first_day, run.last_day = DAYS[0].isoformat(), DAYS[-1].isoformat()
        run.period = Period.PERIOD_DAY
        run.deposit.text = "1000000"
        run.limits.max_order_lots.text = run.limits.max_gross_lots.text = "10"
        run.limits.max_contract_lots.text = "10"
        run.limits.max_working_orders = 10

    def sweep_request(self, identity, fast, slow, processes):
        request = Request(id=1)
        sweep = request.start_sweep
        sweep.id, sweep.processes = identity, processes
        run = sweep.base
        run.repository, run.strategy = str(self.repository), "ma_cross.MaCross"
        run.symbols.append("SHFE/rb/2026-05")
        self.fill(run)
        run.periods_per_year, run.zero_risk_free_rate, run.holdout_day = 252, True, DAYS[20].isoformat()
        for name, values in (("fast", fast), ("slow", slow)):
            item = sweep.values.add(name=name)
            for value in values:
                item.values.add(integer=value)
        return request

    @asynccontextmanager
    async def service(self):
        service = Service("lab", self.directory, type("Log", (), {"write": lambda *a, **k: None})())
        try:
            yield service
        finally:
            service.waiting.clear()
            service.rolling.clear()
            processes = list(service.backtests.values())
            for process in processes:
                if process.returncode is None:
                    process.terminate()
            await asyncio.gather(*(process.wait() for process in processes))
            watchers = [task for task in asyncio.all_tasks()
                        if task.get_coro().__qualname__ == "Service.watch"]
            await asyncio.gather(*watchers, return_exceptions=True)
            service.reads.shutdown()
            service.runs.index.close()

    async def idle(self, service):
        async with asyncio.timeout(30):
            while service.backtests or service.waiting or service.rolling:
                await asyncio.sleep(0.01)

    def child_before(self, code):
        child = worker.command

        def command(module):
            result = child(module)
            start, call = result[-1].rsplit("; main(", 1)
            result[-1] = start + "\n" + code + "\nmain(" + call
            return result
        return patch.object(worker, "command", command)


class Backtests(BacktestCase):
    def test_same_signal_flow_shares_entry_and_exit_volume_at_fixed_capital(self):
        import polars as pl
        from dataclasses import replace

        symbol = "SHFE/rb/2026-05"
        days = DAYS[:4]
        rows = []
        for day, price, volume in zip(days, [100, 100, 120, 130], [100, 60, 5, 100]):
            row = daily(symbol, day, price, 500)
            row.update(volume=Decimal(volume), amount=Decimal(volume * price * 10))
            rows.append(row)
        writer = Warehouse(self.directory).writer()
        writer.put_rows("daily/SHFE/2026-01", "daily", rows, days=[d.isoformat() for d in days])
        version = writer.commit().identity
        (self.repository / "strategies/once.py").write_text(
            "from asterion_strategy import Strategy\n"
            "class Once(Strategy):\n"
            "    def ready(self, ctx):\n"
            "        return True\n"
            "    def on_bar(self, ctx, bar):\n"
            "        ctx.target(bar.symbol, 4 if len(ctx.history(bar.symbol, 'close', 2)) == 1 else 0)\n"
        )
        cfg = self.config((symbol,), strategy="once.Once", params={}, end_day=days[-1].isoformat(),
                          dataset_version=version, slippage_ticks=1)
        cache = {}
        for multiple, quantities in ((0, [4, 1, 3]), (1, [3, 3]), (10, [])):
            identity = f"crowd-{multiple}"
            backtest.run(self.directory, identity, replace(cfg, competing_flow_multiple=multiple), cache=cache)
            record = Runs(self.directory).record(identity)
            diag = record["data"]["diagnostics"]["capacity"]
            fills = pl.read_parquet(self.directory / "runs" / identity / "fills.parquet")
            self.assertEqual(fills["quantity"].to_list(), quantities)
            self.assertEqual(record["costs"]["competing_flow_multiple"], multiple)
            if multiple == 1:
                self.assertEqual(fills["trading_day"].to_list(), [days[1], days[3]])
                self.assertEqual(diag["unfilled_close_orders"], 1)
                self.assertEqual(diag["active_bars"], 3)
                self.assertAlmostEqual(diag["cap_hit_rate"], 2 / 3)
                self.assertEqual(diag["first_clipped_window"]["multiple"], 2)
                self.assertEqual(diag["gross_pnl_at_open"], 900)
                net = 900 - 60 - float(fills["fee"].sum())
                self.assertAlmostEqual(diag["breakeven_alpha_decay"], net / 900)
                self.assertAlmostEqual(diag["breakeven_extra_ticks"], net / 60)
                self.assertAlmostEqual(diag["breakeven_exit_ticks"], net / 30)
            if multiple == 10:
                self.assertEqual(diag["cap_hit_rate"], 1)
                self.assertEqual(diag["p95_participation"], 0)
                self.assertIsNone(diag["first_clipped_window"])
                self.assertIsNone(diag["breakeven_extra_ticks"])

        # Splitting a close across max_order_lots when bar liquidity exhausts on the leg boundary
        # leaves remaining lots unclosed and must still count in unfilled_close_orders.
        (self.repository / "strategies/split_exit.py").write_text(
            "from asterion_strategy import Strategy\n"
            "class SplitExit(Strategy):\n"
            "    def ready(self, ctx): return True\n"
            "    def on_bar(self, ctx, bar):\n"
            "        ctx.target(bar.symbol, 10 if len(ctx.history(bar.symbol, 'close', 2)) == 1 else 0)\n"
        )
        split_rows = []
        for day, price, volume in zip(days, [100, 100, 110, 120], [100, 200, 50, 200]):
            row = daily(symbol, day, price, 500)
            row.update(volume=Decimal(volume), amount=Decimal(volume * price * 10))
            split_rows.append(row)
        w2 = Warehouse(self.directory).writer()
        w2.put_rows("daily/SHFE/2026-01", "daily", split_rows, days=[d.isoformat() for d in days])
        v2 = w2.commit().identity
        split_cfg = replace(
            self.config((symbol,), strategy="split_exit.SplitExit", params={}, end_day=days[-1].isoformat(),
                        dataset_version=v2, slippage_ticks=1),
            max_order_lots=Decimal("5"),
        )
        backtest.run(self.directory, "split-exit-boundary", split_cfg)
        split_diag = Runs(self.directory).record("split-exit-boundary")["data"]["diagnostics"]["capacity"]
        self.assertEqual(split_diag["unfilled_close_orders"], 1)


    def test_warmup_reads_recent_bars_of_explicit_contracts(self):
        writer = Warehouse(self.directory).writer()
        selections = [("CFFEX", "IF3005", "if"), ("CZCE", "TA005", "ta"), ("SHFE", "rb3005", "rb")]
        for exchange, _, product in selections:
            contract = f"{exchange}/{product}/2030-05"
            for month in ("2029-01", "2029-02"):
                days = [datetime.date.fromisoformat(f"{month}-{day:02}") for day in (1, 2)]
                writer.add_days(exchange, month, [daily(contract, day, 3000 + day.day, 10)
                                                   for day in days], [day.isoformat() for day in days])
        version = writer.commit()
        service = Service("lab", self.directory, None)
        cache = service.dataset()
        for key in version.keys("daily"):
            if key.endswith("2029-01"):
                (cache.root / cache.version(version.identity).manifest["partitions"][key]["file"]).unlink()
        request = Request(build_warmup=dict(
            instruments=[dict(instrument=dict(exchange=exchange, symbol=symbol),
                              contract=f"{exchange}/{product}/2030-05")
                         for exchange, symbol, product in selections],
            period=Period.PERIOD_DAY, max_bars=2))
        result = service.build_warmup(request.build_warmup)
        self.assertEqual(result.dataset_version, version.identity)
        self.assertEqual([[bar.instrument.symbol for bar in batch.bars] for batch in result.bars],
                         [["IF3005", "TA005", "rb3005"]] * 2)
        self.assertEqual([batch.bars[0].trading_day for batch in result.bars],
                         ["2029-02-01", "2029-02-02"])
        self.assertEqual([batch.bars[0].close.text for batch in result.bars], ["3001", "3002"])
        service.reads.shutdown()
        service.runs.index.close()

    def test_warmup_keeps_complete_minute_periods_across_recent_partitions(self):
        writer = Warehouse(self.directory).writer()
        for idx, day in enumerate(DAYS[1:4]):
            start = int(datetime.datetime.combine(day, datetime.time(9), chart.BEIJING).timestamp()) * 1000
            for month in ("2026-05", "2026-10"):
                contract = f"SHFE/rb/{month}"
                writer.put_rows(f"minutes/SHFE/{day}/rb/{month}", "minutes", [
                    dict(exchange="SHFE", product="rb", contract=contract, day=day.isoformat(),
                         start_ms=start + minute * 60_000, partial=idx == 2,
                         open=3000 + minute, high=3001 + minute, low=2999 + minute, close=3000 + minute,
                         volume=1, average_price=None, open_interest=100 if idx == 0 else None)
                    for minute in range(150 if idx == 2 else 10) if idx != 1 or minute != 2],
                    days=[day.isoformat()])
        writer.commit()
        service = Service("lab", self.directory, None)
        result = service.build_warmup(Request(build_warmup=dict(
            instruments=[dict(contract="SHFE/rb"), dict(instrument=dict(exchange="SHFE", symbol="rb2610"),
                                                        contract="SHFE/rb/2026-10")],
            period=Period.PERIOD_MINUTES_5, max_bars=2)).build_warmup)
        self.assertEqual([batch.bars[0].trading_day for batch in result.bars],
                         [DAYS[1].isoformat(), DAYS[2].isoformat()])
        for batch in result.bars:
            self.assertEqual([(bar.instrument.symbol, bar.open.text, bar.close.text, bar.volume)
                              for bar in batch.bars], [("rb2605", "3005", "3009", 5),
                                                      ("rb2610", "3005", "3009", 5)])
        self.assertTrue(result.bars[0].bars[0].HasField("open_interest"))
        self.assertFalse(result.bars[1].bars[0].HasField("open_interest"))
        service.reads.shutdown()
        service.runs.index.close()

    def test_a_run_imports_the_code_copied_at_admission(self):
        config = self.config(("SHFE/rb/2026-05",), params={"fast": 2, "slow": 4})
        (self.repository / "strategies/ma_cross.py").write_text("raise RuntimeError('edited')\n")
        backtest.run(self.directory, "pinned", config)
        (row,) = Runs(self.directory).list()
        self.assertEqual(row["state"], "succeeded", row["error"])
        self.assertEqual((row["commit"], row["changes"]), (config.commit, ""))

    def test_a_days_final_high_never_changes_its_morning_fills(self):
        import asterion_engine

        contract, day = "SHFE/rb/2026-05", DAYS[0].isoformat()
        start = int(datetime.datetime.combine(DAYS[0], datetime.time(9), lab_data.BEIJING).timestamp()) * 1000
        writer = Warehouse(self.directory).writer()
        writer.put_rows(f"minutes/SHFE/{day}/rb/2026-05", "minutes", [
            dict(exchange="SHFE", product="rb", contract=contract, day=day,
                 start_ms=start + minute * 60000, partial=False,
                 open=Decimal(close), high=Decimal(close + 5), low=Decimal(close - 5),
                 close=Decimal(close), volume=Decimal(100), average_price=None, open_interest=Decimal(100))
            for minute, close in enumerate((3030, 3020))], days=[day])
        writer.commit()
        config = self.config((contract,), end_day=day, minutes=1, slippage_ticks=1)

        def morning(final_high):
            data = lab_data.open_data(self.directory, config)
            data.product("SHFE", "rb")[contract].days[day]["high"] = Decimal(final_high)
            item = lab_data.contract_input(data, config, contract, day, day)
            engine = asterion_engine.Replay(lab_data.raw(config.deposit), [item], [],
                                            (10 * lab_data.R, 10 * lab_data.R, 10, 10 * lab_data.R))
            while not engine.finished:
                while not engine.day_done:
                    engine.next()
                    engine.want(0, lab_data.R)
                    engine.decide()
                engine.settle()
            return item, engine.fills()

        before, before_fills = morning(3045)
        after, after_fills = morning(3046)
        self.assertEqual(after_fills, before_fills)
        self.assertEqual([fill[3] for fill in before_fills], [3021 * lab_data.R])
        self.assertEqual(before["price_increment"], lab_data.R)
        self.assertEqual(after["price_increment"], lab_data.R)

    def test_each_contract_uses_its_pinned_price_increment(self):
        symbols = ("SHFE/rb/2026-05", "SHFE/rb/2026-10")
        pinned = self.config(symbols)
        writer = Warehouse(self.directory).writer()
        writer.put_rows("price_ticks/SHFE", "price_ticks", [
            price_tick(symbol, tick) for symbol, tick in zip(symbols, ("2", "0.00000001"))])
        writer.commit()
        current = self.config(symbols)
        for config, ticks in ((pinned, [lab_data.R, lab_data.R]),
                              (current, [2 * lab_data.R, 1])):
            with self.subTest(version=config.dataset_version):
                contracts, _, _ = lab_data.prepare(lab_data.open_data(self.directory, config), config)
                self.assertEqual([item["price_increment"] for item in contracts], ticks)
                self.assertEqual([item["increments"] for item in contracts], [[], []])

    def test_product_price_ticks_apply_to_each_delivery_month(self):
        symbols = ("SHFE/rb/2026-05", "SHFE/rb/2026-10")
        writer = Warehouse(self.directory).writer()
        writer.put_rows("price_ticks/SHFE", "price_ticks", [
            {**price_tick(symbols[0], "2"), "contract": None},
            {**price_tick("SHFE/cu/2026-05", "10"), "contract": None}])
        writer.commit()
        config = self.config(symbols)
        contracts, _, _ = lab_data.prepare(lab_data.open_data(self.directory, config), config)
        self.assertEqual([item["price_increment"] for item in contracts], [2 * lab_data.R] * 2)

    def test_shipped_exchange_rules_cover_six_exchanges_from_2016_to_2026_offline(self):
        rules = json.loads((Path(__file__).resolve().parents[2]
                            / "apps/services/warehouse/config/exchange_rules.json").read_text())
        writer = Warehouse(self.directory).writer()
        sample_days = [datetime.date(2016, 1, 4), datetime.date(2018, 5, 16),
                       datetime.date(2020, 6, 1), datetime.date(2023, 11, 7),
                       datetime.date(2024, 12, 18), datetime.date(2026, 5, 11)]
        chosen = ("SHFE/au/2026-12", "INE/ec/2026-12", "DCE/p/2026-09",
                  "CZCE/oi/2026-09", "CFFEX/ts/2026-12", "GFEX/lc/2026-12")
        for exchange, section in rules["price_ticks"].items():
            writer.put_rows(f"price_ticks/{exchange}", "price_ticks", [
                dict(exchange=exchange, product=product, contract=item.get("contract"),
                     effective_from=item["from"], effective_until=item.get("until", "2100-01-01"),
                     price_tick=Decimal(item["tick"]),
                     source_url=item.get("source_url", section["source_url"]))
                for product, items in section["products"].items() for item in items])
        for symbol in chosen:
            exchange, product, month = symbol.split("/")
            for year in range(2016, 2027):
                span = [datetime.date(year, 1, 1) + datetime.timedelta(days=n)
                        for n in range(366) if (datetime.date(year, 1, 1) + datetime.timedelta(days=n)).year == year]
                writer.put_rows(f"calendar/{exchange}/{year}", "calendar", [
                    dict(exchange=exchange, day=d.isoformat(), open=d in sample_days,
                         previous_trading_day=None) for d in span])
            writer.put_rows(f"contracts/{exchange}", "contracts", [dict(
                exchange=exchange, contract=symbol, product=product, delivery_month=month,
                source_instrument=symbol, name=symbol, list_date="2015-01-01",
                delist_date="2026-12-31", last_delivery_date=None, multiplier=Decimal(10),
                per_unit=Decimal(1), trade_unit="吨", quote_unit="元/吨",
                tick_description="", delivery_description="", trading_hours="")])
            bars = [{**daily(symbol, d, 5000 + n * 100, 1000),
                     "high": Decimal(5000 + n * 100 + 100),
                     "low": Decimal(5000 + n * 100 - 100)}
                    for n, d in enumerate(sample_days)]
            for d in sample_days:
                writer.put_rows(f"settlement/{exchange}/{d.isoformat()}", "settlement",
                                [settlement(symbol, d)])
            for ym in sorted({d.isoformat()[:7] for d in sample_days}):
                writer.add_days(exchange, ym, [b for b in bars if b["day"].startswith(ym)],
                                [b["day"] for b in bars if b["day"].startswith(ym)])
        version = writer.commit().identity
        config = self.config(chosen, dataset_version=version, deposit=Decimal("10000000"),
                             begin_day="2016-01-04", end_day="2026-05-11", params={"fast": 2, "slow": 4})
        backtest.run(self.directory, "six-exchanges-decade", config)
        (row,) = [r for r in Runs(self.directory).list() if r["id"] == "six-exchanges-decade"]
        self.assertEqual(row["state"], "succeeded", row["error"])

    def test_a_backtest_requires_price_ticks_for_each_trading_day(self):
        symbol = "SHFE/rb/2026-05"
        first, second, third = [day.isoformat() for day in DAYS[:3]]
        cases = [([], first),
                 ([price_tick(symbol, end=second)], second),
                 ([price_tick(symbol, end=second), price_tick(symbol, begin=third)], second),
                 ([price_tick(symbol), price_tick(symbol, "2", begin=second)], second),
                 ([price_tick(symbol), {**price_tick(symbol, "2"), "contract": None}], first),
                 ([price_tick(symbol, "0")], first),
                 ([price_tick(symbol, begin=first, end=first)], first),
                 ([{**price_tick(symbol), "effective_until": None}], first)]
        for rows, day in cases:
            with self.subTest(rows=rows):
                writer = Warehouse(self.directory).writer()
                writer.put_rows("price_ticks/SHFE", "price_ticks", rows)
                writer.commit()
                config = self.config((symbol,))
                with self.assertRaisesRegex(ValueError, f"price tick.*{symbol}.*{day}"):
                    lab_data.prepare(lab_data.open_data(self.directory, config), config)

    def test_price_tick_changes_apply_to_night_session_fills_by_trading_day(self):
        import asterion_engine

        symbol = "SHFE/rb/2026-05"
        first, second = [day.isoformat() for day in DAYS[:2]]
        writer = Warehouse(self.directory).writer()
        writer.put_rows("price_ticks/SHFE", "price_ticks", [
            {**price_tick(symbol, "1", end=second), "contract": None},
            {**price_tick(symbol, "2", begin=second), "contract": None},
            price_tick(symbol, "2", begin=second, source="https://example.test/second-source")])
        for day, closes in zip(DAYS[:2], ((3030, 3020), (3030, 3040))):
            evening = day - datetime.timedelta(days=3 if day.weekday() == 0 else 1)
            start = int(datetime.datetime.combine(evening, datetime.time(21), lab_data.BEIJING).timestamp()) * 1000
            writer.put_rows(f"minutes/SHFE/{day}/rb/2026-05", "minutes", [
                dict(exchange="SHFE", product="rb", contract=symbol, day=day.isoformat(),
                     start_ms=start + minute * 60000, partial=False,
                     open=Decimal(close), high=Decimal(close + 10), low=Decimal(close - 10),
                     close=Decimal(close), volume=Decimal(100), average_price=None, open_interest=Decimal(100))
                for minute, close in enumerate(closes)], days=[day.isoformat()])
        writer.commit()
        config = self.config((symbol,), end_day=second, minutes=1, slippage_ticks=1)
        contracts, _, _ = lab_data.prepare(lab_data.open_data(self.directory, config), config)
        self.assertEqual(contracts[0]["price_increment"], lab_data.R)
        self.assertEqual(contracts[0]["increments"], [(second, 2 * lab_data.R)])
        engine = asterion_engine.Replay(lab_data.raw(config.deposit), contracts, [],
                                        (10 * lab_data.R, 10 * lab_data.R, 10, 10 * lab_data.R))
        while not engine.finished:
            while not engine.day_done:
                bar, = engine.next()
                engine.want(0, lab_data.R if bar[4] == first else 0)
                engine.decide()
            engine.settle()
        self.assertEqual([fill[3] for fill in engine.fills()], [3021 * lab_data.R, 3038 * lab_data.R])
        # Monday's first fill came on Friday night: it belongs to Monday, at Friday's time.
        fill = engine.fills()[0]
        self.assertEqual(fill[6], first)
        self.assertEqual(datetime.datetime.fromtimestamp(fill[5] / 10 ** 9, lab_data.BEIJING).date(),
                         DAYS[0] - datetime.timedelta(days=3))
        self.assertEqual(engine.orders()[0][9], first)
        later = self.config((symbol,), begin_day=second, end_day=second, minutes=1)
        contracts, _, _ = lab_data.prepare(lab_data.open_data(self.directory, later), later)
        self.assertEqual(contracts[0]["price_increment"], 2 * lab_data.R)
        self.assertEqual(contracts[0]["increments"], [])

    def test_a_run_reads_its_pinned_version_when_new_data_are_published(self):
        config = self.config(("SHFE/rb/2026-05",))
        current = self.publish_incomplete()
        self.assertNotEqual(config.dataset_version, current)
        backtest.run(self.directory, "pinned", config)
        record = Runs(self.directory).record("pinned")
        self.assertEqual(record["data"]["dataset_version"], config.dataset_version)
        self.assertEqual(Runs(self.directory).list()[0]["state"], "succeeded")
        self.assertEqual(len(Runs(self.directory).table("pinned", "settlements")), len(DAYS))
        with self.assertRaisesRegex(ValueError, "unreadable dataset version"):
            backtest.run(self.directory, "unavailable", self.config(
                ("SHFE/rb/2026-05",), dataset_version="a" * 64))
        self.assertFalse((Runs(self.directory).root / "unavailable").exists())

    def test_admission_pins_one_research_version_for_days_and_minutes(self):
        service = Service("lab", self.directory, type("Log", (), {"write": lambda *a, **k: None})())
        request = self.sweep_request("sources", [2], [4], 1).start_sweep.base
        request.period = Period.PERIOD_MINUTES_1
        with self.assertRaisesRegex(ValueError, "has no minutes partitions"):
            service.pin_backtest(request)
        writer = Warehouse(self.directory).writer()
        bar = dict(exchange="SHFE", product="rb", contract="SHFE/rb/2026-05",
                   day=DAYS[0].isoformat(), start_ms=1767574800000, partial=False,
                   open=Decimal(3000), high=Decimal(3005), low=Decimal(2995), close=Decimal(3000),
                   volume=Decimal(100), average_price=None, open_interest=Decimal(100))
        key = f"minutes/SHFE/{DAYS[0].isoformat()}/rb/2026-05"
        writer.put_rows(key, "minutes", [bar], days=[bar["day"]])
        version = writer.commit().identity
        pinned = service.pin_backtest(request)
        self.assertEqual(pinned.pinned.dataset_version, version)
        writer.put_rows(key, "minutes", [{**bar, "close": Decimal(3010)}], days=[bar["day"]])
        self.assertNotEqual(writer.commit().identity, version)
        data = lab_data.open_data(self.directory, backtest.config_of(pinned))
        self.assertEqual(data.version.identity, version)
        rows = data.minute_rows(bar["contract"], bar["day"], bar["day"])
        self.assertEqual(chart.minute_bars(rows, 1, bar["contract"])[0]["close"], Decimal(3000))

    def test_contract_terms_and_dominant_rolls_are_read_from_the_dataset(self):
        writer = Warehouse(self.directory).writer()
        writer.put_rows("price_ticks/SHFE", "price_ticks", [
            price_tick("SHFE/rb/2026-05"), price_tick("SHFE/rb/2026-10", "0.2")])
        writer.commit()
        data = lab_data.Data(Warehouse(self.directory), DAYS[0].isoformat(), DAYS[-1].isoformat())
        self.assertEqual(data.multiplier("SHFE", "SHFE/rb/2026-05"), Decimal(10))
        contracts, series, first = lab_data.prepare(data, self.config(("SHFE/rb",)))
        self.assertEqual([item["price_increment"] for item in contracts], [lab_data.R, lab_data.R // 5])
        # 2605 until day 15 rolls into 2610, which joins a day before the roll.
        self.assertEqual([item["symbol"] for item in contracts], ["SHFE/rb/2026-05", "SHFE/rb/2026-10"])
        (rolls,) = series
        self.assertEqual(rolls,
                         [(DAYS[1].isoformat(), 0), (DAYS[16].isoformat(), 1)])
        self.assertEqual(contracts[1]["bars"][0][0], DAYS[15].isoformat())
        self.assertEqual(contracts[0]["bars"][-1][0], DAYS[-1].isoformat())
        # Starting after the first stored day uses the previous trading day as anchor,
        # so the dominant series is active from begin_day itself.
        anchored = self.config(("SHFE/rb",), begin_day=DAYS[5].isoformat())
        _, anchored_series, _ = lab_data.prepare(
            lab_data.Data(Warehouse(self.directory), anchored.begin_day, anchored.end_day), anchored)
        self.assertEqual(anchored_series, [[(DAYS[5].isoformat(), 0), (DAYS[16].isoformat(), 1)]])

    def test_a_series_rejects_missing_daily_partitions(self):
        store = Warehouse(self.directory)
        original = store.read(store.current(), "daily/SHFE/2026-01").to_dicts()
        for missing in (DAYS[0], DAYS[10]):
            with self.subTest(missing=missing):
                rows = [dict(row, day=row["day"].isoformat()) for row in original
                        if row["day"] != missing]
                writer = store.writer()
                writer.put_rows("daily/SHFE/2026-01", "daily", rows,
                                days=sorted({row["day"] for row in rows}))
                writer.commit()
                config = self.config(("SHFE/rb",))
                with self.assertRaisesRegex(ValueError, f"daily bars of SHFE are not stored on {missing}"):
                    lab_data.prepare(lab_data.open_data(self.directory, config), config)

    def test_later_days_never_change_what_a_series_showed_before(self):
        import asterion_engine

        class Watch(Strategy):
            def __init__(self):
                super().__init__()
                self.seen = []

            def on_bar(self, ctx, bar):
                self.seen.append(list(ctx.history(bar.symbol, "close", 100)))

        def seen(end_day):
            config = self.config(("SHFE/rb",), end_day=end_day)
            contracts, series, first = lab_data.prepare(lab_data.open_data(self.directory, config), config)
            engine = asterion_engine.Replay(lab_data.raw(config.deposit), contracts, series,
                                            (10 * lab_data.R, 10 * lab_data.R, 10, 10 * lab_data.R))
            strategy = Watch()
            backtest.replay(engine, strategy, {engine.unit(index): symbol for symbol, index in first.items()},
                            contracts, config)
            return strategy.seen

        # The series rolls into 2610 on day 16.
        before, after = seen(DAYS[15].isoformat()), seen(DAYS[-1].isoformat())
        self.assertEqual(after[:len(before)], before)
        self.assertNotEqual(after[-1][:len(before[-1])], before[-1])

    def test_roll_yield_is_unscaled_across_rolls_and_works_in_daily_and_minute_replays(self):
        import asterion_engine
        from asterion_lab import dominant

        def carry_fn(roll_yield):
            return roll_yield

        class WatchRollYield(Strategy):
            def __init__(self):
                super().__init__()
                self.bars = []
                self.history_after_roll = None
                self.factor_values = []

            def on_bar(self, ctx, bar):
                self.bars.append((bar.time.date(), bar.contract, bar.roll_yield))
                self.factor_values.append(ctx.factor(carry_fn, bar.symbol, 1))
                if bar.contract == "SHFE/rb/2026-10" and self.history_after_roll is None:
                    self.history_after_roll = list(ctx.history(bar.symbol, "roll_yield", 100))

        # Daily dominant series: 2026-05 -> 2026-10 roll on DAYS[16].
        config = self.config(("SHFE/rb",))
        data = lab_data.open_data(self.directory, config)
        stored = data.product("SHFE", "rb")
        contracts, series, first = lab_data.prepare(data, config)
        engine = asterion_engine.Replay(lab_data.raw(config.deposit), contracts, series,
                                        (10 * lab_data.R, 10 * lab_data.R, 10, 10 * lab_data.R))
        watch = WatchRollYield()
        backtest.replay(engine, watch, {engine.unit(index): symbol for symbol, index in first.items()},
                        contracts, config)
        # Before the roll, 2026-05 vs 2026-10 gives exact annualized roll yield.
        day1_close_near = Decimal(stored["SHFE/rb/2026-05"].days[DAYS[1].isoformat()]["close"])
        day1_close_far = Decimal(stored["SHFE/rb/2026-10"].days[DAYS[1].isoformat()]["close"])
        expected_day1 = float(dominant.annualized_roll_yield(
            day1_close_near, day1_close_far, "2026-05", "2026-10"))
        self.assertEqual(watch.bars[0][2], expected_day1)
        self.assertEqual(watch.factor_values[0], expected_day1)
        # Across the roll to 2026-10 (the last month), earlier roll_yield history stays unscaled
        # and the new bar has NaN (no later month).
        self.assertIsNotNone(watch.history_after_roll)
        self.assertEqual(watch.history_after_roll[0], expected_day1)
        self.assertTrue(math.isnan(watch.history_after_roll[-1]))

        # Fixed single contract receives NaN roll_yield.
        fixed_cfg = self.config(("SHFE/rb/2026-05",))
        fc, fs, ff = lab_data.prepare(lab_data.open_data(self.directory, fixed_cfg), fixed_cfg)
        fe = asterion_engine.Replay(lab_data.raw(fixed_cfg.deposit), fc, fs,
                                    (10 * lab_data.R, 10 * lab_data.R, 10, 10 * lab_data.R))
        fixed_watch = WatchRollYield()
        backtest.replay(fe, fixed_watch, {fe.unit(i): s for s, i in ff.items()}, fc, fixed_cfg)
        self.assertTrue(all(math.isnan(ry) for _, _, ry in fixed_watch.bars))

        # Minute dominant series: uses sub-dominant minute closes when stored, NaN when absent.
        writer = Warehouse(self.directory).writer()
        for contract, days, price_offset in (
            ("SHFE/rb/2026-05", DAYS[1:18], Decimal(0)),
            ("SHFE/rb/2026-10", DAYS[1:2] + DAYS[15:], Decimal(50)),
        ):
            for day in days:
                base_close = Decimal(stored[contract].days[day.isoformat()]["close"])
                start = int(datetime.datetime.combine(day, datetime.time(9), lab_data.BEIJING)
                            .timestamp()) * 1000
                writer.put_rows(f"minutes/SHFE/{day.isoformat()}/rb/{contract[-7:]}", "minutes", [
                    dict(exchange="SHFE", product="rb", contract=contract, day=day.isoformat(),
                         start_ms=start + minute * 60000, partial=False,
                         open=base_close + price_offset, high=base_close + price_offset,
                         low=base_close + price_offset, close=base_close + price_offset,
                         volume=Decimal(10), average_price=None, open_interest=Decimal(900))
                    for minute in range(5)], days=[day.isoformat()])
        writer.commit()
        m_cfg = self.config(("SHFE/rb",), minutes=1)
        mc, ms, mf = lab_data.prepare(lab_data.open_data(self.directory, m_cfg), m_cfg)
        me = asterion_engine.Replay(lab_data.raw(m_cfg.deposit), mc, ms,
                                    (10 * lab_data.R, 10 * lab_data.R, 10, 10 * lab_data.R))
        m_watch = WatchRollYield()
        backtest.replay(me, m_watch, {me.unit(i): s for s, i in mf.items()}, mc, m_cfg)
        expected_min_day1 = float(dominant.annualized_roll_yield(
            day1_close_near, day1_close_far + Decimal(50), "2026-05", "2026-10"))
        # Day 1 has stored sub-dominant minutes -> exact minute roll_yield.
        day1_bars = [ry for d, _, ry in m_watch.bars if d == DAYS[1]]
        self.assertTrue(day1_bars and all(ry == expected_min_day1 for ry in day1_bars))
        # Day 2 has no stored sub-dominant minutes -> NaN without failing.
        day2_bars = [ry for d, _, ry in m_watch.bars if d == DAYS[2]]
        self.assertTrue(day2_bars and all(math.isnan(ry) for ry in day2_bars))

    def test_near_far_returns_and_pit_fundamentals_exclude_same_day_post_close_reports(self):
        import asterion_engine
        from asterion_lab import dominant

        writer = Warehouse(self.directory).writer()
        # Publish a receipt report on DAYS[1] (without published_ms -> post-close, visible from DAYS[2] on),
        # and on DAYS[3] with an explicit published_ms at 16:00 Beijing on DAYS[4] (delayed publication ->
        # NOT visible until DAYS[5] daily 15:00 bar!).
        day1_iso, day2_iso, day3_iso, day4_iso, day5_iso = [d.isoformat() for d in DAYS[1:6]]
        delayed_pub_ms = int(datetime.datetime.combine(
            DAYS[4], datetime.time(16), lab_data.BEIJING).timestamp()) * 1000
        writer.put_rows(f"warehouse_receipts/SHFE/{day1_iso}", "warehouse_receipts", [
            dict(exchange="SHFE", product="rb", day=day1_iso, warehouse="仓库A",
                 warehouse_id="A", warehouse_type="仓库", area="上海", crop_year=None,
                 grade=None, brand=None, origin=None, unit="吨", converted=None,
                 previous_volume=Decimal(900), volume=Decimal(1000), volume_change=Decimal(100),
                 forecast_volume=None, premium=None, published_ms=None, observed_ms=1),
            dict(exchange="SHFE", product="rb", day=day1_iso, warehouse="合计",
                 warehouse_id=None, warehouse_type=None, area=None, crop_year=None,
                 grade=None, brand=None, origin=None, unit="吨", converted=None,
                 previous_volume=Decimal(900), volume=Decimal(1000), volume_change=Decimal(100),
                 forecast_volume=None, premium=None, published_ms=None, observed_ms=1),
        ])
        writer.put_rows(f"warehouse_receipts/SHFE/{day3_iso}", "warehouse_receipts", [
            dict(exchange="SHFE", product="rb", day=day3_iso, warehouse="仓库A",
                 warehouse_id="A", warehouse_type="仓库", area="上海", crop_year=None,
                 grade=None, brand=None, origin=None, unit="吨", converted=None,
                 previous_volume=Decimal(1000), volume=Decimal(2500), volume_change=Decimal(1500),
                 forecast_volume=None, premium=None, published_ms=delayed_pub_ms, observed_ms=1),
        ])
        writer.commit()

        seen = {}

        class WatchPit(Strategy):
            def on_bar(self, ctx, bar):
                seen[bar.time.date().isoformat()] = bar

        config = self.config(("SHFE/rb",))
        data = lab_data.open_data(self.directory, config)
        stored = data.product("SHFE", "rb")
        contracts, series, first = lab_data.prepare(data, config)
        engine = asterion_engine.Replay(lab_data.raw(config.deposit), contracts, series,
                                        (10 * lab_data.R, 10 * lab_data.R, 10, 10 * lab_data.R))
        backtest.replay(engine, WatchPit(), {engine.unit(i): s for s, i in first.items()},
                        contracts, config)

        # Same-contract near_return, far_close, and far_return on DAYS[1] use DAYS[0] -> DAYS[1].
        bar1 = seen[day1_iso]
        c_near0 = Decimal(stored["SHFE/rb/2026-05"].days[DAYS[0].isoformat()]["close"])
        c_near1 = Decimal(stored["SHFE/rb/2026-05"].days[day1_iso]["close"])
        c_far0 = Decimal(stored["SHFE/rb/2026-10"].days[DAYS[0].isoformat()]["close"])
        c_far1 = Decimal(stored["SHFE/rb/2026-10"].days[day1_iso]["close"])
        self.assertAlmostEqual(bar1.far_close, float(c_far1))
        self.assertAlmostEqual(bar1.near_return, float(dominant.simple_return(c_near1, c_near0)))
        self.assertAlmostEqual(bar1.far_return, float(dominant.simple_return(c_far1, c_far0)))

        # Strict PIT visibility:
        # - DAYS[1]'s report is post-close, so DAYS[1] daily bar sees NaN (NO same-day lookahead!).
        self.assertTrue(math.isnan(seen[day1_iso].receipt_volume))
        # - DAYS[2] sees 1000 (detail row only, NOT 2000 double-counted with 合计!).
        self.assertEqual(seen[day2_iso].receipt_volume, 1000.0)
        # - DAYS[3] report had published_ms = DAYS[4] 16:00 -> DAYS[4] 15:00 bar STILL sees 1000!
        self.assertEqual(seen[day4_iso].receipt_volume, 1000.0)
        # - DAYS[5] 15:00 bar (>= delayed_pub_ms) sees 2500!
        self.assertEqual(seen[day5_iso].receipt_volume, 2500.0)

        from asterion_lab import pit
        d = DAYS[1]
        def stamp(hour, minute):
            return int(datetime.datetime.combine(d, datetime.time(hour, minute), lab_data.BEIJING).timestamp()) * 1000

        self.assertEqual(pit.available_ms(d, stamp(15, 5), "CFFEX"), stamp(15, 15) + 1)
        self.assertEqual(pit.available_ms(d, stamp(14, 55), "SHFE"), stamp(15, 0) + 1)
        self.assertEqual(pit.available_ms(d, stamp(15, 40), "SHFE"), stamp(15, 40))

    def test_ranked_member_positions_follow_the_latest_visible_report_period(self):
        import numpy as np
        from asterion_lab import pit
        from asterion_lab.warehouse import SCHEMAS

        store = Warehouse(self.directory)
        day1, day2 = (d.isoformat() for d in DAYS[1:3])

        def stamp(day, hour):
            return int(datetime.datetime.combine(datetime.date.fromisoformat(day),
                       datetime.time(hour), lab_data.BEIJING).timestamp() * 1000)

        def publish(writer, exchange, day, rows, published, observed):
            reports = []
            for member, contract, long, short in rows:
                row = dict.fromkeys(SCHEMAS["member_positions"])
                row.update(exchange=exchange, product="p", day=day, member=member, contract=contract,
                           long_position=long, short_position=short, published_ms=published, observed_ms=observed)
                reports.append(row)
            writer.put_rows(f"member_positions/{exchange}/{day}", "member_positions", reports)

        writer = store.writer()
        shfe_rows = [("期货公司会员/境外特殊经纪参与者", None, 80, 70), ("非期货公司会员", None, 20, 30),
                     ("席位甲", "SHFE/p/2026-06", 8, 7), ("席位乙", "SHFE/p/2026-07", 2, 1)]
        czce_rows = [("席位甲", None, 9, 4), ("席位甲", "CZCE/p/2026-06", 6, 3)]
        publish(writer, "SHFE", day1, shfe_rows, stamp(day2, 21), stamp(day2, 22))
        publish(writer, "SHFE", day2, shfe_rows, stamp(day2, 16), stamp(day2, 22))
        publish(writer, "CZCE", day2, czce_rows, None, stamp(day2, 21))
        original = writer.commit()

        def values(version, exchange, times, expected):
            reports = pit.load_exchange_pit(store, version, exchange, day1, day2)
            scalar = [reports.lookup("p", day2, t)[1:3] for t in times]
            columns = reports.lookup_columns("p", [day2], np.zeros(len(times), dtype=int),
                                             np.asarray(times, dtype=np.int64) * 1_000_000)
            np.testing.assert_equal(scalar, expected)
            np.testing.assert_equal(columns[:, 1:3], expected)
            return reports.latest_snapshot("p")["member"]

        times = [stamp(day2, h) for h in (15, 16, 20, 21)]
        missing = (float("nan"), float("nan"))
        self.assertEqual(values(original, "SHFE", times, [missing, (10, 8), (10, 8), (10, 8)]),
                         (times[1], day2, 10, 8))
        self.assertEqual(values(original, "CZCE", times, [missing, missing, missing, (9, 4)]),
                         (times[3], day2, 9, 4))
        writer = store.writer()
        publish(writer, "CZCE", day2, [("席位甲", None, 11, 5)], None, stamp(day2, 22))
        corrected = writer.commit()
        self.assertEqual(values(corrected, "CZCE", [times[3], stamp(day2, 22)], [missing, (11, 5)]),
                         (stamp(day2, 22), day2, 11, 5))
        self.assertEqual(values(original, "CZCE", [times[3]], [(9, 4)]), (times[3], day2, 9, 4))

    def test_incomplete_timestamps_leave_the_selected_report_unavailable(self):
        from asterion_lab import pit
        from asterion_lab.warehouse import SCHEMAS

        store = Warehouse(self.directory)
        writer = store.writer()
        day = DAYS[2].isoformat()
        for table, value in (("member_positions", {"member": "席位甲", "long_position": 2}),
                             ("warehouse_receipts", {"warehouse": "上海", "volume": 2})):
            row = dict.fromkeys(SCHEMAS[table])
            row.update(exchange="SHFE", product="p", day=day, **value)
            rows = [{**row, "product": "p", "observed_ms": 1}, row, {**row, "product": "q", "observed_ms": 0}]
            writer.put_rows(f"{table}/SHFE/{day}", table, rows)
        reports = pit.load_exchange_pit(store, writer.commit(), "SHFE", day, day)
        for product in ("p", "q"):
            self.assertIsNone(reports.latest_snapshot(product))

    def test_a_contract_and_a_series_from_start_to_record(self):
        for identity, symbols in (("contract", ("SHFE/rb/2026-05",)), ("series", ("SHFE/rb",))):
            with self.subTest(symbols=symbols):
                backtest.run(self.directory, identity, self.config(symbols))
                runs = Runs(self.directory)
                (row,) = [row for row in runs.list() if row["id"] == identity]
                self.assertEqual(row["state"], "succeeded", row["error"])
                fills = runs.table(identity, "fills")
                orders = runs.table(identity, "orders")
                self.assertGreater(fills.height, 1)
                self.assertEqual(set(orders["symbol"]), set(symbols))
                # Long while rising, short while falling: a buy, then sells.
                self.assertEqual(fills["side"][0], "buy")
                self.assertIn("sell", fills["side"].to_list())
                settlements = runs.table(identity, "settlements")
                self.assertEqual(settlements.height, len(DAYS) - (1 if symbols == ("SHFE/rb",) else 0))
                self.assertIsNotNone(row["metrics"]["total_return"])
        self.assertIn("SHFE/rb/2026-10", set(Runs(self.directory).table("series", "fills")["contract"]))

    def test_minute_runs_report_absent_periods_and_keep_zero_volume_distinct(self):
        writer = Warehouse(self.directory).writer()
        contract = "SHFE/rb/2026-05"
        monday, tuesday = DAYS[5:7]
        for day in (monday, tuesday):
            midnight = datetime.datetime.combine(day, datetime.time(), lab_data.BEIJING)
            sessions = [(midnight, 540, 615), (midnight, 630, 690), (midnight, 810, 900)]
            if day == monday:
                sessions.insert(0, (midnight - datetime.timedelta(days=3), 1260, 1380))
            rows = []
            for base, begin, end in sessions:
                for slot in range(begin, end):
                    if day == monday and (545 <= slot < 550 or slot == 552):
                        continue
                    zero = day == monday and 555 <= slot < 560
                    price = None if zero else Decimal(3000)
                    rows.append(dict(exchange="SHFE", product="rb", contract=contract,
                                     day=day.isoformat(), start_ms=int(base.timestamp()) * 1000 + slot * 60_000,
                                     partial=day == tuesday and slot == 543, open=price, high=price,
                                     low=price, close=price, volume=Decimal(0 if zero else 100),
                                     average_price=None, open_interest=Decimal(900)))
            writer.put_rows(f"minutes/SHFE/{day.isoformat()}/rb/2026-05", "minutes", rows,
                            days=[day.isoformat()])
        writer.commit()
        monday, tuesday = monday.isoformat(), tuesday.isoformat()
        for period, partial, missing, marks in ((1, [tuesday], [6, 120], 558),
                                                 (5, [monday, tuesday], [1, 24], 110)):
            with self.subTest(minutes=period):
                identity = f"coverage-{period}"
                backtest.run(self.directory, identity, self.config(
                    (contract,), begin_day=monday, end_day=tuesday, minutes=period))
                runs = Runs(self.directory)
                data = runs.record(identity)["data"]
                self.assertEqual(data["excluded"], {"bars": len(partial), "days": partial})
                self.assertEqual(data["minute_coverage"], [dict(contract=contract,
                    missing={monday: missing[0], tuesday: missing[1]}, zero_volume_minutes=5,
                    unchecked_days=[])])
                self.assertEqual((runs.table(identity, "equity")["event"] == "mark").sum(), marks)

    def test_minutes_missing_on_a_settled_day_stop_the_run(self):
        writer = Warehouse(self.directory).writer()
        day = DAYS[0].isoformat()
        start = int(datetime.datetime.combine(DAYS[0], datetime.time(9), lab_data.BEIJING).timestamp()) * 1000
        writer.put_rows(f"minutes/SHFE/{day}/rb/2026-05", "minutes", [
            dict(exchange="SHFE", product="rb", contract="SHFE/rb/2026-05", day=day,
                 start_ms=start + minute * 60000, partial=False, open=Decimal(3000),
                 high=Decimal(3005), low=Decimal(2995), close=Decimal(3000), volume=Decimal(100),
                 average_price=None, open_interest=Decimal(900)) for minute in range(10)], days=[day])
        writer.commit()
        with self.assertRaises(ValueError):
            backtest.run(self.directory, "gap", self.config(("SHFE/rb/2026-05",), minutes=1))
        (row,) = Runs(self.directory).list()
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["error"], f"minutes of SHFE/rb/2026-05 are not stored on "
                                       f"{DAYS[1].isoformat()} to {DAYS[-1].isoformat()} (29 days)")

    def test_a_run_requires_calendar_status_for_every_requested_date(self):
        contract = "SHFE/rb/2026-05"
        warehouse = Warehouse(self.directory)
        writer = warehouse.writer()
        calendar = warehouse.read(writer.base, "calendar/SHFE/2026").to_dicts()
        for row in calendar:
            row["day"] = row["day"].isoformat()
        for day in DAYS:
            start = int(datetime.datetime.combine(day, datetime.time(9), lab_data.BEIJING).timestamp()) * 1000
            writer.put_rows(f"minutes/SHFE/{day.isoformat()}/rb/2026-05", "minutes", [
                dict(exchange="SHFE", product="rb", contract=contract, day=day.isoformat(),
                     start_ms=start, partial=False, open=Decimal(3000), high=Decimal(3005),
                     low=Decimal(2995), close=Decimal(3000), volume=Decimal(100),
                     average_price=None, open_interest=Decimal(900))], days=[day.isoformat()])
        writer.commit()
        closed = (DAYS[4] + datetime.timedelta(days=1)).isoformat()
        extended = (DAYS[-1] + datetime.timedelta(days=3)).isoformat()
        first_missing = (DAYS[-1] + datetime.timedelta(days=1)).isoformat()
        for damage, end, missing in (("tail", extended, f"{first_missing} to {extended} (3 days)"),
                                     ("closed", DAYS[-1].isoformat(), closed),
                                     ("status", DAYS[-1].isoformat(), closed)):
            with self.subTest(damage=damage):
                writer = warehouse.writer()
                rows = [dict(row, open=None) if damage == "status" and row["day"] == closed else row
                        for row in calendar if damage != "closed" or row["day"] != closed]
                writer.put_rows("calendar/SHFE/2026", "calendar", rows)
                writer.commit()
                for minutes in (0, 1):
                    identity = f"{damage}-{minutes}"
                    with self.assertRaises(ValueError) as failure:
                        backtest.run(self.directory, identity, self.config(
                            (contract,), end_day=end, minutes=minutes))
                    self.assertEqual(str(failure.exception), f"the calendar of SHFE is incomplete on {missing}")
                    self.assertEqual(Runs(self.directory).get(identity)["state"], "failed")

    def test_a_listed_open_day_cannot_disappear_from_a_run(self):
        from warehouse_fixture import daily

        contract, missing = "SHFE/rb/2026-05", DAYS[1].isoformat()
        for damage, message in (("row", "daily bars of {contract} are not stored on {missing}"),
                                ("settlement", "settlement prices of {contract} are missing on {missing}"),
                                ("prices", "minutes of {contract} are not stored on {missing}")):
            with self.subTest(damage=damage):
                writer = Warehouse(self.directory).writer()
                rows = [daily("SHFE/rb/2026-10", day, 3000, 1000) for day in DAYS[:3]]
                for day in DAYS[:3]:
                    if day == DAYS[1] and damage == "row":
                        continue
                    row = daily(contract, day, 3000, 1000, auction=day != DAYS[1] or damage != "prices")
                    if day == DAYS[1] and damage == "settlement":
                        row["settlement"] = None
                    rows.append(row)
                writer.put_rows("daily/SHFE/2026-01", "daily", rows,
                                days=[day.isoformat() for day in DAYS[:3]])
                for day in (DAYS[0], DAYS[2]):
                    start = int(datetime.datetime.combine(day, datetime.time(9), lab_data.BEIJING).timestamp()) * 1000
                    writer.put_rows(f"minutes/SHFE/{day.isoformat()}/rb/2026-05", "minutes", [
                        dict(exchange="SHFE", product="rb", contract=contract, day=day.isoformat(),
                             start_ms=start, partial=False, open=Decimal(3000), high=Decimal(3005),
                             low=Decimal(2995), close=Decimal(3000), volume=Decimal(100),
                             average_price=None, open_interest=Decimal(900))], days=[day.isoformat()])
                writer.commit()
                for minutes in (0, 1):
                    identity = f"{damage}-{minutes}"
                    expected = "daily prices of {contract} are missing on {missing}" \
                        if damage == "prices" and not minutes else message
                    with self.assertRaisesRegex(ValueError, expected.format(contract=contract, missing=missing)):
                        backtest.run(self.directory, identity, self.config(
                            (contract,), end_day=DAYS[2].isoformat(), minutes=minutes))
                    self.assertEqual(Runs(self.directory).get(identity)["state"], "failed")

    def test_coverage_respects_listed_life_and_zero_volume_days(self):
        from warehouse_fixture import contract_row, daily

        contract = "SHFE/rb/2026-05"
        writer = Warehouse(self.directory).writer()
        listed = contract_row(contract)
        listed.update(list_date=DAYS[1].isoformat(), delist_date=DAYS[3].isoformat())
        writer.put_rows("contracts/SHFE", "contracts", [listed, contract_row("SHFE/rb/2026-10")])
        rows = []
        for day in DAYS[1:4]:
            row = daily(contract, day, 3000, 1000, auction=day != DAYS[2])
            if day == DAYS[2]:
                row.update(volume=Decimal(0), amount=Decimal(0))
            rows.append(row)
        writer.put_rows("daily/SHFE/2026-01", "daily", rows,
                        days=[day.isoformat() for day in DAYS[1:4]])
        for day in (DAYS[1], DAYS[3]):
            start = int(datetime.datetime.combine(day, datetime.time(9), lab_data.BEIJING).timestamp()) * 1000
            writer.put_rows(f"minutes/SHFE/{day.isoformat()}/rb/2026-05", "minutes", [
                dict(exchange="SHFE", product="rb", contract=contract, day=day.isoformat(),
                     start_ms=start, partial=False, open=Decimal(3000), high=Decimal(3005),
                     low=Decimal(2995), close=Decimal(3000), volume=Decimal(100),
                     average_price=None, open_interest=Decimal(900))], days=[day.isoformat()])
        writer.commit()
        for minutes in (0, 1):
            identity = f"listed-{minutes}"
            backtest.run(self.directory, identity, self.config(
                (contract,), end_day=DAYS[4].isoformat(), minutes=minutes))
            runs = Runs(self.directory)
            self.assertEqual(runs.get(identity)["state"], "succeeded")
            self.assertEqual(runs.table(identity, "settlements")["trading_day"].to_list(), DAYS[1:4])
            if minutes:
                self.assertEqual(runs.record(identity)["data"]["excluded"], {"bars": 0, "days": []})

    def test_a_strategy_that_is_not_ready_places_no_more_orders(self):
        import asterion_engine

        class Once(Strategy):
            """Wants three lots at the first bar, is ready only then and at the tenth."""
            def __init__(self):
                super().__init__()
                self.bars = 0

            def on_bar(self, ctx, bar):
                self.bars += 1
                if self.bars == 1:
                    ctx.target(bar.symbol, 3)

            def ready(self, ctx):
                return self.bars in (1, 10)

        config = self.config(("SHFE/rb/2026-05",), max_order_lots=Decimal(1))
        contracts, series, first = lab_data.prepare(lab_data.open_data(self.directory, config), config)
        contracts[0]["bars"][1] = (*contracts[0]["bars"][1][:6], 10 * lab_data.R)
        engine = asterion_engine.Replay(lab_data.raw(config.deposit), contracts, series,
                                        (lab_data.R, 10 * lab_data.R, 10, 10 * lab_data.R))
        backtest.replay(engine, Once(), {engine.unit(index): symbol for symbol, index in first.items()},
                        contracts, config)
        # One lot of the first leg; the rest of the target is never placed, and stays void once ready again.
        self.assertEqual([order[4] for order in engine.orders()], [lab_data.R])
        self.assertEqual(engine.positions[-1][2], lab_data.R)

    def test_a_paused_series_keeps_its_old_month_until_a_new_target_arrives(self):
        import asterion_engine

        class Pause(Strategy):
            def on_bar(self, ctx, bar):
                if bar.time.date() == DAYS[2]:
                    ctx.target(bar.symbol, 3)
                if bar.time.date() == DAYS[22]:
                    ctx.target(bar.symbol, 2)

            def ready(self, ctx):
                return ctx.time.date() <= DAYS[2] or ctx.time.date() >= DAYS[22]

        config = self.config(("SHFE/rb",), max_order_lots=Decimal(1))
        contracts, series, first = lab_data.prepare(lab_data.open_data(self.directory, config), config)
        contracts[0]["bars"][2] = (*contracts[0]["bars"][2][:6], 10 * lab_data.R)
        engine = asterion_engine.Replay(lab_data.raw(config.deposit), contracts, series,
                                        (lab_data.R, 10 * lab_data.R, 10, 10 * lab_data.R))
        backtest.replay(engine, Pause(), {engine.unit(index): symbol for symbol, index in first.items()},
                        contracts, config)
        held = [row for row in engine.positions
                if DAYS[3].isoformat() <= row[0] <= DAYS[22].isoformat()]
        self.assertEqual([row[0] for row in held], [day.isoformat() for day in DAYS[3:23]])
        self.assertTrue(all(row[1:4] == (0, lab_data.R, 0) for row in held))
        self.assertEqual([fill[5] for fill in engine.fills()
                          if fill[5] <= lab_data.close_ns(DAYS[22].isoformat())],
                         [lab_data.close_ns(DAYS[3].isoformat())])
        self.assertEqual(engine.positions[-1][1:4], (1, 2 * lab_data.R, 0))

    def test_a_series_month_needs_minutes_only_while_it_trades(self):
        import asterion_engine

        # 2026-05 is dominant until its handover on DAYS[16]; 2026-10 joins on DAYS[15].
        writer = Warehouse(self.directory).writer()
        stored = lab_data.open_data(self.directory, self.config(("SHFE/rb",))).product("SHFE", "rb")
        for contract, days in (("SHFE/rb/2026-05", DAYS[1:18]), ("SHFE/rb/2026-10", DAYS[15:])):
            for day in days:
                close = Decimal(stored[contract].days[day.isoformat()]["close"])
                start = int(datetime.datetime.combine(day, datetime.time(9), lab_data.BEIJING)
                            .timestamp()) * 1000
                writer.put_rows(f"minutes/SHFE/{day.isoformat()}/rb/{contract[-7:]}", "minutes", [
                    dict(exchange="SHFE", product="rb", contract=contract, day=day.isoformat(),
                         start_ms=start + minute * 60000, partial=False, open=close, high=close,
                         low=close, close=close, volume=Decimal(10), average_price=None,
                         open_interest=Decimal(900)) for minute in range(10)], days=[day.isoformat()])
        writer.commit()
        backtest.run(self.directory, "dominant", self.config(("SHFE/rb",), minutes=1))
        (row,) = Runs(self.directory).list()
        self.assertEqual(row["state"], "succeeded", row["error"])

        class Pause(Strategy):
            def on_bar(self, ctx, bar):
                if bar.time.date() == DAYS[2]:
                    ctx.target(bar.symbol, 3)

            def ready(self, ctx):
                return ctx.time.date() <= DAYS[2]

        config = self.config(("SHFE/rb",), minutes=1)
        contracts, series, first = lab_data.prepare(lab_data.open_data(self.directory, config), config)
        engine = asterion_engine.Replay(lab_data.raw(config.deposit), contracts, series,
                                        (lab_data.R, 10 * lab_data.R, 10, 10 * lab_data.R))
        backtest.replay(engine, Pause(), {engine.unit(index): symbol for symbol, index in first.items()},
                        contracts, config)
        with self.assertRaisesRegex(ValueError, f"prices of SHFE/rb/2026-05 are missing on "
                                                f"{DAYS[18].isoformat()} to .*, while it is held"):
            backtest.held_without_prices(engine, contracts)

    def test_a_series_ignores_missing_prices_after_leaving_the_old_month(self):
        import asterion_engine

        store = Warehouse(self.directory)
        writer = store.writer()
        rows = store.read(writer.base, "daily/SHFE/2026-01").to_dicts()
        for row in rows:
            if row["contract"] == "SHFE/rb/2026-05" and row["day"] >= DAYS[18]:
                row["open"] = None
            row["day"] = row["day"].isoformat()
        writer.put_rows("daily/SHFE/2026-01", "daily", rows,
                        days=[day.isoformat() for day in DAYS])
        writer.commit()
        config = self.config(("SHFE/rb",))
        backtest.run(self.directory, "rolled", config)
        self.assertEqual(Runs(self.directory).get("rolled")["state"], "succeeded")

        class Pause(Strategy):
            def on_bar(self, ctx, bar):
                if bar.time.date() == DAYS[2]:
                    ctx.target(bar.symbol, 1)

            def ready(self, ctx):
                return ctx.time.date() <= DAYS[2]

        contracts, series, first = lab_data.prepare(lab_data.open_data(self.directory, config), config)
        engine = asterion_engine.Replay(lab_data.raw(config.deposit), contracts, series,
                                        (lab_data.R, 10 * lab_data.R, 10, 10 * lab_data.R))
        backtest.replay(engine, Pause(), {engine.unit(index): symbol for symbol, index in first.items()},
                        contracts, config)
        with self.assertRaisesRegex(ValueError, "prices of SHFE/rb/2026-05 are missing on .*while it is held"):
            backtest.held_without_prices(engine, contracts)

    def test_minute_bars_are_read_gathered_and_traded(self):
        # Ten minutes 09:00-09:10 Beijing on each of the first ten days, up
        # then down, on top of the days' settlements.
        writer = Warehouse(self.directory).writer()
        bj = datetime.timezone(datetime.timedelta(hours=8))
        for n, day in enumerate(DAYS[:10]):
            start = int(datetime.datetime.combine(day, datetime.time(9), bj).timestamp()) * 1000
            rows = []
            for minute in range(10):
                close = Decimal(3000 + 5 * (n * 10 + minute if n < 5 else 100 - n * 10 - minute))
                rows.append(dict(exchange="SHFE", product="rb", contract="SHFE/rb/2026-05",
                                 day=day.isoformat(), start_ms=start + minute * 60000, partial=False,
                                 open=close, high=close + 5, low=close - 5, close=close,
                                 volume=Decimal(100), average_price=None, open_interest=Decimal(900 + minute)))
            writer.put_rows(f"minutes/SHFE/{day.isoformat()}/rb/2026-05", "minutes", rows,
                            days=[day.isoformat()])
        writer.commit()
        for minutes, marks in ((1, 10), (5, 2)):
            with self.subTest(minutes=minutes):
                identity = f"minutes-{minutes}"
                backtest.run(self.directory, identity, self.config(
                    ("SHFE/rb/2026-05",), end_day=DAYS[9].isoformat(), minutes=minutes))
                runs = Runs(self.directory)
                (row,) = [row for row in runs.list() if row["id"] == identity]
                self.assertEqual(row["state"], "succeeded", row["error"])
                self.assertEqual(runs.record(identity)["data"]["bars"]["period"], f"{minutes}m")
                equity = runs.table(identity, "equity")
                self.assertEqual((equity["event"] == "mark").sum(), 10 * marks)
                self.assertEqual(runs.table(identity, "settlements").height, 10)
                fills = runs.table(identity, "fills")
                self.assertGreater(fills.height, 0)
                # A fill happens at a minute's end, never at the days' 15:00 label.
                self.assertTrue(all(t % (60 * 10 ** 9) == 0 for t in fills["time_ns"]))
                self.assertFalse(any(t == lab_data.close_ns(d.isoformat())
                                     for t in fills["time_ns"] for d in DAYS[:10]))
                import asterion_engine
                config = self.config(("SHFE/rb/2026-05",), end_day=DAYS[9].isoformat(),
                                     minutes=minutes)
                contracts, series, first = lab_data.prepare(lab_data.open_data(self.directory, config), config)
                engine = asterion_engine.Replay(lab_data.raw(config.deposit), contracts, series,
                                               (10 * lab_data.R, 10 * lab_data.R, 10, 10 * lab_data.R))
                class UnboundedObserver(Strategy):
                    def ready(self, ctx):
                        return False

                    def on_bar(self, ctx, bar):
                        pass

                context = backtest.warmup(engine, UnboundedObserver(),
                    {engine.unit(index): symbol for symbol, index in first.items()}, contracts)
                self.assertEqual(len(context.history("SHFE/rb/2026-05", "close", 1000)), 10 * marks)
                self.assertEqual(engine.orders(), [])
                self.assertEqual(engine.fills(), [])
        with self.assertRaisesRegex(ValueError, "backtest bars are daily or"):
            backtest.minutes_of(Period.PERIOD_WEEK)

    def test_every_example_rule_trades(self):
        examples = {"ma_cross.MaCross": {"fast": 2, "slow": 4}, "breakout.Breakout": {"entry": 3, "exit": 2},
                    "momentum.Momentum": {"lookback": 3}, "reversion.Reversion": {"window": 4, "width": 0.5}}
        for strategy, params in examples.items():
            with self.subTest(strategy=strategy):
                identity = strategy.split(".")[0]
                backtest.run(self.directory, identity, self.config(
                    ("SHFE/rb/2026-05",), strategy=strategy, params=params))
                (row,) = [row for row in Runs(self.directory).list() if row["id"] == identity]
                self.assertEqual(row["state"], "succeeded", row["error"])
                self.assertGreater(Runs(self.directory).table(identity, "fills").height, 0)

    def test_warmup_rebuilds_the_same_history_without_orders(self):
        import asterion_engine

        cases = [(("SHFE/rb/2026-05",), {}), (("SHFE/rb",), {}),
                 (("SHFE/rb/2026-05", "SHFE/rb/2026-10"),
                  dict(strategy="momentum_rank.MomentumRank",
                       params={"lookback": 2, "rebalance": 1, "weight": 0.05},
                       max_gross_weight=Decimal(1), max_net_weight=Decimal(1)))]
        for symbols, settings in cases:
            with self.subTest(symbols=symbols):
                config = self.config(symbols, **settings)
                contracts, series, first = lab_data.prepare(lab_data.open_data(self.directory, config), config)

                def engine():
                    return asterion_engine.Replay(lab_data.raw(config.deposit), contracts, series,
                                                 (10 * lab_data.R, 10 * lab_data.R, 10, 10 * lab_data.R))

                trading, warming = engine(), engine()
                units = {trading.unit(index): symbol for symbol, index in first.items()}
                strategy = repository.load(self.repository, config.strategy, config.params)
                observed = []
                traded = backtest.replay(trading, strategy, units, contracts, config,
                                        lambda bars, wanted: observed.append((bars, dict(wanted))))
                self.assertGreater(len(trading.fills()), 0)
                warmed_strategy = repository.load(self.repository, config.strategy, config.params)
                warmed = backtest.warmup(warming, warmed_strategy, units, contracts)
                self.assertEqual(warming.orders(), [])
                self.assertEqual(warming.fills(), [])
                self.assertEqual(warmed.wanted, {})
                self.assertEqual((warmed.time, warmed.mode), (traded.time, traded.mode))
                self.assertTrue(any(wanted for _, wanted in observed))
                for symbol in symbols:
                    for field in FIELDS:
                        self.assertEqual(
                            [None if math.isnan(x) else x
                             for x in warmed.history(symbol, field).tolist()],
                            [None if math.isnan(x) else x
                             for x in traded.history(symbol, field).tolist()],
                        )
                # Continue both strategies with the same next bar, preserving
                # internal counters as well as ctx.history and its target mode.
                following = [Bar(bar.symbol, bar.contract, bar.time + datetime.timedelta(days=1),
                                 bar.open, bar.high, bar.low, bar.close, bar.volume, bar.open_interest)
                             for bar in observed[-1][0]]
                self.assertEqual(step(warmed_strategy, warmed, following),
                                 step(strategy, traded, following))

    def test_a_ranking_holds_weights_of_equity(self):
        symbols = ("SHFE/rb/2026-05", "SHFE/rb/2026-10")
        config = self.config(symbols, strategy="momentum_rank.MomentumRank",
                             params={"lookback": 2, "rebalance": 1, "weight": 0.05})
        with self.assertRaisesRegex(ValueError, "budget"):
            backtest.run(self.directory, "unbudgeted", config)
        config.max_gross_weight = config.max_net_weight = Decimal(1)
        backtest.run(self.directory, "ranked", config)
        fills = Runs(self.directory).table("ranked", "fills")
        # 5% of a million at about 3000 times 10 a lot: one lot, toward zero.
        self.assertEqual(set(fills["quantity"].to_list()), {Decimal(1)})
        self.assertEqual(set(fills["contract"]), set(symbols))

        # Margin cap 0.015 scales two 0.50 weights (implied margin 0.10 at 10% rate) down to 0.075 each (2 lots).
        capped = self.config(
            symbols,
            strategy="momentum_rank.MomentumRank",
            params={"lookback": 2, "rebalance": 1, "weight": 0.5},
            max_gross_weight=Decimal(2),
            max_net_weight=Decimal(2),
            max_margin_ratio=Decimal("0.015"),
            min_rebalance_weight=Decimal("0.02"),
        )
        backtest.run(self.directory, "margin-capped", capped)
        capped_fills = Runs(self.directory).table("margin-capped", "fills")
        self.assertTrue(all(q <= Decimal(2) for q in capped_fills["quantity"].to_list()))
        rec = Runs(self.directory).record("margin-capped")
        self.assertEqual(rec["risk"]["max_margin_ratio"], "0.015")
        self.assertEqual(rec["risk"]["min_rebalance_weight"], "0.02")

    def test_volatility_weights_size_after_fees_leave_cents(self):
        # Fees of 3.25 a lot put cents into equity; inverse-volatility weights
        # have eight places. Their product needs rounding, not a failed run.
        symbols = ("SHFE/rb/2026-05", "SHFE/rb/2026-10")
        self.fees(DAYS, "3.25")
        config = self.config(symbols, strategy="momentum_rank.MomentumRank",
                             params={"lookback": 2, "rebalance": 1, "weight": 0.3, "volatility": 3},
                             max_gross_weight=Decimal(1), max_net_weight=Decimal(1))
        backtest.run(self.directory, "volatility", config)
        (row,) = Runs(self.directory).list()
        self.assertEqual(row["state"], "succeeded", row["error"])
        fees = Runs(self.directory).table("volatility", "fills")["fee"].to_list()
        self.assertTrue(any(fee % 1 for fee in fees))

    def test_statistics_of_the_run_and_of_its_holdout(self):
        config = self.config(("SHFE/rb/2026-05",), params={"fast": 2, "slow": 4}, annual_periods=252.0,
                             zero_risk_free=True, holdout_day=DAYS[20].isoformat())
        backtest.run(self.directory, "measured", config)
        (row,) = Runs(self.directory).list()
        metrics = row["metrics"]
        for name in backtest.STATISTICS:
            self.assertIn(f"development_{name}", metrics)
            self.assertIn(f"holdout_{name}", metrics)
        self.assertIsNotNone(metrics["sharpe"])
        # Shorter than a year: no annual return, as the old engine reports.
        self.assertIsNone(metrics["annual_return"])
        # The two parts compound into the whole.
        whole = (1 + metrics["development_total_return"]) * (1 + metrics["holdout_total_return"]) - 1
        self.assertAlmostEqual(whole, metrics["total_return"], places=9)
        self.assertEqual(Runs(self.directory).record("measured")["statistics"]["holdout_day"],
                         DAYS[20].isoformat())
        with self.assertRaisesRegex(ValueError, "holdout"):
            backtest.run(self.directory, "late", self.config(
                ("SHFE/rb/2026-05",), params={"fast": 2, "slow": 4}, holdout_day="2027-01-01"))

    def test_a_failed_run_is_recorded(self):
        with self.assertRaises(ValueError):
            backtest.run(self.directory, "missing", self.config(("SHFE/rb/2027-01",)))
        (row,) = Runs(self.directory).list()
        self.assertEqual((row["state"], row["error"]),
                         ("failed", "the contract table has no unique listed life of SHFE/rb/2027-01"))

    def fees(self, days, fee, today_fee=None, margin="0.1", short_margin=None):
        """The exchange's fees of SHFE/rb on `days` in a new dataset version."""
        writer = Warehouse(self.directory).writer()
        for day in days:
            writer.put_rows(f"settlement/SHFE/{day.isoformat()}", "settlement",
                            [settlement(contract, day, fee,
                                        fee if today_fee is None else today_fee,
                                        margin, short_margin)
                             for contract in ("SHFE/rb/2026-05", "SHFE/rb/2026-10")])
        writer.commit()

    def test_fees_follow_each_day_and_a_missing_one_stops_the_run(self):
        self.fees(DAYS[15:], "5", margin="0.1", short_margin="0.15")
        backtest.run(self.directory, "dated", self.config(("SHFE/rb/2026-05",)))
        fills = Runs(self.directory).table("dated", "fills")
        self.assertEqual({fee / quantity for fee, quantity in zip(fills["fee"], fills["quantity"])},
                         {Decimal(3), Decimal(5)})
        positions = Runs(self.directory).table("dated", "positions")
        short_rows = positions.filter(positions["short"] > 0)
        self.assertTrue(len(short_rows) > 0)
        for row in short_rows.iter_rows(named=True):
            self.assertEqual(row["margin"], row["short"] * row["settlement_price"] * 10 * Decimal("0.15"))
        # Daily strategies never close today's position on the same day, so a missing
        # close-today fee does not block overnight runs, while a missing open fee does.
        self.fees(DAYS[3:4], "3", today_fee="")
        backtest.run(self.directory, "overnight_ok", self.config(("SHFE/rb/2026-05",)))
        self.fees(DAYS[3:4], "")
        with self.assertRaisesRegex(ValueError, f"missing fees of SHFE/rb/2026-05 on {DAYS[3].isoformat()}"):
            backtest.run(self.directory, "missing", self.config(("SHFE/rb/2026-05",)))

    def test_targets_the_limits_refuse_are_recorded_with_their_reason(self):
        backtest.run(self.directory, "refused", self.config(
            ("SHFE/rb/2026-05",), params={"fast": 2, "slow": 4, "lots": 5}, max_gross_lots=Decimal(2),
            max_contract_lots=Decimal(2)))
        rows = Runs(self.directory).record("refused")["data"]["rejections"]
        # Long, then short: each target is refused at every bar it stands.
        self.assertEqual([(row["contract"], row["lots"], row["reason"]) for row in rows],
                         [("SHFE/rb/2026-05", "5", "gross_quantity"),
                          ("SHFE/rb/2026-05", "-5", "gross_quantity")])
        self.assertTrue(all(row["count"] > 1 and row["first_ms"] < row["last_ms"] for row in rows))

    def test_a_missing_limit_is_named(self):
        run = self.sweep_request("named", [2], [4], 1).start_sweep.base
        run.limits.max_order_lots.text = ""
        with self.assertRaisesRegex(ValueError, "max_order_lots must be a number, not ''"):
            backtest.config_of(AdmittedRun(backtest=run))


class BacktestService(BacktestCase):
    def test_outdated_research_ledger_keeps_its_records_and_standalone_backtests_work(self):
        path = self.directory / "research_ledger.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("create table research_trials (id text primary key, hypothesis_id text, "
                       "kind text, cost integer, submitted integer)")
            db.execute("insert into research_trials values ('original', 'idea', 'run', 1, 1)")

        async def scenario():
            async with self.service() as service:
                sessions = await service.reply(Request(list_research_sessions={}))
                self.assertEqual(sessions.error.code, ErrorCode.ERROR_CODE_OPERATION_FAILED)
                self.assertIn(str(path), sessions.error.message)
                request = Request(start_backtest=self.sweep_request("grid", [2], [4], 1).start_sweep.base)
                request.start_backtest.id = "budgeted"
                request.start_backtest.research.session_id = "topic"
                request.start_backtest.research.hypothesis_id = "idea"
                denied = await service.reply(request)
                self.assertEqual(denied.error.message, sessions.error.message)
                self.assertIsNone(service.runs.get("budgeted"))
                request.start_backtest.ClearField("research")
                request.start_backtest.id = "standalone"
                started = await service.reply(request)
                self.assertEqual(started.WhichOneof("result"), "start_backtest", started)
                await self.idle(service)
                result = await service.reply(Request(get_run={"id": "standalone"}))
                self.assertEqual(result.get_run.summary.state, SUCCEEDED)

        asyncio.run(scenario())
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("select id, submitted from research_trials").fetchall(), [("original", 1)])

    def test_inverted_dates_are_rejected_before_starting_a_run(self):
        async def scenario():
            async with self.service() as service:
                request = Request(id=1)
                run = request.start_backtest
                run.CopyFrom(self.sweep_request("dates", [2], [4], 1).start_sweep.base)
                run.id = "inverted-dates"
                run.first_day, run.last_day = "2026-11-26", "2026-11-25"
                response = await service.reply(request)
                self.assertEqual(response.error.code, INVALID)
                self.assertEqual(response.error.message, "backtest first_day must not be after last_day")
                self.assertFalse(service.backtests)
                self.assertIsNone(service.runs.get(run.id))

        asyncio.run(scenario())

    def test_stored_contracts_and_their_minutes_are_listed(self):
        class Log:
            def write(self, *args, **kwargs):
                pass

        writer = Warehouse(self.directory).writer()
        bar = dict(exchange="SHFE", product="rb", contract="SHFE/rb/2026-05", day=DAYS[1].isoformat(),
                   partial=False, open=Decimal(3000), high=Decimal(3002), low=Decimal(2999),
                   close=Decimal(3001), volume=Decimal(4), average_price=None,
                   open_interest=Decimal(100))
        writer.put_rows(f"minutes/SHFE/{DAYS[1].isoformat()}/rb/2026-05", "minutes",
                        [{**bar, "start_ms": 1767618000000}, {**bar, "start_ms": 1767618060000}],
                        days=[DAYS[1].isoformat()])
        writer.commit()

        async def scenario():
            service = Service("lab", self.directory, Log())
            listed = (await service.reply(Request(id=1,
                                                  list_stored_contracts={}))).list_stored_contracts
            stored = {item.contract: item for item in listed.contracts}
            self.assertEqual(sorted(stored), ["SHFE/rb/2026-05", "SHFE/rb/2026-10"])
            may = stored["SHFE/rb/2026-05"]
            self.assertEqual((may.name, may.daily.first_day, may.daily.days),
                             ("SHFE/rb/2026-05", DAYS[0].isoformat(), 30))
            self.assertEqual((may.minutes.first_day, may.minutes.days), (DAYS[1].isoformat(), 1))
            self.assertEqual(stored["SHFE/rb/2026-10"].minutes.days, 0)
            query = Request(id=1, get_chart_bars={
                "contract": "SHFE/rb/2026-05", "period": Period.PERIOD_MINUTES_5})
            five = (await service.reply(query)).get_chart_bars.bars
            # Both minutes began within 21:00-21:05; the bar ends then.
            self.assertEqual([(item.end_ms, item.open.text, item.close.text, item.volume.text)
                              for item in five], [(1767618300000, "3000", "3001", "8")])
            self.assertTrue(five[0].partial)
            query.get_chart_bars.period = Period.PERIOD_WEEK
            weeks = (await service.reply(query)).get_chart_bars.bars
            self.assertEqual(len(weeks), 6)
            self.assertEqual(weeks[0].trading_day, DAYS[4].isoformat())
            self.assertFalse(weeks[0].HasField("macd_diff"))
            query.get_chart_bars.period = Period.PERIOD_DAY
            original = (await service.reply(query)).get_chart_bars
            days = original.bars
            # Thirty days: all within MACD's warm-up.
            self.assertEqual(len(days), 30)
            self.assertFalse(any(item.HasField("macd_diff") for item in days))
            self.publish_incomplete()
            pinned = Request(id=1, list_stored_contracts={"dataset_version": listed.dataset_version})
            self.assertEqual((await service.reply(pinned)).list_stored_contracts, listed)
            latest = (await service.reply(Request(id=1, list_stored_contracts={}))).list_stored_contracts
            self.assertNotEqual(latest.dataset_version, listed.dataset_version)
            query.get_chart_bars.dataset_version = original.dataset_version
            self.assertEqual((await service.reply(query)).get_chart_bars, original)
            query.get_chart_bars.dataset_version = "a" * 64
            self.assertEqual((await service.reply(query)).error.code, INVALID)
            query.get_chart_bars.dataset_version = ""
            current = (await service.reply(query)).get_chart_bars
            self.assertNotEqual(current.dataset_version, original.dataset_version)
            self.assertLess(len(current.bars), len(original.bars))
        asyncio.run(scenario())

    def test_a_deleted_run_takes_its_results_and_code_copy_and_start_prunes_strays(self):
        class Log:
            def write(self, *args, **kwargs):
                pass

        # Code copies; the fixture's dataset also lives under sources/.
        def copies():
            return sorted(path.name.rsplit("-", 1)[0]
                          for path in (self.directory / "sources").glob("run-*"))

        async def scenario():
            service = Service("lab", self.directory, Log())
            for identity in ("keep", "drop"):
                request = Request(id=1)
                run = request.start_backtest
                run.id, run.repository, run.strategy = identity, str(self.repository), "ma_cross.MaCross"
                run.symbols.append("SHFE/rb/2026-05")
                self.fill(run)
                reply = await service.reply(request)
                self.assertEqual(reply.WhichOneof("result"), "start_backtest", reply.error)
            deadline = time.monotonic() + 30
            while service.backtests and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            self.assertEqual(copies(), ["run-drop", "run-keep"])
            reply = await service.reply(Request(id=1, delete_run={"id": "drop"}))
            self.assertEqual(reply.WhichOneof("result"), "delete_run", reply.error)
            listed = await service.reply(Request(id=1, list_runs={}))
            self.assertEqual([row.id for row in listed.list_runs.runs], ["keep"])
            self.assertFalse((self.directory / "runs" / "drop").exists())
            self.assertEqual(copies(), ["run-keep"])
            missing = await service.reply(Request(id=1, delete_run={"id": "drop"}))
            self.assertEqual(missing.error.code, INVALID)

        asyncio.run(scenario())
        # A copy no record refers to goes when Lab starts; the kept run's stays.
        (self.directory / "sources" / "run-gone-abcd1234").mkdir()
        (self.directory / "factors").mkdir(exist_ok=True)
        (self.directory / "factors" / "ic.binpb").write_bytes(b"")
        (self.directory / "sources" / "factor-ic-abcd1234").mkdir()
        service = Service("lab", self.directory, Log())
        self.assertEqual(copies(), ["run-keep"])
        self.assertTrue((self.directory / "sources" / "factor-ic-abcd1234").exists())
        # A factor evaluation goes with its code copy.
        reply = asyncio.run(service.reply(Request(id=1, delete_factor_result={"id": "ic"})))
        self.assertEqual(reply.WhichOneof("result"), "delete_factor_result", reply.error)
        self.assertFalse((self.directory / "factors" / "ic.binpb").exists())
        self.assertFalse((self.directory / "sources" / "factor-ic-abcd1234").exists())

    def test_the_service_runs_a_backtest_in_a_child_process(self):
        class Log:
            def write(self, *args, **kwargs):
                pass

        async def scenario():
            service = Service("lab", self.directory, Log())
            request = Request(id=1)
            run = request.start_backtest
            run.id, run.repository, run.strategy = "child", str(self.repository), "ma_cross.MaCross"
            run.params["fast"].integer = 2
            run.params["slow"].integer = 4
            run.symbols.append("SHFE/rb/2026-05")
            self.fill(run)
            replies = await asyncio.gather(service.reply(request), service.reply(request))
            self.assertEqual(sorted(reply.WhichOneof("result") for reply in replies),
                             ["error", "start_backtest"])
            self.assertEqual(next(reply for reply in replies if reply.HasField("error")).error.code,
                             INVALID)
            # Accepted means recorded: the run can be read at once.
            query = Request(id=1, get_run={"id": "child"})
            self.assertEqual((await service.reply(query)).WhichOneof("result"), "get_run")
            self.assertEqual((await service.reply(request)).error.code, INVALID)
            deadline = time.monotonic() + 30
            while "child" in service.backtests and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            listed = await service.reply(Request(id=1, list_runs={}))
            (row,) = listed.list_runs.runs
            self.assertEqual(row.state, SUCCEEDED, row.error)
            self.assertIn("total_return", row.metrics)
            # The list says what each run ran, so records compare without opening them.
            self.assertEqual(list(row.symbols), ["SHFE/rb/2026-05"])
            self.assertEqual((row.first_day, row.last_day), (run.first_day, run.last_day))
            self.assertEqual(row.period, run.period)
            self.assertEqual(row.params["slow"].integer, 4)
            detail = (await service.reply(Request(id=1, get_run={"id": "child"}))).get_run
            self.assertEqual(row.metrics["fills"], len(detail.fills))
            # A name the user gives a run lists with it; an empty one removes it.
            renamed = await service.reply(Request(id=1, rename_run={"id": "child", "label": " 快慢均线 "}))
            self.assertEqual(renamed.WhichOneof("result"), "rename_run", renamed.error)
            (row,) = (await service.reply(Request(id=1, list_runs={}))).list_runs.runs
            self.assertEqual(row.label, "快慢均线")
            await service.reply(Request(id=1, rename_run={"id": "child", "label": ""}))
            (row,) = (await service.reply(Request(id=1, list_runs={}))).list_runs.runs
            self.assertEqual(row.label, "")
            missing = await service.reply(Request(id=1, rename_run={"id": "nothing", "label": "x"}))
            self.assertEqual(missing.error.code, INVALID)
            self.assertEqual(detail.summary.state, SUCCEEDED)
            report_reply = await service.reply(Request(id=1,
                                                       get_run_report={"id": "child"}))
            self.assertEqual(report_reply.WhichOneof("result"), "get_run_report", report_reply.error)
            report = report_reply.get_run_report
            self.assertTrue(report.quantstats_version)
            self.assertLessEqual({"tail_ratio", "ulcer_index", "value_at_risk",
                                  "conditional_value_at_risk"}, set(report.figures))
            missing = await service.reply(Request(id=1,
                                                  get_run_report={"id": "nothing"}))
            self.assertEqual(missing.WhichOneof("result"), "error")
            self.assertIn('"commit"', detail.record)
            self.assertEqual(len(detail.days), len(DAYS))
            self.assertTrue(detail.fills and detail.equity[-1].settlement)
            self.assertEqual(Decimal(detail.days[-1].equity.text), Decimal(detail.equity[-1].equity.text))
            run.id, run.repository = "elsewhere", str(Path(self.temporary.name) / "missing")
            self.assertEqual((await service.reply(request)).error.code, INVALID)

        asyncio.run(scenario())

    def test_completed_runs_can_be_read_concurrently_for_comparison(self):
        for identity, fast in (("first", 2), ("second", 3)):
            backtest.run(self.directory, identity, self.config(
                ("SHFE/rb/2026-05",), params={"fast": fast, "slow": 4}))

        async def scenario():
            identities = ("first", "second")
            async with self.service() as service:
                # Concurrent summaries exercise the same SQLite statements as full run details.
                queries = [Request(id=n + 1, get_run_summary={"id": identity})
                           for n, identity in enumerate(identities)]
                for _ in range(1000):
                    replies = await asyncio.gather(*(service.reply(query) for query in queries))
                    self.assertEqual(tuple(reply.get_run_summary.id for reply in replies), identities)
                replies = await asyncio.gather(*(service.reply(
                    Request(id=n + 1, get_run={"id": identity})) for n, identity in enumerate(identities)))
                for identity, reply in zip(identities, replies):
                    self.assertEqual(reply.WhichOneof("result"), "get_run", reply.error)
                    self.assertEqual(reply.get_run.summary.id, identity)
                    self.assertEqual(json.loads(reply.get_run.record)["id"], identity)

        asyncio.run(scenario())

    def test_a_candidate_that_cannot_spawn_is_failed_and_the_sweep_continues(self):
        async def scenario():
            spawn, calls = asyncio.create_subprocess_exec, 0

            async def fail_first(*args, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise OSError("fixture process could not start")
                return await spawn(*args, **kwargs)

            async with self.service() as service:
                version = Dataset(self.directory).current().identity
                with patch("asyncio.create_subprocess_exec", fail_first):
                    reply = await service.reply(self.sweep_request("spawn", [2, 3], [4], 1))
                    self.assertEqual(reply.WhichOneof("result"), "start_sweep", reply.error)
                    await self.idle(service)
                sweep = (await service.reply(Request(id=1, get_sweep={"id": "spawn"}))).get_sweep
                self.assertEqual([run.state for run in sweep.runs],
                                 [RunState.RUN_STATE_FAILED, SUCCEEDED])
                self.assertFalse(sweep.active)
                detail = (await service.reply(Request(id=1, get_run={"id": "spawn-0"}))).get_run
                self.assertIn("fixture process could not start", detail.summary.error)
                self.assertEqual(detail.summary.pinned.dataset_version, version)
                self.assertEqual(json.loads(detail.record)["params"], {"fast": 2, "slow": 4})
        asyncio.run(scenario())

    def test_a_sweep_stays_active_while_its_last_candidate_starts(self):
        from asterion_lab import worker as lab_worker

        async def scenario():
            spawn, spawn_calls = asyncio.create_subprocess_exec, 0
            send, send_calls = lab_worker.async_write_frame, 0
            starting, release = asyncio.Event(), asyncio.Event()

            async def counted_spawn(*args, **kwargs):
                nonlocal spawn_calls
                spawn_calls += 1
                return await spawn(*args, **kwargs)

            async def delayed_send(*args, **kwargs):
                nonlocal send_calls
                send_calls += 1
                if send_calls == 2:
                    starting.set()
                    await release.wait()
                return await send(*args, **kwargs)

            async with self.service() as service:
                with (
                    patch("asyncio.create_subprocess_exec", counted_spawn),
                    patch.object(lab_worker, "async_write_frame", delayed_send),
                ):
                    response = await service.reply(self.sweep_request("handoff", [2, 3], [4], 1))
                    self.assertEqual(response.WhichOneof("result"), "start_sweep", response.error)
                    try:
                        await asyncio.wait_for(starting.wait(), 30)
                        reply = (await service.reply(Request(id=1, get_sweep={"id": "handoff"}))).get_sweep
                    finally:
                        release.set()
                        await service.pump()
                    await self.idle(service)
                self.assertEqual(spawn_calls, 1)
                self.assertTrue(reply.active)
                self.assertEqual([run.state for run in reply.runs],
                                 [SUCCEEDED, RunState.RUN_STATE_UNSPECIFIED])
                finished = (await service.reply(Request(id=1, get_sweep={"id": "handoff"}))).get_sweep
                self.assertEqual([run.state for run in finished.runs], [SUCCEEDED, SUCCEEDED])
                self.assertFalse(finished.active)
        asyncio.run(scenario())

    def test_a_child_exit_before_acknowledgement_keeps_its_record_after_restart(self):
        async def scenario(registered):
            identity = "registered" if registered else "json-only"
            code = f"""
import sqlite3
from asterion_lab.runs import Runs
original_start = Runs.start
def interrupted_start(self, identity, plan):
    if not {registered!r}:
        self.index.set_authorizer(lambda operation, table, *args:
            sqlite3.SQLITE_DENY if operation == sqlite3.SQLITE_INSERT and table == 'runs'
            else sqlite3.SQLITE_OK)
    try:
        original_start(self, identity, plan)
    finally:
        (self.root.parent / 'before-exit.json').write_text(
            (self.root / identity / 'run.json').read_text())
    raise RuntimeError('fixture exited before acknowledgement')
Runs.start = interrupted_start
"""
            async with self.service() as service:
                request = Request(id=1)
                request.start_backtest.CopyFrom(self.sweep_request("base", [2], [4], 1).start_sweep.base)
                request.start_backtest.id = identity
                version = Dataset(self.directory).current().identity
                with self.child_before(code):
                    response = await asyncio.wait_for(service.reply(request), 30)
                self.assertEqual(response.WhichOneof("result"), "error")
                await self.idle(service)
                reply = await service.reply(Request(id=1, get_run={"id": identity}))
                self.assertEqual(reply.WhichOneof("result"), "get_run", reply.error)
                detail = reply.get_run
                self.assertEqual(detail.summary.state, RunState.RUN_STATE_FAILED)
                self.assertIn("acknowledgement" if registered else "not authorized", detail.summary.error)
                self.assertEqual(detail.summary.pinned.dataset_version, version)
                original = json.loads((self.directory / "before-exit.json").read_text())
                self.assertEqual(json.loads(detail.record), original)
            async with self.service() as restarted:
                again = (await restarted.reply(Request(id=1, get_run={"id": identity}))).get_run
                self.assertEqual(again, detail)

        for registered in (False, True):
            with self.subTest(registered=registered):
                asyncio.run(scenario(registered))

    def test_rolling_failure_before_selection_keeps_candidates_and_fixed_inputs(self):
        async def scenario(spawn_fails):
            identity = "spawn-roll" if spawn_fails else "short"
            spawn = asyncio.create_subprocess_exec

            async def start(*args, **kwargs):
                if spawn_fails and "asterion_lab.rolling" in args[args.index("-c") + 1]:
                    raise OSError("fixture rolling process could not start")
                return await spawn(*args, **kwargs)

            async with self.service() as service:
                request = self.sweep_request(identity, [2, 3], [4], 2)
                request.start_sweep.base.holdout_day = ""
                request.start_sweep.walk_forward.training_days = len(DAYS)
                request.start_sweep.walk_forward.validation_days = 3
                version = Dataset(self.directory).current().identity
                with patch("asyncio.create_subprocess_exec", start):
                    self.assertEqual((await service.reply(request)).WhichOneof("result"), "start_sweep")
                    await self.idle(service)
                sweep = (await service.reply(Request(id=1, get_sweep={"id": identity}))).get_sweep
                self.assertEqual([run.state for run in sweep.runs], [SUCCEEDED, SUCCEEDED])
                self.assertFalse(sweep.active)
                self.assertEqual(sweep.rolling.state, RunState.RUN_STATE_FAILED)
                self.assertIn("fixture rolling process" if spawn_fails else "validation days after them",
                              sweep.rolling.error)
                reply = await service.reply(Request(id=1, get_run={"id": f"{identity}-rolling"}))
                self.assertEqual(reply.WhichOneof("result"), "get_run", reply.error)
                record = json.loads(reply.get_run.record)
                self.assertEqual(record["params"]["candidates"],
                                 [{"fast": 2, "slow": 4}, {"fast": 3, "slow": 4}])
                self.assertEqual(record["data"]["dataset_version"], version)
                self.assertEqual((record["data"]["begin_day"], record["data"]["end_day"]),
                                 (DAYS[0].isoformat(), DAYS[-1].isoformat()))
                self.assertEqual(record["statistics"]["rolling"], {
                    "sweep": identity, "candidates": [f"{identity}-0", f"{identity}-1"],
                    "training_days": len(DAYS), "validation_days": 3,
                    "embargo_days": 0, "objective": "sharpe", "rounds": []})
        for spawn_fails in (False, True):
            with self.subTest(spawn_fails=spawn_fails):
                asyncio.run(scenario(spawn_fails))

    def test_cancelling_the_start_request_keeps_the_child_and_unblocks_the_sweep(self):
        async def scenario():
            entered, release = self.directory / "entered", self.directory / "release"
            code = f"""
import builtins
import time
from pathlib import Path
original_print = builtins.print
def delayed_print(*args, **kwargs):
    if args == ('started',):
        Path({str(entered)!r}).touch()
        while not Path({str(release)!r}).exists():
            time.sleep(0.01)
    return original_print(*args, **kwargs)
builtins.print = delayed_print
"""
            async with self.service() as service:
                service.processes = 1
                request = Request(id=1)
                request.start_backtest.CopyFrom(self.sweep_request("base", [2], [4], 1).start_sweep.base)
                request.start_backtest.id = "detached"
                with self.child_before(code):
                    pending = asyncio.create_task(service.reply(request))
                    async with asyncio.timeout(30):
                        while not entered.exists():
                            await asyncio.sleep(0.01)
                pending.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await pending
                reply = await service.reply(self.sweep_request("next", [2, 3], [4], 1))
                self.assertEqual(reply.WhichOneof("result"), "start_sweep", reply.error)
                self.assertEqual(len(service.waiting), 2)
                watcher = next(task for task in asyncio.all_tasks()
                               if task.get_coro().__qualname__ == "Service.watch")
                release.touch()
                await asyncio.wait_for(asyncio.shield(watcher), 30)
                await self.idle(service)
                detached = (await service.reply(Request(id=1, get_run={"id": "detached"}))).get_run
                self.assertEqual(detached.summary.state, SUCCEEDED, detached.summary.error)
                sweep = (await service.reply(Request(id=1, get_sweep={"id": "next"}))).get_sweep
                self.assertEqual([run.state for run in sweep.runs], [SUCCEEDED, SUCCEEDED])
                self.assertFalse(sweep.active)
        asyncio.run(scenario())


class BacktestSweeps(BacktestCase):
    def test_a_sweep_runs_every_combination_in_parallel_and_selects_by_development_sharpe(self):
        class Log:
            def write(self, *args, **kwargs):
                pass

        async def scenario():
            service = Service("lab", self.directory, Log())
            request = self.sweep_request("grid", [2, 3], [4, 5], 2)
            fixed_version = Dataset(self.directory).current().identity
            self.assertEqual((await service.reply(request)).WhichOneof("result"), "start_sweep")
            # The queued candidates must keep the inputs accepted for the whole sweep.
            self.assertNotEqual(self.publish_incomplete(), fixed_version)
            self.assertLessEqual(len(service.backtests), 2)
            self.assertEqual((await service.reply(request)).error.code, INVALID)
            query = Request(id=1, get_sweep={"id": "grid"})
            self.assertTrue((await service.reply(query)).get_sweep.active)
            deadline = time.monotonic() + 60
            while (service.backtests or service.waiting) and time.monotonic() < deadline:
                self.assertLessEqual(len(service.backtests), 2)
                await asyncio.sleep(0.1)
            reply = (await service.reply(query)).get_sweep
            self.assertFalse(reply.active)
            self.assertEqual([run.id for run in reply.runs], ["grid-0", "grid-1", "grid-2", "grid-3"])
            self.assertEqual([(run.params["fast"].integer, run.params["slow"].integer) for run in reply.runs],
                             [(2, 4), (2, 5), (3, 4), (3, 5)])
            self.assertEqual({run.state for run in reply.runs}, {SUCCEEDED})
            self.assertEqual({run.pinned.dataset_version for run in reply.runs}, {fixed_version})
            sharpe = {run.id: run.metrics["development_sharpe"] for run in reply.runs
                      if "development_sharpe" in run.metrics}
            self.assertEqual(reply.selected_id, max(sharpe, key=sharpe.get) if sharpe else "")

        asyncio.run(scenario())

    def test_a_strategy_batch_compares_strategies_on_one_version_and_each_can_deploy(self):
        class Log:
            def write(self, *args, **kwargs):
                pass

        async def scenario():
            service = Service("lab", self.directory, Log())
            request = self.sweep_request("batch", [2], [4], 2)
            sweep = request.start_sweep
            del sweep.values[:]
            first = sweep.strategies.add(strategy="ma_cross.MaCross")
            first.params["fast"].integer, first.params["slow"].integer = 2, 4
            second = sweep.strategies.add(strategy="momentum.Momentum")
            second.params["lookback"].integer = 3
            version = Dataset(self.directory).current().identity
            reply = await service.reply(request)
            self.assertEqual(reply.WhichOneof("result"), "start_sweep", reply.error)
            deadline = time.monotonic() + 60
            while (service.backtests or service.waiting) and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            runs = (await service.reply(Request(id=1, get_sweep={"id": "batch"}))).get_sweep.runs
            self.assertEqual([run.strategy for run in runs], ["ma_cross.MaCross", "momentum.Momentum"])
            self.assertEqual({run.state for run in runs}, {SUCCEEDED})
            self.assertEqual({run.pinned.dataset_version for run in runs}, {version})
            recent = (await service.reply(Request(id=1, list_recent_runs={}))).list_recent_runs.runs
            self.assertEqual({run.id for run in recent}, {"batch-0", "batch-1"})
            self.assertEqual({run.settings.deposit.text for run in recent}, {sweep.base.deposit.text})
            listed = (await service.reply(Request(id=1, list_runs={}))).list_runs.runs
            self.assertEqual([run.sweep_strategies for run in listed], [2])
            built = await service.reply(Request(id=1, build_package={"run_id": "batch-1"}))
            self.assertEqual(built.WhichOneof("result"), "build_package", built.error)

        asyncio.run(scenario())

    def test_cancelling_a_sweep_stops_its_running_rolling_validation(self):
        (self.repository / "strategies/slow.py").write_text(
            "import time\nfrom strategies.ma_cross import MaCross\n\n\n"
            "class Slow(MaCross):\n    def on_bar(self, ctx, bar):\n"
            "        time.sleep(0.05)\n        super().on_bar(ctx, bar)\n")

        async def scenario():
            service = Service("lab", self.directory, type("Log", (), {"write": lambda *a, **k: None})())
            request = self.sweep_request("slow", [2, 3], [4], 2)
            request.start_sweep.base.strategy, request.start_sweep.base.holdout_day = "slow.Slow", ""
            request.start_sweep.walk_forward.training_days, request.start_sweep.walk_forward.validation_days = 20, 3
            self.assertEqual((await service.reply(request)).WhichOneof("result"), "start_sweep")
            deadline = time.monotonic() + 60
            while "slow-rolling" not in service.backtests and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            self.assertIn("slow-rolling", service.backtests)
            cancel = Request(id=1, cancel_sweep={"id": "slow"})
            self.assertEqual((await service.reply(cancel)).WhichOneof("result"), "cancel_sweep")
            while service.backtests and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            # Stopped, possibly before it recorded anything; never run to the end.
            runs = {row["id"]: row["state"] for row in Runs(self.directory).list()}
            self.assertNotEqual(runs.get("slow-rolling"), "succeeded")

        asyncio.run(scenario())

    def test_a_sweep_too_large_is_refused_before_its_combinations_exist(self):
        async def scenario():
            service = Service("lab", self.directory, type("Log", (), {"write": lambda *a, **k: None})())
            request = self.sweep_request("huge", list(range(1000)), list(range(1000)), 1)
            for name in ("lots", "extra"):
                item = request.start_sweep.values.add(name=name)
                for value in range(1000):
                    item.values.add(integer=value)
            reply = await asyncio.wait_for(service.reply(request), 5)
            self.assertIn("at most 10000 combinations", reply.error.message)

        asyncio.run(scenario())

    def test_rolling_validation_follows_each_rounds_choice(self):
        class Log:
            def write(self, *args, **kwargs):
                pass

        async def scenario():
            service = Service("lab", self.directory, Log())
            request = self.sweep_request("walk", [2, 3], [4], 2)
            request.start_sweep.base.holdout_day = ""
            request.start_sweep.walk_forward.training_days, request.start_sweep.walk_forward.validation_days = 20, 3
            fixed_version = Dataset(self.directory).current().identity
            self.assertEqual((await service.reply(request)).WhichOneof("result"), "start_sweep")
            self.assertNotEqual(self.publish_incomplete(), fixed_version)
            deadline = time.monotonic() + 60
            while (service.backtests or service.waiting or service.rolling) and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            reply = (await service.reply(Request(id=1, get_sweep={"id": "walk"}))).get_sweep
            self.assertEqual(reply.rolling.state, SUCCEEDED, reply.rolling.error)
            self.assertEqual(reply.rolling.pinned.dataset_version, fixed_version)
            self.assertEqual(reply.rolling.sweep_id, "walk")
            summary = (await service.reply(Request(id=1, get_run_summary={"id": "walk-rolling"}))).get_run_summary
            self.assertEqual(summary.sweep_id, "walk")
            self.assertNotIn("candidates", summary.params)
            self.assertEqual({run.pinned.dataset_version for run in reply.runs}, {fixed_version})
            self.assertIn("out_of_sample_total_return", reply.rolling.metrics)

        asyncio.run(scenario())
        runs = Runs(self.directory)
        rolling = runs.record("walk-rolling")["statistics"]["rolling"]
        self.assertEqual([item["first_day"] for item in rolling["rounds"]],
                         [DAYS[n].isoformat() for n in (20, 23, 26, 29)])
        for item in rolling["rounds"]:
            scores = [score for score in item["sharpe"] if score is not None]
            if scores:
                self.assertEqual(item["sharpe"][item["selected"]], max(scores))
            else:
                self.assertIsNone(item["selected"])
        # Nothing is held before the first round's validation days.
        first = lab_data.close_ns(DAYS[20].isoformat())
        self.assertTrue(all(time_ns >= first for time_ns in runs.table("walk-rolling", "fills")["time_ns"]))
        request = self.sweep_request("refused", [2, 3], [4], 2)
        request.start_sweep.walk_forward.training_days, request.start_sweep.walk_forward.validation_days = 20, 3
        no_sharpe = self.sweep_request("no-sharpe", [2, 3], [4], 2)
        no_sharpe.start_sweep.base.holdout_day = ""
        no_sharpe.start_sweep.base.zero_risk_free_rate = False
        no_sharpe.start_sweep.walk_forward.training_days, no_sharpe.start_sweep.walk_forward.validation_days = 20, 3

        async def refused():
            service = Service("lab", self.directory, type("Log", (), {"write": lambda *a, **k: None})())
            self.assertEqual((await service.reply(request)).error.code, INVALID)
            self.assertEqual((await service.reply(no_sharpe)).error.code, INVALID)

        asyncio.run(refused())
        with self.assertRaises(ValueError):
            Runs(self.directory).sweep("refused")

    def test_cross_sectional_45_product_composite_weight_backtest_rolling_and_package(self):
        from warehouse_fixture import closes, contract_row

        # 45 two-letter product codes (aa..bs): 45 dominant series = 90 underlying contracts > 20.
        products = [chr(ord("a") + i // 26) + chr(ord("a") + i % 26) for i in range(45)]
        writer = Warehouse(self.directory).writer()
        contracts, jan, feb = [], [], []
        settlements_by_day = {day: [] for day in DAYS}
        ticks = []
        for idx, product in enumerate(products):
            m1, m2 = f"SHFE/{product}/2026-05", f"SHFE/{product}/2026-10"
            contracts.extend([contract_row(m1), contract_row(m2)])
            ticks.extend([price_tick(m1), price_tick(m2)])
            for day_i, (day, base) in enumerate(zip(DAYS, closes(len(DAYS)))):
                drift = (idx - 22) * day_i * 2
                price = max(500, base + drift)
                target = jan if day.isoformat() < "2026-02" else feb
                target.append(daily(m1, day, price, 1500 + idx * 10 if day_i < 15 else 100))
                target.append(daily(m2, day, price + 20, 500 if day_i < 15 else 2500 + idx * 10))
                settlements_by_day[day].extend([settlement(m1, day), settlement(m2, day)])
        writer.put_rows("contracts/SHFE", "contracts", contracts)
        writer.put_rows("price_ticks/SHFE", "price_ticks", ticks)
        for day, s_rows in settlements_by_day.items():
            writer.put_rows(f"settlement/SHFE/{day.isoformat()}", "settlement", s_rows)
        writer.add_days("SHFE", "2026-01", jan,
                        [day.isoformat() for day in DAYS if day.isoformat() < "2026-02"])
        writer.add_days("SHFE", "2026-02", feb,
                        [day.isoformat() for day in DAYS if day.isoformat() >= "2026-02"])
        writer.commit()

        symbols = [f"SHFE/{p}" for p in products]

        class Log:
            def write(self, *args, **kwargs):
                pass

        async def scenario():
            service = Service("lab", self.directory, Log())
            # 1) 45-product multi-sub-strategy CompositePortfolio backtest + package build
            bt_req = Request(id=1)
            bt = bt_req.start_backtest
            bt.id = "comp-45"
            bt.repository = str(EXAMPLES)
            bt.strategy = "composite.CompositePortfolio"
            bt.params["trend_lookback"].integer = 6
            bt.params["carry_lookback"].integer = 4
            bt.params["count"].integer = 4
            bt.symbols.extend(symbols)
            bt.first_day, bt.last_day = DAYS[0].isoformat(), DAYS[-1].isoformat()
            bt.period = Period.PERIOD_DAY
            bt.deposit.text = "10000000"
            bt.slippage_ticks = 1
            bt.limits.max_order_lots.text = "50"
            bt.limits.max_contract_lots.text = "100"
            bt.limits.max_gross_lots.text = "1000"
            bt.limits.max_working_orders = 64
            bt.max_gross_weight.text = "0.8"
            bt.max_net_weight.text = "0.8"
            bt.periods_per_year = 252
            bt.zero_risk_free_rate = True
            self.assertEqual((await service.reply(bt_req)).WhichOneof("result"), "start_backtest")
            deadline = time.monotonic() + 60
            while service.backtests and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            comp_summary = (await service.reply(Request(id=2, get_run_summary={"id": "comp-45"}))).get_run_summary
            self.assertEqual(comp_summary.state, SUCCEEDED, comp_summary.error)
            self.assertEqual(len(comp_summary.symbols), 45)
            pkg = (await service.reply(Request(id=3, build_package={"run_id": "comp-45"}))).build_package
            self.assertEqual(pkg.manifest.entry, "strategies.composite:CompositePortfolio")
            self.assertEqual(len(pkg.manifest.research.symbols), 45)

            # 2) 45-product Walk-Forward rolling validation of ctx.weights strategy
            sw_req = Request(id=4)
            sw = sw_req.start_sweep
            sw.id = "walk-weights-45"
            sw.base.CopyFrom(bt)
            sw.base.id = ""
            sw.base.strategy = "composite.MultiFactorRank"
            sw.base.params.clear()
            sw.base.params["fast"].integer = 2
            sw.base.params["rebalance"].integer = 2
            sw.base.params["count"].integer = 4
            sw.base.params["gross_weight"].number = 0.6
            param_vals = sw.values.add(name="slow")
            param_vals.values.add(integer=5)
            param_vals.values.add(integer=8)
            sw.walk_forward.training_days = 20
            sw.walk_forward.validation_days = 5
            sw.processes = 2
            self.assertEqual((await service.reply(sw_req)).WhichOneof("result"), "start_sweep")
            deadline = time.monotonic() + 90
            while (service.backtests or service.waiting or service.rolling) and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            sweep_reply = (await service.reply(Request(id=5, get_sweep={"id": "walk-weights-45"}))).get_sweep
            self.assertEqual(sweep_reply.rolling.state, SUCCEEDED, sweep_reply.rolling.error)
            self.assertIn("out_of_sample_sharpe", sweep_reply.rolling.metrics)

        asyncio.run(scenario())

    def test_a_cancelled_sweep_starts_nothing_more_and_a_new_service_interrupts_leftovers(self):
        class Log:
            def write(self, *args, **kwargs):
                pass

        async def scenario():
            service = Service("lab", self.directory, Log())
            await service.reply(self.sweep_request("stopped", [2, 3, 4], [5, 6, 7], 1))
            self.assertEqual((len(service.backtests), len(service.waiting)), (1, 8))
            deadline = time.monotonic() + 30
            while not any(row["id"] == "stopped-0" for row in Runs(self.directory).list()) \
                    and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            cancel = Request(id=1, cancel_sweep={"id": "stopped"})
            self.assertEqual((await service.reply(cancel)).WhichOneof("result"), "cancel_sweep")
            self.assertFalse(service.waiting)
            deadline = time.monotonic() + 30
            while service.backtests and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            reply = (await service.reply(Request(id=1, get_sweep={"id": "stopped"}))).get_sweep
            self.assertEqual(len(reply.runs), 9)
            self.assertIn(reply.runs[0].state, (RunState.RUN_STATE_INTERRUPTED, SUCCEEDED))
            self.assertEqual({run.state for run in reply.runs[1:]}, {RunState.RUN_STATE_INTERRUPTED})
            activity = (await service.reply(Request(id=1, get_activity={}))).get_activity
            recent = next(task for task in activity.recent if task.id == "stopped")
            self.assertEqual(recent.state, RunState.RUN_STATE_INTERRUPTED)
            self.assertEqual(recent.failed, 0)
            self.assertEqual(recent.error, "")
            listed = (await service.reply(Request(id=1, list_runs={}))).list_runs
            self.assertEqual(listed.runs[0].state, RunState.RUN_STATE_INTERRUPTED)
            # Reusing a never-started candidate would attach unrelated results
            # to the cancelled sweep, including after a service restart.
            reused = Request(id=1)
            reused.start_backtest.CopyFrom(self.sweep_request("other", [2], [4], 1).start_sweep.base)
            reused.start_backtest.id = "stopped-1"
            for owner in (service, Service("lab", self.directory, Log())):
                response = await owner.reply(reused)
                self.assertEqual(response.error.code, INVALID)
                self.assertFalse(owner.backtests)
            self.assertFalse((self.directory / "runs/stopped-1").exists())

        asyncio.run(scenario())
        runs = Runs(self.directory)
        runs.index.execute("update runs set state = 'running' where id = 'stopped-0'")
        Service("lab", self.directory, type("Log", (), {"write": lambda *a, **k: None})())
        self.assertEqual(next(row for row in Runs(self.directory).list() if row["id"] == "stopped-0")["state"],
                         "interrupted")

    def acceptance_minutes(self, contract, day):
        exchange, product, month = contract.split("/")
        midnight = datetime.datetime.combine(day, datetime.time(), lab_data.BEIJING)
        sessions = [(midnight - datetime.timedelta(days=1), 1260, 1380),
                    (midnight, 540, 615), (midnight, 630, 690), (midnight, 810, 900)]
        minutes = [dict(exchange=exchange, product=product, contract=contract, day=day.isoformat(),
                        start_ms=int(base.timestamp()) * 1000 + slot * 60_000, partial=False,
                        open=Decimal(3000), high=Decimal(3005), low=Decimal(2995), close=Decimal(3000),
                        volume=Decimal(1), average_price=None, open_interest=Decimal(900))
                   for base, begin, end in sessions for slot in range(begin, end)]
        writer = Warehouse(self.directory).writer()
        writer.put_rows(f"minutes/{exchange}/{day}/{product}/{month}", "minutes", minutes, days=[day.isoformat()])
        return writer, len(minutes)

    def audit_minutes(self, contract, version, first, last, *extra):
        import asterion_engine
        import importlib.util

        script = EXAMPLES.parent / "tests/acceptance/research_minutes.py"
        build = Path(asterion_engine.__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location("research_minutes", script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        report = self.directory / f"{first}-{last}.json"
        code = module.main(["--build", str(build), "--lab-directory", str(self.directory),
                            "--version", version, "--contract", contract,
                            "--first-day", first, "--last-day", last, "--report", str(report), *extra])
        return code, json.loads(report.read_text())

    def test_minute_acceptance_script_audits_cached_versions(self):
        contract = "SHFE/rb/2026-05"
        tuesday, wednesday = DAYS[1], DAYS[2]
        writer, count = self.acceptance_minutes(contract, tuesday)
        pre_listed = datetime.date(2024, 12, 31)
        writer.add_days("SHFE", "2024-12", [daily(contract, pre_listed, 3000, 1)], [pre_listed.isoformat()])
        writer.add_days("SHFE", "2026-01", [
            {**daily(contract, tuesday, 3000, 900), "volume": Decimal(count)},
            {**daily(contract, wednesday, 3010, 900, auction=False), "volume": Decimal(0)}],
            [tuesday.isoformat(), wednesday.isoformat()])
        version = writer.commit().identity

        def audit(first, last, *extra):
            return self.audit_minutes(contract, version, first, last, *extra)

        code, passed = audit(tuesday.isoformat(), wednesday.isoformat())
        self.assertEqual((code, passed["passed"], passed["days"][1]["zero_volume_day"]), (0, True, True))
        code, missing = audit(DAYS[0].isoformat(), wednesday.isoformat())
        self.assertEqual((code, missing["passed"], missing["minute_coverage_complete"]), (1, False, False))
        code, out_of_life = audit(pre_listed.isoformat(), wednesday.isoformat())
        self.assertEqual((code, out_of_life["passed"], out_of_life["minute_coverage_complete"]), (1, False, False))

        day, stamp = tuesday.isoformat(), tuesday.strftime("%Y%m%d")
        volume = count + 2
        writer = Warehouse(self.directory).writer()
        writer.add_days("SHFE", "2026-01", [{**daily(contract, tuesday, 3000, 903), "volume": Decimal(volume)}], [day])
        version = writer.commit().identity
        self.assertEqual(audit(day, day)[0], 1)
        reports = self.directory / "reports"

        def exchange_report(kind, key, **row):
            path = reports / kind / "dailydata" / f"kx{stamp}.dat"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"report_date": stamp, key: [row]}))

        exchange_report("future", "o_curinstrument", PRODUCTID="rb_f", DELIVERYMONTH="2605",
                        VOLUME=volume, OPENINTEREST=903)
        exchange_report("option", "o_cursigma", INSTRUMENTID="rb2605", EXECVOLUME=5)
        code, balanced = audit(day, day, "--shfe-reports", str(reports))
        entry, = balanced["days"]
        self.assertEqual((code, Decimal(entry["volume_difference"]), Decimal(entry["shfe_exercise"]["offset_volume"]),
                          Decimal(entry["unexplained_volume_difference"])), (0, -2, 2, 0))
        exchange_report("option", "o_cursigma", INSTRUMENTID="rb2605", EXECVOLUME=4)
        code, unbalanced = audit(day, day, "--shfe-reports", str(reports))
        self.assertEqual((code, Decimal(unbalanced["days"][0]["unexplained_volume_difference"])), (1, -1))

    def test_minute_acceptance_reconciles_czce_exercise_and_offsets_without_efp(self):
        from warehouse_fixture import contract_row

        contract = "CZCE/sr/2027-01"
        tuesday = DAYS[1]
        day, stamp = tuesday.isoformat(), tuesday.strftime("%Y%m%d")
        writer, count = self.acceptance_minutes(contract, tuesday)
        writer.put_rows("contracts/CZCE", "contracts", [contract_row(contract)])
        writer.put_rows("calendar/CZCE/2026", "calendar", [
            dict(exchange="CZCE", day=d.isoformat(), open=True, previous_trading_day=None) for d in DAYS[:2]])
        volume = count + 7
        writer.add_days("CZCE", "2026-01", [dict(daily(contract, tuesday, 3000, 901), volume=Decimal(volume))], [day])
        version = writer.commit().identity
        reports = self.directory / "reports"

        def czce_report(kind, name, body):
            path = reports / kind / stamp[:4] / stamp / f"{name}.txt"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"郑州商品交易所({day})\n" + body, encoding="utf-8")

        def audit():
            return self.audit_minutes(contract, version, day, day, "--czce-reports", str(reports))

        czce_report("Future", "FutureDataDaily", f"合约代码 |成交量(手)|持仓量\nSR701 |{volume:,}|901")
        czce_report("Option", "OptionDataDaily", "合约代码|行权量\nSR701C4800|1\nSR701MSP5100|3\nSR703C4800|10\n合计|14")
        czce_report("Future", "FutureDataTrdtrades", "合约代码|合约数量（单边计算）\n\n无交易记录！")
        code, balanced = audit()
        entry, = balanced["days"]
        exercise = entry["czce_exercise"]
        self.assertEqual((code, Decimal(entry["volume_difference"]), Decimal(exercise["exercise_volume"]),
                          Decimal(exercise["offset_volume"]), Decimal(entry["unexplained_volume_difference"])), (0, -7, 4, 3, 0))
        czce_report("Option", "OptionDataDaily", "合约代码|行权量\nSR701MSP5100|3")
        code, unbalanced = audit()
        self.assertEqual((code, Decimal(unbalanced["days"][0]["unexplained_volume_difference"])), (1, -2))
        czce_report("Future", "FutureDataTrdtrades", "合约代码|合约数量（单边计算）\nSR701 |1")
        code, unbalanced = audit()
        self.assertEqual((code, Decimal(unbalanced["days"][0]["unexplained_volume_difference"])), (1, -7))

    def test_multi_symbol_sweep_runs_each_symbol_independently_on_its_own_stored_span(self):
        from warehouse_fixture import contract_row

        later = "DCE/i/2026-05"
        dce_row = contract_row(later)
        dce_row.update(list_date=DAYS[5].isoformat(), delist_date=DAYS[-1].isoformat())
        writer = Warehouse(self.directory).writer()
        calendar_days = [DAYS[5] + datetime.timedelta(days=n)
                         for n in range((DAYS[-1] - DAYS[5]).days + 1)]
        writer.put_rows("calendar/DCE/2026", "calendar", [
            dict(exchange="DCE", day=day.isoformat(), open=day in DAYS[5:], previous_trading_day=None)
            for day in calendar_days])
        writer.put_rows("contracts/DCE", "contracts", [dce_row])
        writer.put_rows("price_ticks/DCE", "price_ticks", [price_tick(later)])
        for day in DAYS[5:]:
            writer.put_rows(f"settlement/DCE/{day.isoformat()}", "settlement", [settlement(later, day)])
        jan = [day for day in DAYS[5:] if day.isoformat() < "2026-02"]
        feb = [day for day in DAYS[5:] if day.isoformat() >= "2026-02"]
        writer.add_days("DCE", "2026-01",
                        [daily(later, day, 800 + n * 5, 500) for n, day in enumerate(jan)],
                        [day.isoformat() for day in jan])
        writer.add_days("DCE", "2026-02",
                        [daily(later, day, 860 + n * 5, 500) for n, day in enumerate(feb)],
                        [day.isoformat() for day in feb])
        writer.commit()

        async def scenario():
            async with self.service() as service:
                listed = (await service.reply(Request(id=1, list_strategies={"path": str(self.repository)}))).list_strategies
                by_id = {item.id: item.portfolio for item in listed.strategies}
                self.assertFalse(by_id["ma_cross.MaCross"])
                self.assertTrue(by_id["composite.CompositePortfolio"])

                req = Request(id=2)
                sw = req.start_sweep
                sw.id, sw.processes = "multi-sym", 2
                sw.symbols.extend(["SHFE/rb/2026-05", later])
                run = sw.base
                run.repository, run.strategy = str(self.repository), "ma_cross.MaCross"
                self.fill(run)
                run.first_day = run.last_day = ""
                run.params["fast"].integer = 2
                run.params["slow"].integer = 4
                run.params["lots"].integer = 1
                self.assertEqual((await service.reply(req)).WhichOneof("result"), "start_sweep")
                await self.idle(service)
                reply = (await service.reply(Request(id=3, get_sweep={"id": "multi-sym"}))).get_sweep
                self.assertEqual([list(r.symbols) for r in reply.runs], [["SHFE/rb/2026-05"], [later]])
                self.assertEqual([r.state for r in reply.runs], [SUCCEEDED, SUCCEEDED])
                self.assertEqual((reply.runs[0].first_day, reply.runs[0].last_day),
                                 (DAYS[0].isoformat(), DAYS[-1].isoformat()))
                self.assertEqual((reply.runs[1].first_day, reply.runs[1].last_day),
                                 (DAYS[5].isoformat(), DAYS[-1].isoformat()))
                page = (await service.reply(Request(id=4, list_runs={"limit": 10}))).list_runs
                self.assertEqual(list(page.runs[0].symbols), ["SHFE/rb/2026-05", later])

        asyncio.run(scenario())

    def test_a_daily_limit_stored_just_below_its_tick_still_runs_at_the_tick(self):
        contract = "SHFE/rb/2026-05"
        writer = Warehouse(self.directory).writer()
        writer.add_days("SHFE", "2026-01", [
            daily(contract, DAYS[0], 3000, 1000, lower_limit=Decimal("2849.999"), upper_limit=3150),
        ], [DAYS[0].isoformat()])
        version = writer.commit().identity
        config = backtest.Config(
            repository=str(self.repository), strategy="buy_then_exit", params={},
            symbols=(contract,), begin_day=DAYS[0].isoformat(), end_day=DAYS[0].isoformat(),
            deposit=Decimal(100000), costs=None, slippage_ticks=0,
            max_order_lots=Decimal(10), max_gross_lots=Decimal(10),
            max_contract_lots=Decimal(10), max_working_orders=10, dataset_version=version,
        )
        data = lab_data.Data(Dataset(self.directory), config.begin_day, config.end_day, version=version)
        contracts, _, _ = lab_data.prepare(data, config)
        self.assertEqual(contracts[0]["price_limits"][0][1], 2850 * lab_data.R)

    def test_stored_daily_price_limits_block_limit_locked_fills_and_clamp_slippage(self):
        import asterion_engine

        contract = "SHFE/rb/2026-05"
        writer = Warehouse(self.directory).writer()
        rows = [
            daily(contract, DAYS[0], 3000, 1000, lower_limit=2850, upper_limit=3150),
            # Day 1: locked at limit-up (low == upper_limit == 3050) -> buy must NOT fill.
            {**daily(contract, DAYS[1], 3050, 1000, lower_limit=2900, upper_limit=3050),
             "open": Decimal(3050), "high": Decimal(3050), "low": Decimal(3050), "close": Decimal(3050)},
            # Day 2: opens at 3048, trades below 3050 -> buy fills, clamped to upper_limit=3050 despite slippage=5.
            {**daily(contract, DAYS[2], 3048, 1000, lower_limit=2900, upper_limit=3050),
             "open": Decimal(3048), "high": Decimal(3050), "low": Decimal(3000), "close": Decimal(3048)},
            # Day 3: locked at limit-down (high == lower_limit == 2900) -> sell-to-close must NOT fill.
            {**daily(contract, DAYS[3], 2900, 1000, lower_limit=2900, upper_limit=3150),
             "open": Decimal(2900), "high": Decimal(2900), "low": Decimal(2900), "close": Decimal(2900)},
        ]
        writer.add_days("SHFE", "2026-01", rows, [day.isoformat() for day in DAYS[:4]])
        version = writer.commit().identity

        class BuyThenExit(Strategy):
            def __init__(self):
                super().__init__()
                self.step = 0

            def on_bar(self, ctx, bar):
                self.step += 1
                if self.step == 1:
                    ctx.target(bar.symbol, 1)
                elif self.step == 3:
                    ctx.target(bar.symbol, 0)

            def ready(self, ctx):
                return True

        config = backtest.Config(
            repository=str(self.repository), strategy="buy_then_exit", params={},
            symbols=(contract,), begin_day=DAYS[0].isoformat(), end_day=DAYS[3].isoformat(),
            deposit=Decimal(100000), costs=None, slippage_ticks=5,
            max_order_lots=Decimal(10), max_gross_lots=Decimal(10),
            max_contract_lots=Decimal(10), max_working_orders=10, dataset_version=version,
        )
        data = lab_data.Data(Dataset(self.directory), config.begin_day, config.end_day, version=version)
        contracts, series, _ = lab_data.prepare(data, config)
        self.assertEqual(len(contracts[0]["price_limits"]), 4)
        r = lab_data.R
        engine = asterion_engine.Replay(
            lab_data.raw(config.deposit), contracts, series,
            (10 * r, 10 * r, 10, 10 * r),
        )
        backtest.replay(engine, BuyThenExit(), {0: contract}, contracts, config)
        fills = engine.fills()
        # Only the day-2 buy fills; day-1 limit-up and day-3 limit-down both block execution.
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0][6], DAYS[2].isoformat())
        self.assertEqual(fills[0][3], 3050 * r)
        # Position remains open on day 3 because the limit-down close could not fill.
        held = [row for row in engine.positions if row[0] == DAYS[3].isoformat()]
        self.assertEqual([(row[2], row[3]) for row in held], [(r, 0)])

        # Incomplete limits (only one side present) are refused rather than silently skipped.
        bad_writer = Warehouse(self.directory).writer()
        bad_writer.add_days("SHFE", "2026-01", [
            daily(contract, DAYS[0], 3000, 1000, lower_limit=2850, upper_limit=None),
        ], [DAYS[0].isoformat()])
        bad_version = bad_writer.commit().identity
        bad_data = lab_data.Data(Dataset(self.directory), DAYS[0].isoformat(), DAYS[0].isoformat(), version=bad_version)
        with self.assertRaisesRegex(ValueError, "incomplete price limits"):
            lab_data.contract_input(bad_data, config, contract, DAYS[0].isoformat(), DAYS[0].isoformat())

    def test_diagnostics_attribute_round_trips_sectors_exposure_and_components(self):
        import asterion_engine
        from asterion_lab import diagnostics
        from asterion_strategy import CombinedStrategy
        from warehouse_fixture import contract_row, price_tick, settlement

        rb = "SHFE/rb/2026-05"
        cu = "SHFE/cu/2026-05"
        writer = Warehouse(self.directory).writer()
        writer.put_rows("contracts/SHFE", "contracts", [contract_row(rb), contract_row(cu)])
        writer.put_rows("price_ticks/SHFE", "price_ticks", [price_tick(rb), price_tick(cu)])
        for d in DAYS[:5]:
            writer.put_rows(
                f"settlement/SHFE/{d.isoformat()}", "settlement",
                [settlement(rb, d), settlement(cu, d)],
            )
        writer.add_days("SHFE", "2026-01", [
            daily(rb, DAYS[0], 3000, 500),
            daily(rb, DAYS[1], 3100, 500),
            daily(rb, DAYS[2], 3200, 500),
            daily(rb, DAYS[3], 3300, 500),
            daily(rb, DAYS[4], 3400, 500),
            daily(cu, DAYS[0], 7000, 500),
            daily(cu, DAYS[1], 6900, 500),
            daily(cu, DAYS[2], 6800, 500),
            daily(cu, DAYS[3], 6700, 500),
            daily(cu, DAYS[4], 6600, 500),
        ], [d.isoformat() for d in DAYS[:5]])
        version = writer.commit().identity

        class LongRb(Strategy):
            def ready(self, ctx):
                return True

            def on_bars(self, ctx, bars):
                seen = len(ctx.history(rb, "close", 10))
                ctx.weights({rb: 0.4 if seen in (1, 2) else 0.0, cu: 0.0})

        class ShortCu(Strategy):
            def ready(self, ctx):
                return True

            def on_bars(self, ctx, bars):
                seen = len(ctx.history(cu, "close", 10))
                ctx.weights({rb: 0.0, cu: -0.3 if seen in (1, 2) else 0.0})

        class TwoLeg(CombinedStrategy):
            def components(self):
                return [(LongRb(), 0.6), (ShortCu(), 0.4)]

        config = backtest.Config(
            repository=str(self.repository), strategy="two_leg.TwoLeg", params={},
            symbols=(rb, cu), begin_day=DAYS[0].isoformat(), end_day=DAYS[4].isoformat(),
            deposit=Decimal(1000000), costs=None, slippage_ticks=1,
            max_order_lots=Decimal(100), max_gross_lots=Decimal(500),
            max_contract_lots=Decimal(200), max_working_orders=32,
            max_gross_weight=Decimal(1), max_net_weight=Decimal(1),
            annual_periods=252, zero_risk_free=True, dataset_version=version,
        )
        data = lab_data.Data(Dataset(self.directory), config.begin_day, config.end_day, version=version)
        contracts, series, first = lab_data.prepare(data, config)
        r = lab_data.R
        engine = asterion_engine.Replay(
            lab_data.raw(config.deposit), contracts, series,
            (100 * r, 500 * r, 32, 200 * r),
        )
        symbols = {engine.unit(index): symbol for symbol, index in first.items()}
        strategy = TwoLeg()
        tracker = diagnostics.ComponentTracker(strategy, contracts)
        backtest.replay(engine, strategy, symbols, contracts, config, decided=tracker.observe)
        run_tables = backtest.tables(engine, contracts)
        diag = diagnostics.compute(config, contracts, run_tables, tracker.summary())

        self.assertGreaterEqual(diag["trades"]["count"], 2)
        self.assertAlmostEqual(diag["trades"]["win_rate"], 1.0)
        self.assertGreater(diag["costs"]["fees"], 0.0)
        self.assertGreater(diag["costs"]["estimated_slippage"], 0.0)
        self.assertGreater(diag["exposure"]["peak_margin_ratio"], 0.0)
        self.assertGreater(diag["exposure"]["peak_gross_leverage"], 0.0)
        # Per-symbol net P&L sums to actual equity change (realized + unrealized - fees).
        final_equity = float(run_tables["settlements"]["equity"][-1])
        self.assertAlmostEqual(diag["costs"]["net_pnl"], final_equity - 1000000.0, places=2)
        sectors = {row["sector"] for row in diag["by_sector"]}
        self.assertEqual(sectors, {"black", "nonferrous"})
        self.assertEqual([c["name"] for c in diag["components"]], ["LongRb", "ShortCu"])
        self.assertAlmostEqual(diag["components"][0]["share"], 0.6)
        self.assertAlmostEqual(diag["components"][0]["ready_rate"], 1.0)
        self.assertGreater(diag["components"][0]["proxy_return"], 0.0)
        # Daily process risk series, drawdowns, and equal-weight benchmark are computed.
        n_days = run_tables["settlements"].height
        self.assertEqual(len(diag["daily"]["days"]), n_days)
        self.assertEqual(len(diag["daily"]["gross_leverage"]), n_days)
        self.assertEqual(len(diag["daily"]["net_exposure"]), n_days)
        self.assertEqual(len(diag["daily"]["margin_ratio"]), n_days)
        self.assertEqual(len(diag["daily"]["daily_return"]), n_days)
        self.assertIsNotNone(diag["benchmark"])
        self.assertEqual(len(diag["benchmark"]["nav"]), n_days)
        self.assertIsInstance(diag["drawdowns"], list)
        sig = diag.get("significance")
        self.assertIsNotNone(sig)
        self.assertEqual(sig["n_days"], n_days)
        self.assertIn("psr", sig)
        self.assertIn("dsr", sig)
        self.assertIn("nw_t", sig)
        self.assertIn("nw_p", sig)

    def test_slippage_stress_sweep_runs_each_tick_level(self):
        async def exercise():
            async with self.service() as service:
                request = Request(id=1)
                sweep = request.start_sweep
                sweep.id, sweep.processes = "stress-1", 2
                sweep.slippage_ticks.extend([0, 2, 5])
                run = sweep.base
                run.repository, run.strategy = str(self.repository), "ma_cross.MaCross"
                run.symbols.append("SHFE/rb/2026-05")
                self.fill(run)
                run.params["fast"].integer = 2
                run.params["slow"].integer = 4
                run.periods_per_year, run.zero_risk_free_rate = 252, True

                reply = await service.reply(request)
                self.assertEqual(reply.WhichOneof("result"), "start_sweep", reply.error.message)
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline:
                    poll = await service.reply(Request(id=2, get_sweep={"id": "stress-1"}))
                    if not poll.get_sweep.active:
                        break
                    await asyncio.sleep(0.1)
                self.assertFalse(poll.get_sweep.active)
                self.assertEqual(len(poll.get_sweep.runs), 3)
                self.assertEqual(
                    [r.params["__slippage__"].integer for r in poll.get_sweep.runs],
                    [0, 2, 5],
                )
                self.assertTrue(all(r.state == RunState.RUN_STATE_SUCCEEDED for r in poll.get_sweep.runs))
                self.assertEqual(
                    [r.settings.slippage_ticks for r in poll.get_sweep.runs],
                    [0, 2, 5],
                )
                # Higher slippage reduces or matches total return.
                returns = [r.metrics["total_return"] for r in poll.get_sweep.runs]
                self.assertGreaterEqual(returns[0], returns[2])

        asyncio.run(exercise())

    def test_capacity_curves_share_frozen_control_after_repository_and_warehouse_change(self):
        async def exercise():
            async with self.service() as service:
                req = Request(start_backtest={"id": "seed", "strategy": "ma_cross.MaCross",
                                              "repository": str(self.repository), "symbols": ["SHFE/rb"]})
                self.fill(req.start_backtest)
                req.start_backtest.params["fast"].integer = 2
                req.start_backtest.params["slow"].integer = 4
                seed_request = Request.FromString(req.SerializeToString())
                self.assertFalse((await service.reply(req)).HasField("error"))
                await self.idle(service)
                original = service.runs.get("seed")
                self.assertEqual(original["state"], "succeeded")
                self.repository.rename(self.repository.with_name("moved"))
                self.assertNotEqual(self.publish_incomplete(), original["dataset_version"])
                req = Request(start_sweep={"id": "paired", "capacity_curve": {"run_id": "seed",
                                           "deposits": [{"text": "50000"}, {"text": "50000.00"}, {"text": "1000000"}],
                                           "competing_flow_multiples": [0, 3, 3]}, "processes": 1, "slippage_ticks": [0, 2]})
                reply = await service.reply(req)
                self.assertEqual(reply.WhichOneof("result"), "start_sweep", reply.error.message)
                await self.idle(service)
                result = (await service.reply(Request(get_sweep={"id": "paired"}))).get_sweep
                rows = result.runs
                self.assertEqual(result.capacity_curve.run_id, "seed")
                self.assertFalse(result.selected_id or result.HasField("pbo"))
                self.assertEqual([(r.settings.deposit.text, r.settings.competing_flow_multiple, r.settings.slippage_ticks) for r in rows],
                                 [(c, k, t) for c, k in (("1000000", 0), ("1000000", 3), ("50000", 0)) for t in (0, 2)])
                self.assertEqual(list((await service.reply(Request(get_run={"id": "seed"}))).get_run.capacity_sweep_ids), ["paired"])
                for row in rows:
                    settled = service.runs.table(row.id, "settlements")["equity"][-1]
                    self.assertEqual(Decimal(row.capacity_outcome.net_pnl.text), settled - Decimal(row.settings.deposit.text))
                    self.assertEqual(row.capacity_outcome.unfilled_close_orders,
                                     service.runs.record(row.id)["data"]["diagnostics"]["capacity"]["unfilled_close_orders"])
                    self.assertEqual(row.state, SUCCEEDED, row.error)
                    self.assertEqual(row.pinned.dataset_version, original["dataset_version"])
                    sig = service.runs.record(row.id)["data"]["diagnostics"]["significance"]
                    self.assertEqual(sig["trials"], 1)
                self.assertEqual(service.runs.get(rows[0].id)["metrics"], original["metrics"])
                self.assertTrue(result.capacity_curve.source_available)
                self.assertFalse((await service.reply(Request(delete_run={"id": "seed"}))).HasField("error"))
                self.repository.with_name("moved").rename(self.repository)
                seed_request.start_backtest.dataset_version = original["dataset_version"]
                self.assertFalse((await service.reply(seed_request)).HasField("error"))
                await self.idle(service)
                self.assertFalse((await service.reply(Request(get_run={"id": "seed"}))).get_run.capacity_sweep_ids)
                retained = (await service.reply(Request(get_sweep={"id": "paired"}))).get_sweep
                self.assertFalse(retained.capacity_curve.source_available)
                self.assertEqual(retained.capacity_curve.run_id, "seed")
                self.assertEqual(retained.runs, rows)


        asyncio.run(exercise())

    def test_capacity_defaults_use_only_the_source_development_window(self):
        async def exercise():
            async with self.service() as service:
                req = Request(start_backtest={"id": "split", "strategy": "ma_cross.MaCross",
                                              "repository": str(self.repository), "symbols": ["SHFE/rb"]})
                self.fill(req.start_backtest)
                req.start_backtest.holdout_day = DAYS[20].isoformat()
                self.assertFalse((await service.reply(req)).HasField("error"))
                await self.idle(service)
                with patch.object(service, "start_waiting", new_callable=AsyncMock):
                    result = await service.reply(Request(start_sweep={"id": "development", "processes": 2,
                                                 "slippage_ticks": [1], "capacity_curve": {"run_id": "split"}}))
                    self.assertFalse(result.HasField("error"), result.error.message)
                pending = (await service.reply(Request(get_sweep={"id": "development"}))).get_sweep
                self.assertTrue(pending.active)
                self.assertEqual(len(pending.runs), 7)
                self.assertTrue(all(not r.HasField("capacity_outcome") for r in pending.runs))
                await service.start_waiting()
                await self.idle(service)
                result = (await service.reply(Request(get_sweep={"id": "development"}))).get_sweep
                for r in result.runs:
                    self.assertEqual(r.state, SUCCEEDED, r.error)
                    self.assertLess(r.last_day, DAYS[20].isoformat())
                    self.assertLess(service.runs.table(r.id, "settlements")["trading_day"][-1], DAYS[20])
                    self.assertFalse(r.settings.holdout_day)
                # Cancelling a queued capacity curve before any scenario starts leaves no orphan link or source copy.
                with patch.object(service, "start_waiting", new_callable=AsyncMock):
                    queued = await service.reply(Request(start_sweep={
                        "id": "aborted-cap", "processes": 1, "slippage_ticks": [1],
                        "capacity_curve": {"run_id": "split"},
                    }))
                    self.assertFalse(queued.HasField("error"), queued.error.message)
                cancelled = await service.reply(Request(cancel_sweep={"id": "aborted-cap"}))
                self.assertFalse(cancelled.HasField("error"), cancelled.error.message)
                self.assertNotIn("aborted-cap",
                                 list((await service.reply(Request(get_run={"id": "split"}))).get_run.capacity_sweep_ids))
                self.assertFalse(list((self.directory / "sources").glob("sweep-aborted-cap-*")))
        asyncio.run(exercise())

    def test_get_activity_tracks_active_sweeps_and_session_recent_tasks(self):
        async def exercise():
            async with self.service() as service:
                idle = (await service.reply(Request(id=1, get_activity={}))).get_activity
                self.assertEqual(len(idle.active), 0)
                self.assertEqual(len(idle.recent), 0)
                self.assertGreaterEqual(idle.max_processes, 1)

                request = Request(id=2)
                sweep = request.start_sweep
                sweep.id, sweep.processes = "act-1", 1
                sweep.slippage_ticks.extend([0, 1])
                run = sweep.base
                run.repository, run.strategy = str(self.repository), "ma_cross.MaCross"
                run.symbols.append("SHFE/rb/2026-05")
                self.fill(run)
                run.params["fast"].integer = 2
                run.params["slow"].integer = 4

                reply = await service.reply(request)
                self.assertEqual(reply.WhichOneof("result"), "start_sweep", reply.error.message)

                live = (await service.reply(Request(id=3, get_activity={}))).get_activity
                self.assertEqual(len(live.active), 1)
                self.assertEqual(live.active[0].id, "act-1")
                self.assertEqual(live.active[0].total, 2)
                self.assertGreaterEqual(live.active[0].running + live.active[0].queued, 1)

                deadline = time.monotonic() + 60
                while time.monotonic() < deadline:
                    state = (await service.reply(Request(id=4, get_activity={}))).get_activity
                    if not state.active:
                        break
                    await asyncio.sleep(0.1)
                self.assertEqual(len(state.active), 0)
                self.assertEqual(len(state.recent), 1)
                finished = state.recent[0]
                self.assertEqual(finished.id, "act-1")
                self.assertEqual(finished.succeeded, 2)
                self.assertEqual(finished.failed, 0)
                self.assertEqual(finished.state, RunState.RUN_STATE_SUCCEEDED)
                self.assertGreater(finished.finished_ms, 0)

                # Deleting the sweep removes it from recent session tasks too.
                await service.reply(Request(id=5, delete_run={"id": "act-1-0"}))
                after = (await service.reply(Request(id=6, get_activity={}))).get_activity
                self.assertEqual(len(after.recent), 0)

        asyncio.run(exercise())

    def test_fee_multiplier_scales_commissions_without_changing_margin(self):
        import asterion_engine
        from asterion_lab import backtest
        from asterion_strategy import Strategy

        contract = "SHFE/rb/2026-05"
        version = Dataset(self.directory).current().identity

        class HoldOne(Strategy):
            history_limit = 10

            def ready(self, ctx):
                return True

            def on_bars(self, ctx, bars):
                ctx.target(contract, 1)

        def run_with(mult: Decimal):
            config = backtest.Config(
                repository=str(self.repository), strategy="hold.HoldOne", params={},
                symbols=(contract,), begin_day=DAYS[0].isoformat(), end_day=DAYS[3].isoformat(),
                deposit=Decimal(1000000), costs=None, slippage_ticks=0,
                max_order_lots=Decimal(100), max_gross_lots=Decimal(500),
                max_contract_lots=Decimal(200), max_working_orders=32,
                fee_multiplier=mult, dataset_version=version,
            )
            data = lab_data.Data(Dataset(self.directory), config.begin_day, config.end_day, version=version)
            contracts, series, first = lab_data.prepare(data, config)
            r = lab_data.R
            engine = asterion_engine.Replay(
                lab_data.raw(config.deposit), contracts, series,
                (100 * r, 500 * r, 32, 200 * r),
            )
            symbols = {engine.unit(index): symbol for symbol, index in first.items()}
            ctx = backtest.replay(engine, HoldOne(), symbols, contracts, config)
            self.assertEqual(ctx.max_history, 10)
            return backtest.tables(engine, contracts)

        base = run_with(Decimal("1"))
        scaled = run_with(Decimal("2.5"))
        base_fee = sum(Decimal(v) for v in base["fills"]["fee"])
        scaled_fee = sum(Decimal(v) for v in scaled["fills"]["fee"])
        self.assertGreater(base_fee, 0)
        self.assertEqual(scaled_fee, base_fee * Decimal("2.5"))
        # Margin stays identical because fee_multiplier affects commissions only.
        self.assertEqual(list(base["positions"]["margin"]), list(scaled["positions"]["margin"]))

        # margin_multiplier scales required margin while leaving commissions unchanged,
        # and intraday ctx.weights excludes unsettled positive floating profit so openings never exceed available().
        def run_margin(m_mult: Decimal):
            config = backtest.Config(
                repository=str(self.repository), strategy="hold.HoldOne", params={},
                symbols=(contract,), begin_day=DAYS[0].isoformat(), end_day=DAYS[3].isoformat(),
                deposit=Decimal(1000000), costs=None, slippage_ticks=0,
                max_order_lots=Decimal(100), max_gross_lots=Decimal(500),
                max_contract_lots=Decimal(200), max_working_orders=32,
                margin_multiplier=m_mult, dataset_version=version,
            )
            data = lab_data.Data(Dataset(self.directory), config.begin_day, config.end_day, version=version)
            contracts, series, first = lab_data.prepare(data, config)
            r = lab_data.R
            engine = asterion_engine.Replay(
                lab_data.raw(config.deposit), contracts, series,
                (100 * r, 500 * r, 32, 200 * r),
            )
            symbols = {engine.unit(index): symbol for symbol, index in first.items()}
            backtest.replay(engine, HoldOne(), symbols, contracts, config)
            return backtest.tables(engine, contracts)

        scaled_mgn = run_margin(Decimal("1.5"))
        self.assertEqual(sum(Decimal(v) for v in scaled_mgn["fills"]["fee"]), base_fee)
        self.assertEqual(
            [Decimal(v) for v in scaled_mgn["positions"]["margin"]],
            [(Decimal(v) * Decimal("1.5")).quantize(Decimal("0.01")) for v in base["positions"]["margin"]],
        )

        # Intraday unrealized profit: rb jumps +25% intraday before adding cu; weights must size off usable equity.
        r = lab_data.R
        t0 = 1_767_574_800_000_000_000
        rb_bars = [
            ("2026-01-05", t0, 3000 * r, 3000 * r, 3000 * r, 3000 * r, 1000 * r),
            ("2026-01-05", t0 + 60_000_000_000, 3000 * r, 3750 * r, 3000 * r, 3750 * r, 1000 * r),
            ("2026-01-05", t0 + 120_000_000_000, 3750 * r, 3750 * r, 3750 * r, 3750 * r, 1000 * r),
        ]
        cu_bars = [
            ("2026-01-05", t0, 5000 * r, 5000 * r, 5000 * r, 5000 * r, 1000 * r),
            ("2026-01-05", t0 + 60_000_000_000, 5000 * r, 5000 * r, 5000 * r, 5000 * r, 1000 * r),
            ("2026-01-05", t0 + 120_000_000_000, 5000 * r, 5000 * r, 5000 * r, 5000 * r, 1000 * r),
        ]
        zero_costs = [0, 0, 0, 0, int(Decimal("0.10") * r), 0, 0, 0, int(Decimal("0.10") * r)]
        intraday_contracts = [
            dict(
                venue="SHFE", symbol="SHFE/rb/2026-05", price_increment=r, quantity_increment=r,
                multiplier=10 * r, costs=[dict(effective_from="2026-01-05", source="test", values=zero_costs)],
                increments=[], slippage_ticks=0, price_limits=[], bars=rb_bars,
                settlements=[("2026-01-05", 3750 * r)], open_interest={b[1]: 5000.0 for b in rb_bars},
            ),
            dict(
                venue="SHFE", symbol="SHFE/cu/2026-05", price_increment=r, quantity_increment=r,
                multiplier=5 * r, costs=[dict(effective_from="2026-01-05", source="test", values=zero_costs)],
                increments=[], slippage_ticks=0, price_limits=[], bars=cu_bars,
                settlements=[("2026-01-05", 5000 * r)], open_interest={b[1]: 5000.0 for b in cu_bars},
            ),
        ]

        class HighLeverageIntraday(Strategy):
            def __init__(self):
                self.step_no = 0

            def ready(self, ctx):
                return True

            def on_bars(self, ctx, bars):
                self.step_no += 1
                if self.step_no == 1:
                    ctx.weights({"SHFE/rb/2026-05": 5.0, "SHFE/cu/2026-05": 0.0})
                elif self.step_no == 2:
                    ctx.weights({"SHFE/rb/2026-05": 5.0, "SHFE/cu/2026-05": 4.0})

        eng = asterion_engine.Replay(100_000 * r, intraday_contracts, [], (100 * r, 500 * r, 32, 200 * r))
        w_cfg = backtest.Config(
            repository=str(self.repository), strategy="hl.HighLeverageIntraday", params={},
            symbols=("SHFE/rb/2026-05", "SHFE/cu/2026-05"), begin_day="2026-01-05", end_day="2026-01-05",
            deposit=Decimal(100000), costs=None, slippage_ticks=0,
            max_order_lots=Decimal(100), max_gross_lots=Decimal(500),
            max_contract_lots=Decimal(200), max_working_orders=32,
            max_gross_weight=Decimal(10), max_net_weight=Decimal(10),
            max_margin_ratio=Decimal("0.95"), minutes=1,
        )
        backtest.replay(eng, HighLeverageIntraday(), {0: "SHFE/rb/2026-05", 1: "SHFE/cu/2026-05"}, intraday_contracts, w_cfg)
        self.assertEqual(eng.rejections, [])

    def test_intraday_diagnostics_attribute_china_futures_sessions(self):
        import polars as pl
        from asterion_lab import chart, diagnostics
        from asterion_lab.runs import TABLES

        def ns(local_iso: str) -> int:
            dt = datetime.datetime.fromisoformat(local_iso).replace(tzinfo=chart.BEIJING)
            return int(dt.timestamp() * 1_000_000_000)

        contract = "SHFE/rb/2026-05"
        r = lab_data.R
        config = self.config((contract,), minutes=5, slippage_ticks=1)
        contracts = [dict(
            symbol=contract, run_symbol=contract, price_increment=r, multiplier=10 * r,
            increments=[], settlements=[("2026-01-05", 3000 * r)],
        )]
        d = datetime.date(2026, 1, 5)
        fills = pl.DataFrame([
            # Night opening 15m (21:05) open -> winning close at 22:00.
            dict(fill="1", order="1", time_ns=ns("2026-01-04 21:05"), trading_day=d, contract=contract,
                 side="buy", offset="open", quantity=Decimal(1), price=Decimal(3000), fee=Decimal(5)),
            dict(fill="2", order="2", time_ns=ns("2026-01-04 22:00"), trading_day=d, contract=contract,
                 side="sell", offset="close", quantity=Decimal(1), price=Decimal(3020), fee=Decimal(5)),
            # Afternoon (14:00) open -> losing close at 14:45.
            dict(fill="3", order="3", time_ns=ns("2026-01-05 14:00"), trading_day=d, contract=contract,
                 side="buy", offset="open", quantity=Decimal(1), price=Decimal(3010), fee=Decimal(5)),
            dict(fill="4", order="4", time_ns=ns("2026-01-05 14:45"), trading_day=d, contract=contract,
                 side="sell", offset="close", quantity=Decimal(1), price=Decimal(3005), fee=Decimal(5)),
        ], schema=TABLES["fills"])
        settlements = pl.DataFrame([
            dict(trading_day=d, time_ns=ns("2026-01-05 15:00"), balance=Decimal(1000130),
                 equity=Decimal(1000130), realized=Decimal(150), fees=Decimal(20),
                 margin=Decimal(0), available=Decimal(1000130)),
        ], schema=TABLES["settlements"])
        positions = pl.DataFrame(schema=TABLES["positions"])
        diag = diagnostics.compute(config, contracts, {
            "fills": fills, "settlements": settlements, "positions": positions,
        })
        by_sess = {row["session"]: row for row in diag["by_session"]}
        self.assertEqual(set(by_sess), {"night", "afternoon", "opening_15m"})
        self.assertEqual(by_sess["night"]["trades"], 1)
        self.assertAlmostEqual(by_sess["night"]["win_rate"], 1.0)
        self.assertAlmostEqual(by_sess["night"]["net_pnl"], 190.0)
        self.assertEqual(by_sess["afternoon"]["trades"], 1)
        self.assertAlmostEqual(by_sess["afternoon"]["win_rate"], 0.0)
        self.assertAlmostEqual(by_sess["afternoon"]["net_pnl"], -60.0)
        self.assertEqual(by_sess["opening_15m"]["trades"], 1)
        self.assertEqual(by_sess["opening_15m"]["fills"], 1)


class BacktestSearch(BacktestCase):
    def test_bayesian_search_without_development_sharpe_keeps_holdout_returns_out_of_next_wave(self):
        from asterion_lab import optimize, sweeps

        request = self.sweep_request("held-out", [2, 3, 4], [5, 6, 7], 2).start_sweep
        request.search_mode = "bayes"
        request.max_trials = 6
        request.seed = 77
        parsed = sweeps.validate_sweep(request, [])
        for development_return, expected in ((0.0, 0.0), (None, -10.0)):
            with self.subTest(development_return=development_return):
                outcomes = []
                for direction in (1, -1):
                    runs, _, bayes = sweeps.plan_runs(
                        request, AdmittedRun(backtest=request.base), None, 2, parsed,
                    )
                    rows = [
                        {"id": run.backtest.id, "state": "succeeded", "metrics": {
                            "development_sharpe": None,
                            "development_total_return": development_return,
                            "total_return": direction * (index + 1) * 0.1,
                        }}
                        for index, run in enumerate(runs)
                    ]
                    sweeps.observe_bayes_rows(rows, bayes)
                    self.assertEqual(set(bayes.observed.values()), {expected})
                    next_combos = optimize.gp_suggest(
                        bayes.axis_coords, list(bayes.observed.items()), bayes.limit,
                        tried=bayes.tried, seed=bayes.seed + len(bayes.tried),
                    )
                    self.assertEqual(len(next_combos), 2)
                    outcomes.append((bayes.observed, next_combos))
                self.assertEqual(outcomes[0], outcomes[1])

    def test_embargoed_walk_forward_and_lhs_bayes_parameter_sweeps(self):
        # Embargo inserts a clean gap between training_last_day and validation first_day.
        self.assertEqual(rolling.rounds(30, 20, 4, embargo=2), [(22, 26), (26, 30)])
        with self.assertRaises(ValueError):
            rolling.rounds(22, 20, 2, embargo=2)
        with self.assertRaises(ValueError):
            rolling.normalize_objective("invalid")

        async def exercise():
            async with self.service() as service:
                req_lhs = self.sweep_request("lhs-1", [2, 3, 4], [5, 6, 7], 2)
                req_lhs.start_sweep.base.holdout_day = ""
                req_lhs.start_sweep.search_mode = "lhs"
                req_lhs.start_sweep.max_trials = 4
                req_lhs.start_sweep.seed = 42
                req_lhs.start_sweep.walk_forward.training_days = 20
                req_lhs.start_sweep.walk_forward.validation_days = 4
                req_lhs.start_sweep.walk_forward.embargo_days = 2
                req_lhs.start_sweep.walk_forward.objective = "dsr"
                req_lhs.start_sweep.walk_forward.anchored = True
                reply = await service.reply(req_lhs)
                self.assertEqual(reply.WhichOneof("result"), "start_sweep", reply.error.message)
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline:
                    poll = (await service.reply(Request(id=2, get_sweep={"id": "lhs-1"}))).get_sweep
                    if not poll.active:
                        break
                    await asyncio.sleep(0.1)
                self.assertFalse(poll.active)
                self.assertEqual(len(poll.runs), 4)
                self.assertEqual({r.state for r in poll.runs}, {SUCCEEDED})
                self.assertEqual(poll.rolling.state, SUCCEEDED)
                roll_rec = service.runs.record("lhs-1-rolling")["statistics"]["rolling"]
                self.assertEqual(roll_rec["embargo_days"], 2)
                self.assertEqual(roll_rec["objective"], "dsr")
                self.assertTrue(roll_rec["anchored"])
                first_round = roll_rec["rounds"][0]
                second_round = roll_rec["rounds"][1]
                self.assertEqual(first_round["training_first_day"], DAYS[0].isoformat())
                self.assertEqual(first_round["training_last_day"], DAYS[19].isoformat())
                self.assertEqual(first_round["first_day"], DAYS[22].isoformat())
                # Anchored window keeps training_first_day pinned at DAYS[0] while expanding training_last_day!
                self.assertEqual(second_round["training_first_day"], DAYS[0].isoformat())
                self.assertEqual(second_round["training_last_day"], DAYS[23].isoformat())

                req_bo = self.sweep_request("bo-1", [2, 3, 4], [5, 6, 7], 2)
                req_bo.start_sweep.base.holdout_day = ""
                req_bo.start_sweep.search_mode = "bayes"
                req_bo.start_sweep.max_trials = 6
                req_bo.start_sweep.seed = 77
                req_bo.start_sweep.walk_forward.CopyFrom(req_lhs.start_sweep.walk_forward)
                rejected = await service.reply(req_bo)
                self.assertEqual(rejected.error.code, INVALID)
                self.assertEqual(rejected.error.message,
                                 "Bayesian search cannot be combined with rolling validation; use grid or lhs")
                req_bo.start_sweep.ClearField("walk_forward")
                reply_bo = await service.reply(req_bo)
                self.assertEqual(reply_bo.WhichOneof("result"), "start_sweep", reply_bo.error.message)
                deadline = time.monotonic() + 90
                while time.monotonic() < deadline:
                    poll_bo = (await service.reply(Request(id=3, get_sweep={"id": "bo-1"}))).get_sweep
                    if not poll_bo.active:
                        break
                    await asyncio.sleep(0.1)
                self.assertFalse(poll_bo.active)
                self.assertEqual(len(poll_bo.runs), 6)
                self.assertEqual({r.state for r in poll_bo.runs}, {SUCCEEDED})
                self.assertFalse(poll_bo.HasField("rolling"))

        asyncio.run(exercise())

    def test_dominant_roll_merges_round_trip_and_trials_count_failures_with_capacity(self):
        import asterion_engine
        from asterion_lab import diagnostics

        class HoldAcrossRoll(Strategy):
            def ready(self, ctx):
                return True

            def on_bar(self, ctx, bar):
                if bar.time.date() == DAYS[2]:
                    ctx.target(bar.symbol, 2)
                elif bar.time.date() == DAYS[24]:
                    ctx.target(bar.symbol, 0)

        cfg = self.config(("SHFE/rb",), annual_periods=252.0, zero_risk_free=True)
        contracts, series, first = lab_data.prepare(lab_data.open_data(self.directory, cfg), cfg)
        engine = asterion_engine.Replay(
            lab_data.raw(cfg.deposit),
            contracts,
            series,
            (10 * lab_data.R, 10 * lab_data.R, 10, 10 * lab_data.R),
        )
        backtest.replay(
            engine,
            HoldAcrossRoll(),
            {engine.unit(i): s for s, i in first.items()},
            contracts,
            cfg,
        )
        run_tables = backtest.tables(engine, contracts)
        # Fills contain 4 legs (open 2605, roll-close 2605, roll-open 2610, close 2610),
        # which merge into ONE logical round-trip held from DAYS[3] to DAYS[25]!
        self.assertEqual(run_tables["fills"].height, 4)
        runs_store = Runs(self.directory)
        runs_store.fail_start("failed-1", backtest.plan(cfg, cfg.dataset_version), "boom", "failed")
        runs_store.fail_start("cancelled-1", backtest.plan(cfg, cfg.dataset_version), "stop", "interrupted")
        runs_store.start("current", backtest.plan(cfg, cfg.dataset_version))
        trials = runs_store.strategy_trials(cfg.strategy, "current", cfg.holdout_day)
        # Failed trials count toward selection bias; interrupted/cancelled runs do not!
        self.assertEqual(trials["strategy_runs"], 2)
        diag = diagnostics.compute(
            cfg,
            contracts,
            run_tables,
            series=series,
            trials={**trials, "sharpes": [0.4, 1.2]},
        )
        self.assertEqual(diag["trades"]["count"], 1)
        self.assertEqual(diag["trades"]["avg_holding_days"], float((DAYS[25] - DAYS[3]).days))
        self.assertAlmostEqual(
            diag["costs"]["net_pnl"],
            float(run_tables["settlements"]["equity"][-1] - cfg.deposit),
            places=4,
        )
        self.assertGreater(diag["capacity"]["active_bars"], 0)
        self.assertIsNotNone(diag["capacity"]["cap_hit_rate"])
        self.assertIsNotNone(diag["significance"]["sr_variance"])


if __name__ == "__main__":
    unittest.main()
