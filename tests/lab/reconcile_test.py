"""Live Trading <-> Lab backtest reconciliation tests.

Run with the bundled interpreter:
python3 -I -B reconcile_test.py <source> <generated-python> <engine-directory>
"""
from dataclasses import replace
import asyncio
from decimal import Decimal
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps/services/common/python"))
sys.path[:0] = [sys.argv.pop(1), sys.argv.pop(1), sys.argv.pop(1), str(Path(__file__).parent)]

from asterion.common_pb2 import Decimal as WireDecimal, Instrument, Offset, Period, Side  # noqa: E402
from asterion.lab_pb2 import (  # noqa: E402
    ReconcileDayAccount,
    ReconcileLive,
    ReconcilePosition,
    ReconcileStep,
    Request,
    Response,
)
from asterion.trading_pb2 import DayClose, Trade  # noqa: E402
from asterion.strategy_pb2 import (  # noqa: E402
    Bar as WireBar,
    Bars as WireBars,
    Decision,
    DominantSeries,
    Instance,
    SeriesContract,
)
from asterion_lab import (  # noqa: E402
    backtest,
    data as lab_data,
    log as lab_log,
    package,
    reconcile,
    reconcile_diff,
    reconcile_live,
    repository,
)
from asterion_strategy import Strategy  # noqa: E402
from service_fixture import Service  # noqa: E402
from reconcile_fixture import record_flat_opening, closing_funds, closing_positions  # noqa: E402
from warehouse_fixture import DAYS, warehouse  # noqa: E402
from warehouse_writer import Warehouse  # noqa: E402

EXAMPLES = Path(__file__).resolve().parents[2] / "research"


def _wdec(value) -> WireDecimal:
    text = format(Decimal(str(value)), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return WireDecimal(text="0" if text in ("", "-0") else text)


def _native_symbol(canonical: str) -> Instrument:
    ex, prod, month = canonical.split("/")
    suffix = month[3:4] + month[5:] if ex == "CZCE" else month[2:4] + month[5:]
    return Instrument(exchange=ex, symbol=f"{prod}{suffix}")


def _write_trading_artifacts(
    account_dir: Path,
    instance: Instance,
    steps: list,
    recorded_bars: list,
    orders: list,
    fills: list,
    archived_orders: list | None = None,
    archived_fills: list | None = None,
    day_closes: list | None = None,
):
    strat_dir = account_dir / "strategies"
    (strat_dir / "runs").mkdir(parents=True, exist_ok=True)
    run_db = strat_dir / "runs" / f"{instance.id}.sqlite"
    with sqlite3.connect(run_db) as conn:
        record_flat_opening(conn, instance, steps, day_closes)
        conn.execute("CREATE TABLE configuration (value BLOB NOT NULL)")
        conn.execute("CREATE TABLE steps (sequence INTEGER PRIMARY KEY, input BLOB NOT NULL, decision BLOB)")
        conn.execute("CREATE TABLE events (time_ms INTEGER NOT NULL, kind INTEGER NOT NULL, event TEXT NOT NULL)")
        conn.execute("INSERT INTO configuration VALUES (?)", (instance.SerializeToString(),))
        for seq, wire_bars, decision in steps:
            conn.execute(
                "INSERT INTO steps VALUES (?, ?, ?)",
                (seq, wire_bars.SerializeToString(), None if decision is None else decision.SerializeToString()),
            )

    bars_db = strat_dir / "bars.sqlite"
    with sqlite3.connect(bars_db) as conn:
        conn.execute(
            "CREATE TABLE bars (period INTEGER NOT NULL, end_ms INTEGER NOT NULL, "
            "exchange TEXT NOT NULL, symbol TEXT NOT NULL, bar BLOB NOT NULL, "
            "PRIMARY KEY(period, end_ms, exchange, symbol))"
        )
        for period, end_ms, bar in recorded_bars:
            conn.execute(
                "INSERT OR REPLACE INTO bars VALUES (?, ?, ?, ?, ?)",
                (int(period), end_ms, bar.instrument.exchange, bar.instrument.symbol, bar.SerializeToString()),
            )

    def _populate_journal(
        db_path: Path,
        ord_rows: list,
        fill_rows: list,
        segments: list | None = None,
        closes: list | None = None,
    ):
        with sqlite3.connect(db_path) as conn:
            conn.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute("CREATE TABLE records(sequence INTEGER PRIMARY KEY, body TEXT NOT NULL)")
            conn.execute(
                "CREATE TABLE segments(first INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, "
                "digest TEXT NOT NULL, records INTEGER NOT NULL, bytes INTEGER NOT NULL)"
            )
            conn.execute("INSERT INTO meta VALUES ('format', 'asterion.journal')")
            for first, name in (segments or []):
                conn.execute("INSERT INTO segments VALUES (?, ?, '0', 1, 1)", (first, name))
            seq = 1
            for o in ord_rows:
                conn.execute("INSERT INTO records VALUES (?, ?)", (seq, json.dumps(o)))
                seq += 1
            if fill_rows:
                conn.execute("INSERT INTO records VALUES (?, ?)", (seq, json.dumps({"trades_recorded": fill_rows})))
                seq += 1
            for c in (closes or []):
                conn.execute("INSERT INTO records VALUES (?, ?)", (seq, json.dumps({"day_closed": c})))
                seq += 1

    segments = []
    if archived_orders or archived_fills:
        (account_dir / "archives").mkdir(parents=True, exist_ok=True)
        _populate_journal(
            account_dir / "archives" / "00000001.sqlite",
            archived_orders or [],
            archived_fills or [],
        )
        segments.append((1, "00000001.sqlite"))
    _populate_journal(account_dir / "journal.sqlite", orders, fills, segments, day_closes)


class ReconcileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.lab_dir = self.root / "lab"
        self.lab_dir.mkdir()
        warehouse(self.lab_dir)
        self.version = Warehouse(self.lab_dir).current()
        self.repo = self.root / "repo"
        shutil.copytree(EXAMPLES, self.repo)
        self.account_dir = self.root / "trading-account"
        self.account_dir.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _run_reference_backtest(self, run_id="bt-1", **overrides):
        cfg = backtest.Config(
            repository=str(self.repo),
            strategy="ma_cross.MaCross",
            params={"fast": 3, "slow": 6, "lots": 2},
            symbols=("SHFE/rb",),
            begin_day=DAYS[0].isoformat(),
            end_day=DAYS[-1].isoformat(),
            deposit=Decimal("1000000"),
            costs=None,
            slippage_ticks=0,
            max_order_lots=Decimal("10"),
            max_gross_lots=Decimal("20"),
            max_contract_lots=Decimal("20"),
            max_working_orders=10,
            dataset_version=self.version.identity,
            source=str(self.repo),
        )
        cfg = replace(cfg, **overrides)
        backtest.run(self.lab_dir, run_id, cfg)
        strat = repository.load(self.repo, cfg.strategy, cfg.params)
        replayed = reconcile_diff.replay_backtest(Warehouse(self.lab_dir), cfg, strat)
        return cfg, replayed

    def _build_matching_live(self, cfg, replayed, instance_id="inst-1"):
        pkg = package.build(self.repo, cfg.strategy)
        pkg_version = pkg.manifest.version
        pkg_dir = self.account_dir / "strategies" / "packages" / pkg.manifest.name / pkg_version
        pkg_dir.mkdir(parents=True, exist_ok=True)
        for f in pkg.files:
            target = pkg_dir / f.path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(f.content)
        (pkg_dir / "strategy.json").write_text(json.dumps({
            "name": pkg.manifest.name,
            "version": pkg_version,
            "entry": pkg.manifest.entry,
            "runtime": pkg.manifest.runtime,
            "files": list(pkg.manifest.files),
        }))

        instance = Instance(
            id=instance_id,
            package_name=pkg.manifest.name,
            package_version=pkg_version,
            period=Period.PERIOD_DAY,
            series=[
                DominantSeries(
                    exchange="SHFE",
                    product="rb",
                    contracts=[
                        SeriesContract(instrument=_native_symbol("SHFE/rb/2026-05"), delivery_month="2026-05"),
                        SeriesContract(instrument=_native_symbol("SHFE/rb/2026-10"), delivery_month="2026-10"),
                    ],
                )
            ],
        )
        fixed = "/" in cfg.symbols[0].split("/", 1)[1]
        if fixed:
            instance.ClearField("series")
            instance.instruments.append(_native_symbol(cfg.symbols[0]))
        instance.period = next(p for p, n in reconcile_live.PERIOD_MINUTES.items() if n == cfg.minutes)
        instance.params["fast"].integer = 3
        instance.params["slow"].integer = 6
        instance.params["lots"].integer = 2
        instance.warmup.dataset_version = cfg.dataset_version
        instance.warmup_steps = 0

        steps = []
        recorded_bars = []
        data = replayed["data"]
        stored_rb = data.product("SHFE", "rb")
        for seq, (end_ms, dec) in enumerate(sorted(replayed["decisions"].items()), 1):
            b = replayed["bars"][(end_ms, cfg.symbols[0])]
            wire_bar = WireBar(
                instrument=_native_symbol(b["contract"]),
                trading_day=b["trading_day"],
                end_ms=end_ms,
                open=_wdec(b["open"]),
                high=_wdec(b["high"]),
                low=_wdec(b["low"]),
                close=_wdec(b["close"]),
                volume=int(b["volume"]),
                open_interest=_wdec(b["open_interest"]),
            )
            if b["roll_ratio"] is not None:
                wire_bar.roll_ratio.CopyFrom(_wdec(b["roll_ratio"]))
            if b.get("far_close") is not None:
                wire_bar.far_close.CopyFrom(_wdec(b["far_close"]))
            if b["roll_yield"] is not None:
                wire_bar.roll_yield.CopyFrom(_wdec(b["roll_yield"]))
            if b.get("near_return") is not None:
                wire_bar.near_return.CopyFrom(_wdec(b["near_return"]))
            if b.get("far_return") is not None:
                wire_bar.far_return.CopyFrom(_wdec(b["far_return"]))
            decision = Decision(sequence=seq, ready=dec["ready"])
            for sym, target in dec["targets"].items():
                decision.targets.add(instrument=_native_symbol(b["contract"]), lots=int(target["value"]))
            steps.append((seq, WireBars(sequence=seq, bars=[wire_bar]), decision))
            if fixed:
                recorded_bars.append((instance.period, end_ms, wire_bar))
                continue
            # Record both contracts' raw daily bars in bars.sqlite.
            for c_name in ("SHFE/rb/2026-05", "SHFE/rb/2026-10"):
                row = stored_rb[c_name].days.get(b["trading_day"])
                if row and row["auction"] and row["close"] is not None:
                    raw_bar = WireBar(
                        instrument=_native_symbol(c_name),
                        trading_day=b["trading_day"],
                        end_ms=end_ms,
                        open=_wdec(row["open"]),
                        high=_wdec(row["high"]),
                        low=_wdec(row["low"]),
                        close=_wdec(row["close"]),
                        volume=int(row["volume"]),
                        open_interest=_wdec(row["open_interest"]),
                    )
                    recorded_bars.append((Period.PERIOD_DAY, end_ms, raw_bar))

        orders, fills = [], []
        sequences = {batch.bars[0].end_ms: seq for seq, batch, _ in steps}
        for idx, row in enumerate(replayed["fills"].iter_rows(named=True), 1):
            inst = _native_symbol(row["contract"])
            decision_ms, _ = replayed["order_benchmarks"][row["order"]]
            target = sequences[decision_ms]
            oid = f"ord-{idx}"
            day = row["trading_day"].isoformat()
            orders.append({
                "command": {
                    "action": "submit",
                    "order_id": oid,
                    "venue": inst.exchange,
                    "symbol": inst.symbol,
                    "side": row["side"],
                    "offset": row["offset"],
                    "quantity": str(Decimal(row["quantity"]).normalize()),
                    "price": str(Decimal(row["price"]).normalize()),
                },
                "policy_revision": "p1",
                "broker_key": f"bk-{idx}",
                "trading_day": day,
                "strategy": {"instance": instance_id, "target_sequence": target, "leg": 0},
            })
            fills.append({
                "id": f"trd-{idx}",
                "order_id": oid,
                "venue": inst.exchange,
                "symbol": inst.symbol,
                "side": row["side"],
                "offset": row["offset"],
                "quantity": str(Decimal(row["quantity"]).normalize()),
                "price": str(Decimal(row["price"]).normalize()),
                "trading_day": day,
                "trade_time": "09:00:01",
                "received_ms": idx * 1000,
            })
        return instance, steps, recorded_bars, orders, fills

    def test_clean_reconciliation_passes_with_and_without_run_id_including_archives(self):
        cfg, replayed = self._run_reference_backtest("bt-clean")
        instance, steps, recorded_bars, orders, fills = self._build_matching_live(cfg, replayed)
        # Split the first order/fill into an archived journal segment to verify archive traversal.
        _write_trading_artifacts(
            self.account_dir, instance, steps, recorded_bars,
            orders[1:], fills[1:], archived_orders=orders[:1], archived_fills=fills[:1],
            day_closes=closing_funds(replayed, cfg.deposit),
        )
        # Mode 1: against saved Lab run_id
        report_run = reconcile.reconcile(
            self.account_dir, self.lab_dir, instance_id="inst-1", run_id="bt-clean",
            strategy_source=self.repo,
        )
        self.assertTrue(report_run["ok"], report_run)
        self.assertGreater(report_run["summary"]["bars"]["matched"], 20)
        self.assertGreater(report_run["summary"]["recorded_bars"]["matched"], 40)
        self.assertGreater(report_run["summary"]["decisions"]["matched"], 20)
        self.assertGreater(report_run["summary"]["fills"]["matched"], 0)
        self.assertEqual(report_run["summary"]["fills"]["live_fill_count"], len(fills))

        # Mode 2: directly from Trading package without --run-id
        report_pkg = reconcile.reconcile(
            self.account_dir, self.lab_dir, instance_id="inst-1",
        )
        self.assertTrue(report_pkg["ok"], report_pkg)
        self.assertIn("内部核平", reconcile.format_report(report_pkg))

    def test_missing_and_pending_settlement_days_stay_visible_without_a_matching_day(self):
        import polars as pl

        days = [d.isoformat() for d in DAYS[:5]]
        previous, broker_only, both_missing, replay_only, pending = days
        broker = dict(balance=Decimal(100), pre_balance=Decimal(100), commission=Decimal(0),
                      deposit=Decimal(0), withdraw=Decimal(0), margin=Decimal(0))
        replay = pl.DataFrame([dict(trading_day=d, balance=100, fees=0, margin=0)
                               for d in (previous, replay_only, pending)])
        summary, diffs = reconcile_diff.compare_accounts(
            {d: broker for d in (previous, broker_only, pending)}, replay,
            initial_deposit=Decimal(100), execution_day=broker_only, fill_begin_day=broker_only, end_day=pending,
            expected_days={both_missing}, closed_through=replay_only, warmup_only=False,
        )
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["days"], 3)
        self.assertEqual(summary["matched_days"], [])
        self.assertEqual(summary["missing_in_live"], [both_missing, replay_only])
        self.assertEqual(summary["missing_in_backtest"], [broker_only, both_missing])
        self.assertEqual(summary["pending_days"], [pending])
        self.assertIsNone(summary["balance_diff"])
        self.assertEqual(diffs, [])

    def test_calendar_day_with_no_step_or_settlement_is_still_due(self):
        import polars as pl
        from asterion.trading_pb2 import DayClose
        from unittest.mock import patch

        cfg, replayed = self._run_reference_backtest("bt-calendar")
        instance, steps, recorded, orders, fills = self._build_matching_live(cfg, replayed)
        missing_day = DAYS[6]
        surviving = [step for step in steps if step[1].bars[0].trading_day != missing_day.isoformat()]
        replayed["settlements"] = replayed["settlements"].filter(pl.col("trading_day") != missing_day)
        _write_trading_artifacts(self.account_dir, instance, surviving, recorded, orders, fills,
                                 day_closes=closing_funds(replayed, cfg.deposit))
        provisional = DayClose(trading_day=missing_day.isoformat())
        provisional.funds.balance.text = "1000000"
        flow = self.account_dir / "ctp-flow"
        flow.mkdir(exist_ok=True)
        (flow / "latest_close.pb").write_bytes(provisional.SerializeToString())
        with patch.object(reconcile_diff, "replay_backtest", return_value=replayed):
            report = reconcile.reconcile(self.account_dir, self.lab_dir, instance_id=instance.id,
                                         run_id="bt-calendar", strategy_source=self.repo)
        self.assertFalse(report["summary"]["account"]["ok"])
        self.assertEqual(report["summary"]["account"]["missing_in_live"], [missing_day.isoformat()])
        self.assertEqual(report["summary"]["account"]["missing_in_backtest"], [missing_day.isoformat()])

    def test_one_day_inspection_replays_prior_positions_and_fees_from_the_instance_start(self):
        last_day = "2026-01-30"
        cfg, replay = self._run_reference_backtest("bt-window", end_day=last_day)
        instance, steps, recorded, orders, fills = self._build_matching_live(cfg, replay)
        instance.warmup_steps = 3
        closes = closing_funds(replay, cfg.deposit)
        prior = closes[-2]
        prior["positions"] = [dict(instrument=dict(exchange="SHFE", symbol="rb2610"), side="SIDE_BUY",
                                  yesterdayLots={"text": "2"})]
        for close in closes:
            day, funds = close["trading_day"], close["funds"]
            if day >= "2026-01-20":
                funds["balance"] = {"text": str(Decimal(funds["balance"]["text"]) + 200)}
                if day == "2026-01-20":
                    funds["deposit"] = {"text": "200"}
                else:
                    funds["pre_balance"] = {"text": str(Decimal(funds["pre_balance"]["text"]) + 200)}
            if day == last_day:
                funds["withdraw"] = {"text": "50"}
                funds["balance"] = {"text": str(Decimal(funds["balance"]["text"]) - 50)}
        # Trading continued after the pinned Warehouse data. The January report ends before this bar.
        sequence = steps[-1][0] + 1
        later = WireBar()
        later.CopyFrom(steps[-1][1].bars[0])
        later.trading_day = "2026-02-16"
        later.end_ms = lab_data.close_ns(later.trading_day) // 10**6
        steps.append((sequence, WireBars(sequence=sequence, bars=[later]), None))
        _write_trading_artifacts(self.account_dir, instance, steps, recorded, orders, fills, day_closes=closes)

        def inspect(first=""):
            return reconcile.reconcile(self.account_dir, self.lab_dir, instance_id=instance.id,
                                       run_id="bt-window", strategy_source=self.repo,
                                       begin_day=first, end_day=last_day)

        full, day = inspect(), inspect(last_day)
        self.assertTrue(full["ok"], full["account_diffs"])
        self.assertTrue(day["ok"], day["account_diffs"])
        self.assertEqual(day["metadata"]["initial_equity"], full["metadata"]["initial_equity"])
        self.assertEqual(day["summary"]["account"]["matched_days"], [last_day])
        self.assertEqual(day["summary"]["account"]["latest_backtest_balance"],
                         full["summary"]["account"]["latest_backtest_balance"])
        self.assertGreater(Decimal(day["summary"]["account"]["backtest_commission"]), 0)
        self.assertEqual(day["summary"]["fills"]["matched"], 2)
        self.assertEqual(day["summary"]["decisions"]["matched"], 1)
        self.assertTrue(any(f["trading_day"] == last_day and f["offset"] == "close_yesterday" for f in fills))

    def test_far_close_uses_price_tolerance_and_preserves_the_missing_side_at_a_roll(self):
        cfg, replayed = self._run_reference_backtest("bt-far")
        instance, steps, recorded, orders, fills = self._build_matching_live(cfg, replayed)
        previous = None
        for _, batch, _ in steps:
            bar = batch.bars[0]
            if previous is not None and bar.instrument != previous.instrument:
                break
            previous = bar
        self.assertIsNotNone(previous)
        self.assertNotEqual(previous.instrument, bar.instrument)
        self.assertTrue(previous.HasField("far_close"))
        previous.far_close.text = str(Decimal(previous.far_close.text) + Decimal("2"))
        bar.far_close.text = "123"
        self.assertIsNone(replayed["bars"][(bar.end_ms, "SHFE/rb")]["far_close"])
        _write_trading_artifacts(self.account_dir, instance, steps, recorded, orders, fills,
                                 day_closes=closing_funds(replayed, cfg.deposit))

        def compare(tolerance):
            result = reconcile.reconcile(self.account_dir, self.lab_dir, instance_id=instance.id,
                                         run_id="bt-far", strategy_source=self.repo,
                                         price_tol=Decimal(tolerance))
            return result["bar_diffs"]

        before, after = compare(0)
        self.assertEqual(before["fields"]["far_close"]["delta"], "2")
        self.assertEqual(before["far_contract"], "SHFE/rb/2026-10")
        self.assertEqual((after["end_ms"], after["contract"]), (bar.end_ms, "SHFE/rb/2026-10"))
        self.assertEqual(after["fields"], {"far_close": {"live": "123", "backtest": None, "delta": None}})
        self.assertEqual(compare(2), [after])

    def test_fill_corrections_and_missing_archives_follow_the_account_journal(self):
        cfg, replayed = self._run_reference_backtest("bt-attribution")
        instance, steps, bars, orders, fills = self._build_matching_live(cfg, replayed)
        other = {**orders[0], "command": {**orders[0]["command"], "order_id": "other"},
                 "strategy": {**orders[0]["strategy"], "instance": "other-instance"}}
        corrected = {**fills[0], "order_id": "other"}
        _write_trading_artifacts(self.account_dir, instance, steps, bars, [other], [corrected],
                                 archived_orders=orders[:1], archived_fills=fills[:1])
        self.assertEqual(reconcile_live.read_live_fills(self.account_dir, instance.id)["fills"], [])
        other_fills = reconcile_live.read_live_fills(self.account_dir, "other-instance")["fills"]
        self.assertEqual([trade["order_id"] for trade in other_fills], ["other"])
        (self.account_dir / "archives" / "00000001.sqlite").unlink()
        with self.assertRaisesRegex(FileNotFoundError, "00000001.sqlite"):
            reconcile_live.read_live_fills(self.account_dir, instance.id)

    def test_replay_fails_when_a_position_is_held_through_a_month_without_prices(self):
        cfg, _ = self._run_reference_backtest("bt-unpriced")
        store = Warehouse(self.lab_dir)
        writer = store.writer()
        rows = store.read(writer.base, "daily/SHFE/2026-01").to_dicts()
        for row in rows:
            if row["contract"] == "SHFE/rb/2026-05" and row["day"] >= DAYS[18]:
                row["open"] = None
            row["day"] = row["day"].isoformat()
        writer.put_rows("daily/SHFE/2026-01", "daily", rows,
                        days=[day.isoformat() for day in DAYS])
        writer.commit()

        class Pause(Strategy):
            def on_bar(self, ctx, bar):
                if bar.time.date() == DAYS[2]:
                    ctx.target(bar.symbol, 1)

            def ready(self, ctx):
                return ctx.time.date() <= DAYS[2]

        config = replace(cfg, dataset_version=Warehouse(self.lab_dir).current().identity)
        with self.assertRaisesRegex(ValueError, "prices of SHFE/rb/2026-05 are missing on .*while it is held"):
            reconcile_diff.replay_backtest(Warehouse(self.lab_dir), config, Pause())

    def test_live_steps_with_no_recorded_contract_bars_report_missing_evidence(self):
        cfg, replayed = self._run_reference_backtest("bt-missing-raw")
        instance, steps, _, orders, fills = self._build_matching_live(cfg, replayed)
        _write_trading_artifacts(self.account_dir, instance, steps, [], orders, fills)
        report = reconcile.reconcile(self.account_dir, self.lab_dir, instance_id=instance.id,
                                     run_id="bt-missing-raw", strategy_source=self.repo)
        self.assertFalse(report["ok"])
        self.assertFalse(report["metadata"]["warmup_only"])
        self.assertGreater(report["summary"]["recorded_bars"]["missing_in_live"], 0)

    def test_detects_bar_decision_and_fill_discrepancies_and_respects_tolerances(self):
        cfg, replayed = self._run_reference_backtest("bt-diff")
        instance, steps, recorded_bars, orders, fills = self._build_matching_live(cfg, replayed, "inst-diff")

        # 1) Corrupt close and volume on step index 8, and change decision target on step index 10.
        seq8, wb8, dec8 = steps[8]
        bad_bar = WireBar()
        bad_bar.CopyFrom(wb8.bars[0])
        bad_bar.close.text = str(Decimal(bad_bar.close.text) + Decimal("5"))
        bad_bar.volume += 7
        steps[8] = (seq8, WireBars(sequence=seq8, bars=[bad_bar]), Decision(sequence=seq8, ready=not dec8.ready))

        seq10, wb10, dec10 = steps[10]
        bad_dec = Decision(sequence=seq10, ready=dec10.ready)
        bad_dec.targets.add(instrument=wb10.bars[0].instrument, lots=99)
        steps[10] = (seq10, wb10, bad_dec)

        # 2) Drop one recorded bar from bars.sqlite and add fill slippage of +2 ticks on first fill.
        recorded_bars = recorded_bars[:-1]
        fills[0]["price"] = str(Decimal(fills[0]["price"]) + Decimal("2"))

        _write_trading_artifacts(self.account_dir, instance, steps, recorded_bars, orders, fills)

        out_json = self.root / "report.json"
        with self.assertRaises(SystemExit) as ctx:
            reconcile.main([
                "--trading-account", str(self.account_dir),
                "--lab-dir", str(self.lab_dir),
                "--instance", "inst-diff",
                "--run-id", "bt-diff",
                "--strategy-source", str(self.repo),
                "--output", str(out_json),
            ])
        self.assertEqual(ctx.exception.code, 1)
        report = json.loads(out_json.read_text())
        self.assertFalse(report["ok"])
        self.assertEqual(report["summary"]["bars"]["mismatched"], 1)
        self.assertEqual(report["bar_diffs"][0]["fields"]["close"]["delta"], "5")
        self.assertEqual(report["bar_diffs"][0]["fields"]["volume"]["delta"], "7")
        self.assertEqual(report["summary"]["recorded_bars"]["missing_in_live"], 1)
        # Step 8 decision diff is tagged caused_by_bar_diff=True; step 10 is False.
        by_seq = {d["sequence"]: d for d in report["decision_diffs"]}
        self.assertTrue(by_seq[seq8]["caused_by_bar_diff"])
        self.assertFalse(by_seq[seq10]["caused_by_bar_diff"])
        self.assertEqual(report["summary"]["fills"]["mismatched"], 1)
        self.assertEqual(report["fill_diffs"][0]["price_delta"], "2")

        # Allowing fill_price_tol=2 clears fill diffs while keeping bar/decision diffs.
        relaxed = reconcile.reconcile(
            self.account_dir, self.lab_dir, instance_id="inst-diff", run_id="bt-diff",
            strategy_source=self.repo, fill_price_tol=Decimal("2"),
        )
        self.assertTrue(relaxed["summary"]["fills"]["ok"])
        self.assertFalse(relaxed["ok"])

    def test_run_id_replays_live_window_and_skips_warmup_execution_and_normalizes_non_shfe_offsets(self):
        # Backtest run_id covers only the first half of DAYS, while live ran later with warmup.
        early_cfg = backtest.Config(
            repository=str(self.repo),
            strategy="ma_cross.MaCross",
            params={"fast": 3, "slow": 6, "lots": 2},
            symbols=("SHFE/rb",),
            begin_day=DAYS[0].isoformat(),
            end_day=DAYS[12].isoformat(),
            deposit=Decimal("1000000"),
            costs=None,
            slippage_ticks=0,
            max_order_lots=Decimal("10"),
            max_gross_lots=Decimal("20"),
            max_contract_lots=Decimal("20"),
            max_working_orders=10,
            dataset_version=self.version.identity,
            source=str(self.repo),
        )
        backtest.run(self.lab_dir, "bt-early", early_cfg)

        full_cfg = backtest.Config(**{**early_cfg.__dict__, "end_day": DAYS[-1].isoformat()})
        strat = repository.load(self.repo, full_cfg.strategy, full_cfg.params)
        probe = reconcile_diff.replay_backtest(Warehouse(self.lab_dir), full_cfg, strat)
        sorted_times = sorted(probe["decisions"])
        # Treat first 12 steps as warmup (execute=false), remaining steps as live (in bars.sqlite).
        live_start_ms = sorted_times[12]
        replayed = reconcile_diff.replay_backtest(
            Warehouse(self.lab_dir), full_cfg,
            repository.load(self.repo, full_cfg.strategy, full_cfg.params),
            execute_from_ms=live_start_ms,
        )
        instance, steps, recorded_bars, orders, fills = self._build_matching_live(
            full_cfg, replayed, "inst-warmup"
        )
        instance.local_bars = True
        instance.warmup_steps = 12
        _write_trading_artifacts(self.account_dir, instance, steps, recorded_bars, orders, fills,
                                 day_closes=closing_funds(replayed, full_cfg.deposit))

        report = reconcile.reconcile(
            self.account_dir, self.lab_dir, instance_id="inst-warmup", run_id="bt-early",
            strategy_source=self.repo,
        )
        self.assertTrue(report["ok"], report)
        self.assertGreater(report["summary"]["bars"]["matched"], 20)
        self.assertEqual(report["summary"]["fills"]["live_only"], 0)
        self.assertEqual(report["summary"]["fills"]["backtest_only"], 0)
        self.assertEqual(report["summary"]["recorded_bars"]["matched"],
                         sum(row[1] >= live_start_ms for row in recorded_bars))

        # Non-SHFE/INE close_yesterday matches live generic close.
        live_dce = [{
            "trading_day": "2026-09-28", "contract": "DCE/m/2026-09",
            "target_sequence": 2, "order_id": "o", "trade_id": "t",
            "side": "sell", "offset": "close", "quantity": Decimal("2"), "price": Decimal("3000"),
        }]
        bt_dce = [{
            "trading_day": "2026-09-28", "contract": "DCE/m/2026-09",
            "target_sequence": 2, "order_id": "o", "trade_id": "t",
            "side": "sell", "offset": "close_yesterday", "quantity": Decimal("2"), "price": Decimal("3000"),
        }]
        fill_sum, fill_diffs = reconcile_diff.compare_fills(live_dce, bt_dce, Decimal(0))
        self.assertTrue(fill_sum["ok"], fill_diffs)

    def test_warmup_only_instance_starts_fresh_inside_the_reference_run_without_fills(self):
        day = DAYS[1].isoformat()
        start = lab_data.close_ns(day) // 10**6 - 6 * 60 * 60 * 1000
        writer = Warehouse(self.lab_dir).writer()
        for month in ("2026-05", "2026-10"):
            writer.put_rows(f"minutes/SHFE/{day}/rb/{month}", "minutes", [
                dict(exchange="SHFE", product="rb", contract=f"SHFE/rb/{month}", day=day,
                     start_ms=start + minute * 60_000, partial=False,
                     open=3000 + minute, high=3001 + minute, low=2999 + minute, close=3000 + minute,
                     volume=1, average_price=None, open_interest=1000)
                for minute in range(60)
            ], days=[day])
        self.version = writer.commit()
        cfg, reference = self._run_reference_backtest(
            "bt-before-warmup", minutes=5, begin_day=day, end_day=day
        )
        times = sorted(reference["decisions"])
        warmup = reconcile_diff.replay_backtest(
            Warehouse(self.lab_dir), cfg,
            repository.load(self.repo, cfg.strategy, cfg.params),
            begin_ms=times[3], end_ms=times[8], execute_from_ms=times[8] + 1,
        )
        instance, steps, _, orders, fills = self._build_matching_live(cfg, warmup, "only-warmup")
        instance.period = Period.PERIOD_MINUTES_5
        instance.warmup_steps = len(steps)
        self.assertEqual(len(steps), 6)
        self.assertEqual(fills, [])
        _write_trading_artifacts(self.account_dir, instance, steps, [], orders, fills)
        report = reconcile.reconcile(
            self.account_dir, self.lab_dir, instance_id="only-warmup", run_id="bt-before-warmup",
            strategy_source=self.repo,
        )
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["summary"]["decisions"]["matched"], len(steps))
        self.assertEqual(report["summary"]["fills"]["backtest_fill_count"], 0)
        self.assertTrue(report["metadata"]["warmup_only"])

    def test_fixed_month_keeps_targets_partial_fills_manual_trades_and_the_published_version(self):
        contract = "SHFE/rb/2026-05"
        old_day, day = (d.isoformat() for d in DAYS[1:3])
        (self.repo / "strategies/twice.py").write_text(
            "from asterion_strategy import Strategy\nclass Twice(Strategy):\n"
            "    params = {'fast': 3, 'slow': 6, 'lots': 2}\n"
            "    def ready(self, ctx): return True\n"
            "    def on_bar(self, ctx, bar):\n"
            "        n = len(ctx.history(bar.symbol, 'close', 4))\n"
            "        ctx.target(bar.symbol, [2, 4, -1, -1][n-1])\n"
        )

        def publish_minutes(date):
            start = lab_data.close_ns(date) // 10**6 - 6 * 3600_000
            writer = Warehouse(self.lab_dir).writer()
            writer.put_rows(f"minutes/SHFE/{date}/rb/2026-05", "minutes", [
                dict(exchange="SHFE", product="rb", contract=contract, day=date, start_ms=start + i * 60_000,
                     partial=False, open=3000, high=3010, low=2990, close=3000, volume=100, average_price=None,
                     open_interest=1000) for i in range(30)
            ], days=[date])
            return writer.commit().identity

        original = publish_minutes(old_day)
        cfg, _ = self._run_reference_backtest("fixed", strategy="twice.Twice", symbols=(contract,), minutes=5, begin_day=old_day,
                                               end_day=old_day, dataset_version=original, slippage_ticks=2)
        version = publish_minutes(day)
        replay = reconcile_diff.replay_backtest(Warehouse(self.lab_dir), replace(cfg, begin_day=day, end_day=day,
                                                dataset_version=version), repository.load(self.repo, cfg.strategy, cfg.params))
        instance, steps, bars, orders, fills = self._build_matching_live(cfg, replay)
        manifest = self.account_dir / "strategies/packages" / instance.package_name / instance.package_version / "strategy.json"
        manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "research": {"runId": "fixed", "datasetVersion": original}}))
        by_target = {o["command"]["order_id"]: o["strategy"]["target_sequence"] for o in orders}
        buys = [f for f in fills if f["side"] == "buy"]
        self.assertEqual([by_target[f["order_id"]] for f in buys], [1, 2])
        first, second = buys
        first["quantity"] = "1"
        split = {**first, "id": "SHFE:partial"}
        manual = {**first, "id": "SHFE:manual", "order_id": "manual"}
        outside = {**first, "id": "SHFE:external", "order_id": "counter-only"}
        orders.append({"command": {**orders[0]["command"], "order_id": "manual"}})
        fills.extend([split, manual, outside])
        _write_trading_artifacts(self.account_dir, instance, steps, bars, orders, fills,
                                 day_closes=closing_funds(replay, cfg.deposit))

        def inspect(run_id="fixed", **options):
            return reconcile.reconcile(self.account_dir, self.lab_dir, instance_id=instance.id, run_id=run_id,
                                       dataset_version=version, strategy_source=self.repo, **options)

        clean = inspect()
        self.assertTrue(clean["ok"], clean["fill_diffs"])
        self.assertEqual((clean["metadata"]["published_dataset_version"], clean["metadata"]["dataset_version"]),
                         (original, version))
        backtest.run(self.lab_dir, "alternate", replace(cfg, dataset_version=version))
        alternate = inspect("alternate")["metadata"]
        self.assertEqual((alternate["published_run_id"], alternate["published_dataset_version"],
                          alternate["reference_dataset_version"]), ("fixed", original, version))
        self.assertEqual([f["source"] for f in clean["other_fills"]], ["external", "manual"])
        self.assertEqual(clean["summary"]["fills"]["p90_slippage_ticks"], 2)
        self.assertEqual(clean["summary"]["fills"]["p90_relative_ticks"], 0)
        matched = next(r for r in clean["matched_fills"] if r["target_sequence"] == 1)
        self.assertEqual({r["trade_id"] for r in matched["live_fills"]}, {first["id"], split["id"]})
        self.assertEqual(clean["summary"]["statement"]["status"], "pending")

        missing = next(f for f in fills if f["side"] == "sell" and f["offset"] == "open")
        shifted = {**split, "order_id": second["order_id"]}
        with sqlite3.connect(self.account_dir / "journal.sqlite") as conn:
            conn.execute("UPDATE records SET body=? WHERE body LIKE '%trades_recorded%'",
                         (json.dumps({"trades_recorded": [f for f in fills if f not in (missing, split)] + [shifted]}),))
        bad = inspect()
        self.assertEqual({r["target_sequence"]: r["qty_delta"] for r in bad["fill_diffs"] if r["side"] == "buy"},
                         {1: "-1", 2: "1"})
        self.assertEqual([(r["target_sequence"], r["side"], r["offset"]) for r in bad["fill_diffs"]
                          if r["kind"] == "backtest_only"], [(3, "sell", "open")])
        missing_leg, = next(r["orders"] for r in bad["fill_diffs"] if r["kind"] == "backtest_only")
        self.assertEqual((missing_leg["order_id"], missing_leg["filled"]), (missing["order_id"], "0"))
        self.assertFalse(bad["ok"])

        with sqlite3.connect(self.account_dir / "journal.sqlite") as conn:
            conn.execute("INSERT INTO records(body) VALUES(?)", (json.dumps({"orders_terminal": [
                {"order_id": missing["order_id"], "filled": missing["quantity"]}]}),))
        receipt_diff, = [r for r in inspect()["fill_diffs"] if r["kind"] == "receipt_mismatch"]
        self.assertEqual(receipt_diff["orders"][0]["reported_filled"], missing["quantity"])

    def test_requested_last_open_day_without_any_strategy_or_account_record_is_reported(self):
        cfg, replay = self._run_reference_backtest("tail", symbols=("SHFE/rb/2026-05",))
        instance, steps, bars, orders, fills = self._build_matching_live(cfg, replay)
        day = steps[-1][1].bars[0].trading_day
        _write_trading_artifacts(self.account_dir, instance, steps[:-1], bars, orders, fills,
                                 day_closes=[c for c in closing_funds(replay, cfg.deposit) if c["trading_day"] < day])
        report = reconcile.reconcile(self.account_dir, self.lab_dir, instance_id=instance.id, run_id="tail",
                                     begin_day=day, end_day=day)
        self.assertFalse(report["ok"])
        self.assertEqual(report["summary"]["account"]["missing_in_live"], [day])
        self.assertEqual(report["summary"]["account"]["missing_live_steps"], [day])
        self.assertEqual(report["summary"]["recorded_bars"]["matched"], 1)
        self.assertEqual(report["bar_diffs"][0]["trading_day"], day)

    def test_opening_cost_and_independent_statement_distinguish_today_from_yesterday(self):
        day = DAYS[5].isoformat()
        contract = "SHFE/rb/2026-05"
        cfg, reference = self._run_reference_backtest("opening", symbols=(contract,), begin_day=day, end_day=day)
        prices = reference["data"].product("SHFE", "rb")[contract].days
        prev = prices[max(d for d in prices if d < day)]["settlement"]
        today_price = prev + 5
        multiplier = Decimal(reference["contracts"][0]["multiplier"]).scaleb(-8)
        replay = reconcile_diff.replay_backtest(
            Warehouse(self.lab_dir), cfg, repository.load(self.repo, cfg.strategy, cfg.params),
            initial_positions=[dict(contract=contract, side="buy", today=False, lots=Decimal(2), price=prev),
                               dict(contract=contract, side="buy", today=True, lots=Decimal(1), price=today_price)])
        instance, steps, bars, orders, fills = self._build_matching_live(cfg, replay)
        closes = closing_funds(replay, cfg.deposit)
        _write_trading_artifacts(self.account_dir, instance, steps, bars, orders, fills, day_closes=closes)
        opening = DayClose(trading_day=day, funds={"pre_balance": _wdec(cfg.deposit)}, positions=[dict(
            instrument=_native_symbol(contract), side=Side.SIDE_BUY, today_lots=_wdec(1), yesterday_lots=_wdec(2),
            cost=_wdec((prev * 2 + today_price) * multiplier))])
        with sqlite3.connect(self.account_dir / "strategies/runs" / f"{instance.id}.sqlite") as conn:
            conn.execute("UPDATE opening_account SET value=?", (opening.SerializeToString(),))
        stmt_day = {"trading_day": day, **{k:v["text"] for k,v in closes[0]["funds"].items()},
                    "positions": [dict(contract=contract, side="buy", today=1, yesterday=2)], "fills": []}
        statement = {"account_id": self.account_dir.name, "days": [stmt_day]}

        def inspect():
            return reconcile.reconcile(self.account_dir, self.lab_dir, instance_id=instance.id, run_id="opening",
                                       settlement_statement=json.dumps(statement).encode())

        clean = inspect()
        self.assertTrue(clean["ok"], clean["account_diffs"])
        self.assertEqual(clean["summary"]["statement"]["matched_days"], [day])
        self.assertEqual([(p["bucket"], Decimal(p["price"])) for p in clean["opening_positions"]],
                         [("yesterday", prev), ("today", today_price)])
        pos = closes[0]["positions"][0]
        pos["today_lots"], pos["yesterday_lots"] = pos["yesterday_lots"], pos["today_lots"]
        with sqlite3.connect(self.account_dir / "journal.sqlite") as conn:
            conn.execute("UPDATE records SET body=? WHERE body LIKE '%day_closed%'",
                         (json.dumps({"day_closed": closes[0]}),))
        stmt_day["fills"].append(dict(id="SHFE:007", contract=contract, side="buy", offset="open", lots=1, price=str(prev)))
        result = inspect()
        self.assertFalse(result["ok"])
        diff, = result["account_diffs"]
        self.assertEqual(diff["margin_delta"], "0")
        self.assertEqual([(d["bucket"], d["live"], d["backtest"]) for d in diff["positions"]],
                         [("today", "2", "1"), ("yesterday", "1", "2")])
        self.assertEqual([(d["kind"], d["identity"]) for d in result["statement_diffs"]],
                         [("position", [contract, "buy"]), ("fill", ["SHFE:007", "buy"])])
        statement["days"] = []
        self.assertEqual(inspect()["statement_diffs"], [{"trading_day": day, "kind": "missing_statement"}])
        statement["account_id"] = "another-account"
        with self.assertRaisesRegex(ValueError, "statement account differs"):
            inspect()

    def test_realized_slippage_ticks_accounts_for_side_and_percentiles(self):
        # Tick = 2; buy higher (+4 => +2 ticks adverse), sell lower (-2 => +1 tick adverse),
        # buy lower (-2 => -1 tick favorable), sell higher (+0 => 0 ticks).
        live = [
            {"trading_day": "2026-01-05", "contract": "SHFE/rb/2026-05", "side": "buy", "offset": "open",
             "quantity": Decimal("1"), "price": Decimal("3504")},
            {"trading_day": "2026-01-06", "contract": "SHFE/rb/2026-05", "side": "sell", "offset": "close",
             "quantity": Decimal("1"), "price": Decimal("3518")},
            {"trading_day": "2026-01-07", "contract": "SHFE/rb/2026-05", "side": "buy", "offset": "open",
             "quantity": Decimal("1"), "price": Decimal("3498")},
            {"trading_day": "2026-01-08", "contract": "SHFE/rb/2026-05", "side": "sell", "offset": "close",
             "quantity": Decimal("1"), "price": Decimal("3510")},
        ]
        bt = [
            {"trading_day": "2026-01-05", "contract": "SHFE/rb/2026-05", "side": "buy", "offset": "open",
             "quantity": Decimal("1"), "price": Decimal("3500")},
            {"trading_day": "2026-01-06", "contract": "SHFE/rb/2026-05", "side": "sell", "offset": "close",
             "quantity": Decimal("1"), "price": Decimal("3520")},
            {"trading_day": "2026-01-07", "contract": "SHFE/rb/2026-05", "side": "buy", "offset": "open",
             "quantity": Decimal("1"), "price": Decimal("3500")},
            {"trading_day": "2026-01-08", "contract": "SHFE/rb/2026-05", "side": "sell", "offset": "close",
             "quantity": Decimal("1"), "price": Decimal("3510")},
        ]
        for idx, (actual, expected) in enumerate(zip(live, bt), 1):
            for item in (actual, expected):
                item.update(target_sequence=idx, order_id=str(idx), trade_id=str(idx))
            expected["reference_open"] = expected["price"]
        summary, diffs = reconcile_diff.compare_fills(live, bt, Decimal(0), tick_lookup=lambda _c, _d: Decimal("2"))
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["slippage_samples"], 4)
        self.assertAlmostEqual(summary["mean_slippage_ticks"], 0.5)
        self.assertAlmostEqual(summary["median_slippage_ticks"], 0.5)
        self.assertAlmostEqual(summary["p90_slippage_ticks"], 1.7)
        self.assertAlmostEqual(summary["max_slippage_ticks"], 2.0)
        by_day = {item["trading_day"]: item for item in diffs}
        self.assertEqual(by_day["2026-01-05"]["relative_ticks"], 2.0)
        self.assertEqual(by_day["2026-01-06"]["relative_ticks"], 1.0)
        self.assertEqual(by_day["2026-01-07"]["relative_ticks"], -1.0)

    def test_reconcile_live_rpc_round_trip_and_slippage_reporting(self):
        cfg, replayed = self._run_reference_backtest("bt-rpc")
        instance, steps, recorded_bars, orders, fills = self._build_matching_live(cfg, replayed, "inst-rpc")

        side_enum = {"buy": Side.SIDE_BUY, "sell": Side.SIDE_SELL}
        offset_enum = {
            "open": Offset.OFFSET_OPEN,
            "close": Offset.OFFSET_CLOSE,
            "close_today": Offset.OFFSET_CLOSE_TODAY,
            "close_yesterday": Offset.OFFSET_CLOSE_YESTERDAY,
        }

        origins = {o["command"]["order_id"]: o["strategy"] for o in orders}

        def make_request(fill_rows):
            return Request(
                id=1,
                reconcile_live=ReconcileLive(
                    instance=instance,
                    opening_account=DayClose(trading_day=steps[0][1].bars[0].trading_day, funds={"pre_balance": _wdec(cfg.deposit)}),
                    steps=[
                        ReconcileStep(sequence=seq, input=wb, decision=dec)
                        for seq, wb, dec in steps
                    ],
                    recorded_bars=[bar for _, _, bar in recorded_bars],
                    live_fills=[
                        Trade(id=f["id"], order_id=f["order_id"], strategy_instance=instance.id,
                            target_sequence=origins[f["order_id"]]["target_sequence"], leg=0,
                            trading_day=f["trading_day"],
                            instrument=Instrument(exchange=f["venue"], symbol=f["symbol"]),
                            side=side_enum[f["side"]],
                            offset=offset_enum[f["offset"]],
                            lots=_wdec(f["quantity"]),
                            price=_wdec(f["price"]),
                        )
                        for f in fill_rows
                    ],
                    day_accounts=[ReconcileDayAccount(trading_day=c["trading_day"], positions=c["positions"], **c["funds"])
                                  for c in closing_funds(replayed, cfg.deposit)],
                    run_id="bt-rpc",
                    repository=str(self.repo),
                ),
            )

        logger = lab_log.ProcessLog("lab", self.root)
        service = Service("lab", self.lab_dir, logger)
        try:
            reply_ok = asyncio.run(service.reply(make_request(fills)))
            self.assertEqual(reply_ok.WhichOneof("result"), "reconcile_live", reply_ok)
            self.assertTrue(reply_ok.reconcile_live.ok, reply_ok.reconcile_live.report)
            report_ok = json.loads(reply_ok.reconcile_live.report)
            self.assertGreater(report_ok["summary"]["fills"]["slippage_samples"], 0)
            self.assertEqual(report_ok["summary"]["fills"]["mean_slippage_ticks"], 0.0)

            slipped = [dict(f) for f in fills]
            delta = Decimal("2") if slipped[0]["side"] == "buy" else Decimal("-2")
            slipped[0]["price"] = str(Decimal(slipped[0]["price"]) + delta)
            reply_diff = asyncio.run(service.reply(make_request(slipped)))
            self.assertEqual(reply_diff.WhichOneof("result"), "reconcile_live", reply_diff)
            self.assertFalse(reply_diff.reconcile_live.ok)
            report_diff = json.loads(reply_diff.reconcile_live.report)
            self.assertEqual(report_diff["summary"]["fills"]["max_slippage_ticks"], 2.0)
            self.assertEqual(report_diff["fill_diffs"][0]["relative_ticks"], 2.0)
        finally:
            service.reads.shutdown(wait=True)

    def test_desktop_reads_later_pages_of_the_same_pinned_report(self):
        from unittest.mock import patch
        from asterion import lab_pb2
        from asterion_lab.warehouse_client import Endpoint

        service = Service("lab", self.lab_dir, lab_log.ProcessLog("lab", self.root), Endpoint(self.root))
        self.addCleanup(service.reads.shutdown)
        rows = [{"target_sequence": i} for i in range(105)]
        async def replay(*args, input, timeout):
            selected = ReconcileLive.FromString(input)
            self.assertEqual(selected.trading_connection, "sim")
            self.assertEqual(selected.dataset_version, self.version.identity)
            self.assertFalse(selected.steps)
            return lab_pb2.ReconcileResult(ok=True, report=json.dumps({"ok": True, "matched_fills": rows})).SerializeToString()

        async def read():
            with patch("asterion_lab.service.worker.output", side_effect=replay) as worker:
                start = await service.reply(Request(id=1, reconcile_live=ReconcileLive(trading_connection="sim")))
                report_id = start.reconcile_live.report_id
                self.assertTrue(report_id, start)
                pages = []
                for page in range(3):
                    result = (await service.reply(Request(id=2, get_reconcile_page=lab_pb2.GetReconcilePage(
                        report_id=report_id, page=page)))).get_reconcile_page
                    self.assertEqual(result.pages, 3)
                    content = json.loads(result.report)
                    self.assertEqual(content["totals"]["matched_fills"], 105)
                    self.assertLessEqual(len(content["matched_fills"]), 50)
                    pages.extend(content["matched_fills"])
                self.assertEqual(pages, rows)
                worker.assert_awaited_once()
        asyncio.run(read())

    def test_seeded_initial_positions_live_equity_account_checks_and_multi_mib_socket_frame(self):
        import struct
        from asterion_lab import __main__ as lab_main

        # Reference run uses 1,000,000 deposit, while live runs with 500,000 pre_balance
        # and an existing 2-lot position entering step 13 (after 12 warmup steps).
        cfg, full_probe = self._run_reference_backtest("bt-seeded")
        sorted_times = sorted(full_probe["decisions"])
        live_start_ms = sorted_times[12]
        live_first_day = full_probe["bars"][(live_start_ms, "SHFE/rb")]["trading_day"]
        prior_day = full_probe["bars"][(sorted_times[11], "SHFE/rb")]["trading_day"]
        prior_contract = full_probe["bars"][(sorted_times[11], "SHFE/rb")]["contract"]

        live_cfg = replace(cfg, deposit=Decimal("500000"))
        replayed = reconcile_diff.replay_backtest(
            Warehouse(self.lab_dir),
            live_cfg,
            repository.load(self.repo, live_cfg.strategy, live_cfg.params),
            execute_from_ms=live_start_ms,
            initial_positions=[{
                "contract": prior_contract,
                "side": "buy",
                "lots": Decimal("2"),
                "today": False,
            }],
        )
        instance, steps, recorded_bars, orders, fills = self._build_matching_live(
            live_cfg, replayed, "inst-seeded"
        )
        instance.local_bars = True
        instance.warmup_steps = 12

        # Build matching daily DayClose records from `replayed["settlements"]` plus prior_day position.
        day_closes_json = [{
            "tradingDay": prior_day,
            "funds": {
                "preBalance": {"text": "500000"},
                "balance": {"text": "500000"},
                "commission": {"text": "0"},
                "margin": {"text": "7000"},
            },
            "positions": [{
                "instrument": {
                    "exchange": _native_symbol(prior_contract).exchange,
                    "symbol": _native_symbol(prior_contract).symbol,
                },
                "side": "SIDE_BUY",
                "todayLots": {"text": "0"},
                "yesterdayLots": {"text": "2"},
                "cost": {"text": "0"},
            }],
        }]
        rpc_day_accounts = [
            ReconcileDayAccount(
                trading_day=prior_day,
                pre_balance=_wdec("500000"),
                balance=_wdec("500000"),
                positions=[
                    ReconcilePosition(
                        trading_day=prior_day,
                        instrument=_native_symbol(prior_contract),
                        side=Side.SIDE_BUY,
                        today_lots=_wdec("0"),
                        yesterday_lots=_wdec("2"),
                    )
                ],
            )
        ]
        prev_bal = Decimal("500000")
        prev_fees = Decimal(0)
        for row in replayed["settlements"].iter_rows(named=True):
            d = row["trading_day"].isoformat()
            bal = Decimal(row["balance"])
            fees = Decimal(row["fees"])
            mgn = Decimal(row["margin"])
            comm = fees - prev_fees
            if d >= live_first_day:
                day_closes_json.append({
                    "tradingDay": d,
                    "positions": closing_positions(replayed, d),
                    "funds": {
                        "preBalance": {"text": str(prev_bal)},
                        "balance": {"text": str(bal)},
                        "commission": {"text": str(comm)},
                        "margin": {"text": str(mgn)},
                        "deposit": {"text": "0"},
                        "withdraw": {"text": "0"},
                    },
                })
                rpc_day_accounts.append(
                    ReconcileDayAccount(
                        trading_day=d, positions=closing_positions(replayed, d),
                        pre_balance=_wdec(prev_bal),
                        balance=_wdec(bal),
                        commission=_wdec(comm),
                        margin=_wdec(mgn),
                    )
                )
            prev_bal = bal
            prev_fees = fees

        live_fills_after = [f for f in fills if f["trading_day"] >= live_first_day]
        live_orders_after = [o for o in orders if o["trading_day"] >= live_first_day]
        _write_trading_artifacts(
            self.account_dir,
            instance,
            steps,
            recorded_bars,
            live_orders_after,
            live_fills_after,
            day_closes=day_closes_json,
        )

        # 1) Clean CLI reconciliation infers 500,000 initial equity & 2-lot seeded position and checks account PnL/fees/margin.
        report_ok = reconcile.reconcile(
            self.account_dir,
            self.lab_dir,
            instance_id="inst-seeded",
            run_id="bt-seeded",
            strategy_source=self.repo,
        )
        self.assertTrue(report_ok["ok"], report_ok)
        self.assertEqual(report_ok["metadata"]["initial_equity"], "500000")
        self.assertEqual(report_ok["metadata"]["initial_positions"], 1)
        self.assertGreater(report_ok["summary"]["account"]["days"], 5)
        self.assertTrue(report_ok["summary"]["account"]["ok"])
        self.assertEqual(report_ok["account_diffs"], [])

        # 2) Corrupting near_return/far_return and daily commission is detected cleanly.
        bad_steps = list(steps)
        s_idx = 14
        seq_s, wb_s, dec_s = bad_steps[s_idx]
        corrupted_bar = WireBar()
        corrupted_bar.CopyFrom(wb_s.bars[0])
        corrupted_bar.near_return.CopyFrom(_wdec("0.12345678"))
        corrupted_bar.far_return.CopyFrom(_wdec("-0.12345678"))
        bad_steps[s_idx] = (seq_s, WireBars(sequence=seq_s, bars=[corrupted_bar]), dec_s)

        bad_closes = [dict(c) for c in day_closes_json]
        bad_closes[-1] = {
            **bad_closes[-1],
            "funds": {**bad_closes[-1]["funds"], "commission": {"text": "999.99"}},
        }
        acct_bad = self.root / "trading-bad"
        acct_bad.mkdir()
        shutil.copytree(
            self.account_dir / "strategies" / "packages",
            acct_bad / "strategies" / "packages",
        )
        _write_trading_artifacts(
            acct_bad,
            instance,
            bad_steps,
            recorded_bars,
            live_orders_after,
            live_fills_after,
            day_closes=bad_closes,
        )
        report_bad = reconcile.reconcile(
            acct_bad,
            self.lab_dir,
            instance_id="inst-seeded",
            run_id="bt-seeded",
            strategy_source=self.repo,
        )
        self.assertFalse(report_bad["ok"])
        self.assertIn("near_return", report_bad["bar_diffs"][0]["fields"])
        self.assertIn("far_return", report_bad["bar_diffs"][0]["fields"])
        self.assertFalse(report_bad["summary"]["account"]["ok"])
        self.assertEqual(len(report_bad["account_diffs"]), 1)

        # 3) >1 MiB ReconcileLive request succeeds end-to-end over the Lab Unix socket framing.
        side_enum = {"buy": Side.SIDE_BUY, "sell": Side.SIDE_SELL}
        offset_enum = {
            "open": Offset.OFFSET_OPEN,
            "close": Offset.OFFSET_CLOSE,
            "close_today": Offset.OFFSET_CLOSE_TODAY,
            "close_yesterday": Offset.OFFSET_CLOSE_YESTERDAY,
        }
        base_bars = [bar for _, _, bar in recorded_bars]
        # Pad with extra out-of-window recorded bars so serialized payload exceeds 1.5 MiB.
        padded_bars = list(base_bars)
        pad_template = base_bars[0]
        while len(padded_bars) < 18_000:
            extra = WireBar()
            extra.CopyFrom(pad_template)
            extra.end_ms = 1 + len(padded_bars)
            padded_bars.append(extra)
        origins = {o["command"]["order_id"]: o["strategy"] for o in orders}
        big_req = Request(
            id=7,
            reconcile_live=ReconcileLive(
                instance=instance,
                steps=[ReconcileStep(sequence=seq, input=wb, decision=dec) for seq, wb, dec in steps],
                recorded_bars=padded_bars,
                live_fills=[
                    Trade(id=f["id"], order_id=f["order_id"], strategy_instance=instance.id,
                        target_sequence=origins[f["order_id"]]["target_sequence"], leg=0,
                        trading_day=f["trading_day"],
                        instrument=Instrument(exchange=f["venue"], symbol=f["symbol"]),
                        side=side_enum[f["side"]],
                        offset=offset_enum[f["offset"]],
                        lots=_wdec(f["quantity"]),
                        price=_wdec(f["price"]),
                    )
                    for f in live_fills_after
                ],
                day_accounts=rpc_day_accounts,
                run_id="bt-seeded",
                repository=str(self.repo),
            ),
        )
        payload = big_req.SerializeToString()
        self.assertGreater(len(payload), 1_200_000)

        async def round_trip_socket():
            logger = lab_log.ProcessLog("lab", self.root)
            svc = Service("lab", self.lab_dir, logger)
            sock_path = Path(tempfile.mkdtemp(prefix="ast-rec-")) / "lab.sock"
            server = await asyncio.start_unix_server(
                lambda r, w: lab_main.connection(svc, r, w), path=str(sock_path)
            )
            try:
                reader, writer = await asyncio.open_unix_connection(str(sock_path))
                writer.write(struct.pack("!I", len(payload)) + payload)
                await writer.drain()
                (resp_len,) = struct.unpack("!I", await reader.readexactly(4))
                raw_resp = await reader.readexactly(resp_len)
                writer.close()
                await writer.wait_closed()
                resp = Response()
                resp.ParseFromString(raw_resp)
                return resp
            finally:
                server.close()
                await server.wait_closed()
                shutil.rmtree(sock_path.parent, ignore_errors=True)
                svc.reads.shutdown(wait=True)

        socket_resp = asyncio.run(round_trip_socket())
        self.assertEqual(socket_resp.WhichOneof("result"), "reconcile_live", socket_resp)
        self.assertTrue(socket_resp.reconcile_live.ok, socket_resp.reconcile_live.report)

    def test_daily_warmup_pit_snapshots_enrich_live_bars_and_reconcile_zero_diff(self):
        import datetime
        from asterion.lab_pb2 import BuildWarmup, WarmupInstrument
        from asterion_lab import warmup as lab_warmup
        from warehouse_writer import SCHEMAS

        # Build a separate Warehouse whose daily prices end at DAYS[-2] for pre-open warmup,
        # then advance to `full_version` (adding DAYS[-1] daily prices + post-close 18:00 reports).
        pit_wh_dir = self.root / "lab-pit-wh"
        pit_wh_dir.mkdir()
        rows_pre = []
        from warehouse_fixture import closes, contract_row, daily, FIRST, price_tick, settlement
        all_closes = closes(len(DAYS))
        for i, (day, close) in enumerate(zip(DAYS[:-1], all_closes[:-1])):
            rows_pre.append(daily("SHFE/rb/2026-05", day, close, 1000 if i < 15 else 100))
            rows_pre.append(daily("SHFE/rb/2026-10", day, close + 20, 500 if i < 15 else 2000))
        w_pre = Warehouse(pit_wh_dir).writer()
        w_pre.partitions.clear()
        cal_days = [FIRST + datetime.timedelta(days=n) for n in range((DAYS[-1] - FIRST).days + 1)]
        w_pre.put_rows("calendar/SHFE/2026", "calendar", [
            dict(exchange="SHFE", day=d.isoformat(), open=d in DAYS, previous_trading_day=None) for d in cal_days
        ])
        w_pre.put_rows("contracts/SHFE", "contracts", [contract_row("SHFE/rb/2026-05"), contract_row("SHFE/rb/2026-10")])
        w_pre.put_rows("price_ticks/SHFE", "price_ticks", [price_tick("SHFE/rb/2026-05"), price_tick("SHFE/rb/2026-10")])
        for d in DAYS[:-1]:
            w_pre.put_rows(
                f"settlement/SHFE/{d.isoformat()}",
                "settlement",
                [settlement("SHFE/rb/2026-05", d), settlement("SHFE/rb/2026-10", d)],
            )
        w_pre.add_days("SHFE", "2026-01", [r for r in rows_pre if r["day"] < "2026-02"],
                       [d.isoformat() for d in DAYS[:-1] if d.isoformat() < "2026-02"])
        w_pre.add_days("SHFE", "2026-02", [r for r in rows_pre if r["day"] >= "2026-02"],
                       [d.isoformat() for d in DAYS[:-1] if d.isoformat() >= "2026-02"])
        for idx, d_obj in enumerate(DAYS[:-1]):
            d_str = d_obj.isoformat()
            for table, values in (
                ("warehouse_receipts", dict(warehouse="仓库甲", unit="吨", volume=Decimal(300 + 10 * idx))),
                (
                    "member_positions",
                    dict(member="席位甲", long_position=Decimal(600 + 20 * idx), short_position=Decimal(400 - 5 * idx)),
                ),
                ("inventory", dict(warehouse="总计", unit="吨", total=Decimal(5000 - 50 * idx))),
            ):
                row = dict.fromkeys(SCHEMAS[table])
                row.update(exchange="SHFE", product="rb", day=d_str, observed_ms=1767960000000 + idx, **values)
                w_pre.put_rows(f"{table}/SHFE/{d_str}", table, [row], days=[d_str])
        pit_version = w_pre.commit()

        # Build warmup on `pit_version` (pre-open before DAYS[-1]).
        svc = Service("lab-pit", pit_wh_dir, None)
        try:
            wu_req = BuildWarmup(
                dataset_version=pit_version.identity,
                period=Period.PERIOD_DAY,
                max_bars=len(DAYS) - 1,
                instruments=[
                    WarmupInstrument(
                        contract="SHFE/rb",
                        candidates=[
                            SeriesContract(instrument=_native_symbol("SHFE/rb/2026-05"), delivery_month="2026-05"),
                            SeriesContract(instrument=_native_symbol("SHFE/rb/2026-10"), delivery_month="2026-10"),
                        ],
                    )
                ],
            )
            built_wu = lab_warmup.build_warmup(wu_req, dataset=svc.dataset, data_version=svc.data_version)
        finally:
            svc.reads.shutdown(wait=True)

        # Now add DAYS[-1] daily prices + post-close 18:00 reports to `self.lab_dir` for end-of-day reconciliation.
        writer = Warehouse(self.lab_dir).writer()
        for idx, d_obj in enumerate(DAYS[:-1]):
            d_str = d_obj.isoformat()
            for table, values in (
                ("warehouse_receipts", dict(warehouse="仓库甲", unit="吨", volume=Decimal(300 + 10 * idx))),
                (
                    "member_positions",
                    dict(member="席位甲", long_position=Decimal(600 + 20 * idx), short_position=Decimal(400 - 5 * idx)),
                ),
                ("inventory", dict(warehouse="总计", unit="吨", total=Decimal(5000 - 50 * idx))),
            ):
                row = dict.fromkeys(SCHEMAS[table])
                row.update(exchange="SHFE", product="rb", day=d_str, observed_ms=1767960000000 + idx, **values)
                writer.put_rows(f"{table}/SHFE/{d_str}", table, [row], days=[d_str])
        last_d = DAYS[-1].isoformat()
        for table, values in (
            ("warehouse_receipts", dict(warehouse="仓库甲", unit="吨", volume=Decimal(9999))),
            ("member_positions", dict(member="席位甲", long_position=Decimal(9999), short_position=Decimal(1111))),
            ("inventory", dict(warehouse="总计", unit="吨", total=Decimal(99999))),
        ):
            row = dict.fromkeys(SCHEMAS[table])
            row.update(exchange="SHFE", product="rb", day=last_d, observed_ms=1770000000000, **values)
            writer.put_rows(f"{table}/SHFE/{last_d}", table, [row], days=[last_d])
        full_version = writer.commit()

        self.assertEqual(len(built_wu.pit_snapshots), 1)
        snap = built_wu.pit_snapshots[0]
        self.assertEqual((snap.exchange, snap.product), ("SHFE", "rb"))
        self.assertEqual(snap.receipt_day, DAYS[-2].isoformat())
        self.assertEqual(snap.member_day, DAYS[-2].isoformat())
        self.assertEqual(snap.inventory_day, DAYS[-2].isoformat())
        penult_idx = len(DAYS) - 2
        self.assertEqual(Decimal(snap.receipt_volume.text), Decimal(300 + 10 * penult_idx))
        self.assertEqual(Decimal(snap.member_long.text), Decimal(600 + 20 * penult_idx))
        self.assertEqual(Decimal(snap.member_short.text), Decimal(400 - 5 * penult_idx))
        self.assertEqual(Decimal(snap.inventory_total.text), Decimal(5000 - 50 * penult_idx))

        # Write a daily PIT fundamental strategy into the repository and run reference backtest on `full_version`.
        (self.repo / "strategies/pit_daily.py").write_text(
            "import numpy as np\n"
            "from asterion_strategy import Strategy\n"
            "class PitDaily(Strategy):\n"
            "    params = {'lots': 2}\n"
            "    required_fields = ('receipt_volume', 'member_long', 'member_short', 'inventory_total')\n"
            "    history_limit = 5\n"
            "    def ready(self, ctx):\n"
            "        return all(len(ctx.history(s, 'member_long', 2)) == 2 for s in ctx.symbols)\n"
            "    def on_bar(self, ctx, bar):\n"
            "        ml = ctx.history(bar.symbol, 'member_long', 2)[-1]\n"
            "        ms = ctx.history(bar.symbol, 'member_short', 2)[-1]\n"
            "        rv = ctx.history(bar.symbol, 'receipt_volume', 2)[-1]\n"
            "        if np.isfinite(ml) and np.isfinite(ms) and np.isfinite(rv):\n"
            "            ctx.target(bar.symbol, self.params['lots'] if ml > ms else -self.params['lots'])\n"
        )
        cfg, replayed = self._run_reference_backtest(
            run_id="bt-pit-daily",
            strategy="pit_daily.PitDaily",
            params={"lots": 2},
            dataset_version=full_version.identity,
        )
        instance, steps, recorded_bars, live_orders, live_fills = self._build_matching_live(
            cfg, replayed, instance_id="inst-pit-daily"
        )
        instance.warmup.CopyFrom(built_wu)
        instance.warmup.ClearField("bars")
        instance.warmup.dataset_version = full_version.identity

        # Enrich step bars from `replayed["bars"]` with the exact PIT fields C++ apply_pit_snapshots provides:
        # on DAYS[-1] 15:00, `snap` (DAYS[-2] 18:00) is visible while `full_version`'s DAYS[-1] 18:00 report is NOT!
        enriched_steps = []
        for seq, wb, dec in steps:
            new_wb = WireBars(sequence=wb.sequence)
            for bar in wb.bars:
                nb = new_wb.bars.add()
                nb.CopyFrom(bar)
                bt_bar = replayed["bars"][(bar.end_ms, "SHFE/rb")]
                if bar.trading_day == DAYS[-1].isoformat():
                    nb.receipt_volume.CopyFrom(snap.receipt_volume)
                    nb.member_long.CopyFrom(snap.member_long)
                    nb.member_short.CopyFrom(snap.member_short)
                    nb.inventory_total.CopyFrom(snap.inventory_total)
                else:
                    for field in ("receipt_volume", "member_long", "member_short", "inventory_total"):
                        if bt_bar.get(field) is not None:
                            getattr(nb, field).CopyFrom(_wdec(bt_bar[field]))
            enriched_steps.append((seq, new_wb, dec))

        acct_ok = self.root / "acct-pit-ok"
        acct_ok.mkdir()
        shutil.copytree(self.account_dir / "strategies" / "packages", acct_ok / "strategies" / "packages")
        _write_trading_artifacts(acct_ok, instance, enriched_steps, recorded_bars, live_orders, live_fills,
                                 day_closes=closing_funds(replayed, cfg.deposit))
        report_ok = reconcile.reconcile(
            acct_ok,
            self.lab_dir,
            instance_id="inst-pit-daily",
            run_id="bt-pit-daily",
            strategy_source=self.repo,
        )
        self.assertTrue(report_ok["ok"], report_ok)
        self.assertEqual(report_ok["bar_diffs"], [])
        self.assertEqual(report_ok["decision_diffs"], [])

        # Tampering with live step's PIT member_long is caught when warmup carries pit_snapshots.
        bad_steps = list(enriched_steps)
        last_seq, last_wb, last_dec = bad_steps[-1]
        tampered_wb = WireBars()
        tampered_wb.CopyFrom(last_wb)
        tampered_wb.bars[0].member_long.CopyFrom(_wdec("123456"))
        bad_steps[-1] = (last_seq, tampered_wb, last_dec)
        acct_bad = self.root / "acct-pit-bad"
        acct_bad.mkdir()
        shutil.copytree(self.account_dir / "strategies" / "packages", acct_bad / "strategies" / "packages")
        _write_trading_artifacts(acct_bad, instance, bad_steps, recorded_bars, live_orders, live_fills)
        report_bad = reconcile.reconcile(
            acct_bad,
            self.lab_dir,
            instance_id="inst-pit-daily",
            run_id="bt-pit-daily",
            strategy_source=self.repo,
        )
        self.assertFalse(report_bad["ok"])
        self.assertIn("member_long", report_bad["bar_diffs"][0]["fields"])

    def test_reconcile_rpc_validates_orders_and_statement_json(self):
        from asterion.common_pb2 import Offset, Side
        from asterion.lab_pb2 import ReconcileLive
        from asterion.trading_pb2 import OrderReceipt
        from asterion_lab import reconcile_statement

        # Unspecified side/offset/lots on strategy_orders raises ValueError rather than KeyError.
        bad_req = ReconcileLive(
            strategy_orders=[OrderReceipt(trading_day="2026-01-05", side=Side.SIDE_UNSPECIFIED,
                                          offset=Offset.OFFSET_OPEN, lots=_wdec("1"))]
        )
        with self.assertRaises(ValueError):
            reconcile.reconcile_rpc(self.lab_dir, bad_req)

        # Malformed external settlement statement JSON raises ValueError instead of TypeError/KeyError.
        for payload in (b"[]", b'{"account_id": "a"}', b'{"account_id": "a", "days": [{}]}',
                        b'{"account_id": "a", "days": [{"trading_day": "2026-01-05", "fills": "bad"}]}'):
            with self.assertRaises(ValueError):
                reconcile_statement.compare(
                    payload, "a", {"2026-01-05"}, {}, [], Decimal("0.01"), "2026-01-05", "2026-01-05"
                )


if __name__ == "__main__":
    unittest.main()
