"""Factors: found in the strategy repository, evaluated across symbols.

Run with the bundled interpreter:
python3 -I -B factor_test.py <source> <generated-python> <engine-directory>
"""
import asyncio
from decimal import Decimal
from pathlib import Path
import shutil
import subprocess
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps/services/common/python"))
import tempfile
import time
import unittest

sys.path[:0] = [sys.argv.pop(1), sys.argv.pop(1), sys.argv.pop(1), str(Path(__file__).parent)]
import numpy as np  # noqa: E402
import polars as pl  # noqa: E402
from asterion.lab_pb2 import Request, RunState, TaskKind  # noqa: E402
from asterion_lab import factor, repository  # noqa: E402
from asterion_strategy import check_factor  # noqa: E402
from service_fixture import Service  # noqa: E402
from warehouse_writer import Warehouse  # noqa: E402
from warehouse_fixture import DAYS, warehouse  # noqa: E402

EXAMPLES = Path(__file__).resolve().parents[2] / "research"


async def wait_factor(service, identity: str, timeout: float = 30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        activity = (await service.reply(Request(id=99, get_activity={}))).get_activity
        for task in activity.recent:
            if task.id == identity:
                return task
        await asyncio.sleep(0.05)
    raise AssertionError(f"factor task {identity} did not finish within {timeout}s")


async def run_factor(service, request):
    reply = await service.reply(request)
    if reply.WhichOneof("result") != "start_factor":
        raise AssertionError(f"start_factor failed: {reply}")
    task = await wait_factor(service, request.start_factor.id)
    if task.state != RunState.RUN_STATE_SUCCEEDED:
        raise AssertionError(f"factor task failed: {task}")
    kept = await service.reply(Request(id=98, get_factor_result={"id": request.start_factor.id}))
    if kept.WhichOneof("result") != "get_factor_result":
        raise AssertionError(f"get_factor_result failed: {kept}")
    return kept.get_factor_result


def git(root, *arguments):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=test", "-c", "user.email=test@invalid",
                    *arguments], check=True, capture_output=True)


def frame(values, rates, bars=5):
    """Symbols s1.. whose closes grow by `rates` each bar and whose factor is `values`."""
    rows = []
    for symbol, (value, rate) in enumerate(zip(values, rates), 1):
        for bar in range(bars):
            rows.append(dict(symbol=f"s{symbol}", day=f"2026-01-{bar + 1:02d}", bar=bar,
                             close=100 * (1 + rate) ** bar, value=float(value)))
    return pl.DataFrame(rows)


class Evaluation(unittest.TestCase):
    def test_factor_check_identifies_future_dependent_values(self):
        with self.assertRaisesRegex(ValueError, "changes historical values"):
            check_factor(lambda close: np.roll(close, -1), {"close": [100, 110, 120]}, 3)

    def test_factor_check_identifies_an_insufficient_history_window(self):
        with self.assertRaisesRegex(ValueError, "history window 2 differs"):
            check_factor(lambda close: close / close[0] - 1, {"close": [100, 110, 120]}, 2)

    def test_correlations_distinguish_missing_samples_from_zero_correlation(self):
        few = frame([1, 2], [0.01, 0.02])
        constant = frame([1, 1, 1, 1], [0.01] * 4)
        for rows in (few, constant):
            matrix = factor.factor_correlations([rows, rows])
            self.assertEqual(matrix, [{"days": 0, "samples": 0}] * 4)
        first = frame([1, 2, 3, 4], [0.01] * 4)
        second = frame([2, 4, 1, 3], [0.01] * 4)
        matrix = factor.factor_correlations([first, second])
        self.assertAlmostEqual(matrix[1]["value"], 0.0)
        self.assertEqual((matrix[1]["days"], matrix[1]["samples"]), (5, 20))
        self.assertEqual(matrix[1], matrix[2])

    def test_development_ic_uses_only_closes_before_holdout(self):
        rows = frame([1, 2, 3], [0.01, 0.02, 0.03], bars=6)
        before = factor.evaluate(rows, [1, 2], 2, "2026-01-04")
        changed = rows.with_columns(
            pl.when(pl.col("day") == "2026-01-04").then(200 - pl.col("close"))
            .otherwise(pl.col("close")).alias("close"))
        after = factor.evaluate(changed, [1, 2], 2, "2026-01-04")
        self.assertEqual([row["days"] for row in before["development_horizons"]], [2, 1])
        self.assertEqual(before["development_horizons"], after["development_horizons"])

    def test_friday_night_prices_belong_to_mondays_holdout_for_signals_and_exits(self):
        fri, mon = "2026-01-09", "2026-01-12"
        stamps = [fri + " " + t for t in ("14:45", "14:50", "14:55", "15:00", "21:05", "21:10")]
        stamps.extend([mon + " 09:05", mon + " 09:10"])
        rows = pl.DataFrame([dict(symbol=str(k), day=stamp, trading_day=fri if i < 4 else mon,
                                  bar=i, open=100 + k*i, close=100 + k*i, value=k)
                             for k in (1, 2, 3) for i, stamp in enumerate(stamps)])
        for mode, counts in (("open", (2, 2)), ("close", (3, 3))):
            combined = factor.combine_factors([rows, rows], "equal", 1, return_mode=mode)
            before = factor.evaluate(combined, [1], 2, mon, return_mode=mode)
            changed = combined.with_columns([pl.when(pl.col("trading_day") == mon).then(300 - pl.col(c))
                                             .otherwise(pl.col(c)).alias(c) for c in ("open", "close")])
            after = factor.evaluate(changed, [1], 2, mon, return_mode=mode)
            self.assertEqual((before["development_horizons"][0]["days"], before["holdout_horizons"][0]["days"]), counts)
            self.assertEqual(before["development_horizons"], after["development_horizons"])
            self.assertLess(after["holdout_horizons"][0]["mean"], 0)

    def test_groups_hold_one_bar_and_t_counts_overlapping_horizons_once(self):
        # Every close grows 1% a bar: ten bars return 10.46% in every group.
        closes = frame([1, 2, 3], [0.01, 0.01, 0.01], bars=11)
        for horizons in ([1], [5]):
            result = factor.evaluate(closes, horizons, 2)
            last = [day["groups"] for day in result["days"] if day["groups"]][-1]
            self.assertAlmostEqual(last[0] - 1, 1.01 ** 10 - 1)
        ic = np.array([0.1, 0.3, -0.2, 0.4, 0.0, 0.2])
        one, five = factor.statistics(1, ic), factor.statistics(5, ic)
        self.assertAlmostEqual(one["t"], one["ir"] * 6 ** 0.5)
        self.assertAlmostEqual(five["t"], five["ir"] * (6 / 5) ** 0.5)
        self.assertIsNotNone(one["t_hac"])
        self.assertIsNotNone(five["t_hac"])

    def test_values_that_order_the_returns_have_an_ic_of_one(self):
        result = factor.evaluate(frame([1, 2, 3, 4], [0.01, 0.02, 0.03, 0.04]), [1, 2], 2)
        for horizon, days in ((1, 4), (2, 3)):
            item = next(item for item in result["horizons"] if item["horizon"] == horizon)
            self.assertEqual(item["days"], days)
            self.assertAlmostEqual(item["mean"], 1.0)
            self.assertEqual(item["positive"], 1.0)
            # Every day alike: no deviation, so no ratio.
            self.assertAlmostEqual(item["deviation"], 0.0)
        low, high = result["groups"]
        self.assertAlmostEqual(low["mean_return"], 0.015)
        self.assertAlmostEqual(high["mean_return"], 0.035)
        self.assertEqual((low["turnover"], high["turnover"]), (0.0, 0.0))
        last = result["days"][-1]
        # The last bar has no next one: it keeps the cumulative of the day before.
        self.assertIsNone(last["ic"])
        self.assertEqual(last["groups"], result["days"][-2]["groups"])
        self.assertAlmostEqual(last["groups"][0], 1.015 ** 4)
        self.assertAlmostEqual(last["long_short"], 1.02 ** 4)

    def test_reversed_values_have_an_ic_of_minus_one_and_too_few_symbols_none(self):
        result = factor.evaluate(frame([4, 3, 2, 1], [0.01, 0.02, 0.03, 0.04]), [1], 2)
        self.assertAlmostEqual(result["horizons"][0]["mean"], -1.0)
        few = factor.evaluate(frame([1, 2], [0.01, 0.02]), [1], 2)
        self.assertEqual(few["horizons"][0]["days"], 0)
        self.assertIsNone(few["horizons"][0]["mean"])

    def test_a_member_that_changes_group_is_turnover(self):
        rows = frame([1, 2, 3, 4], [0.01, 0.02, 0.03, 0.04], bars=3)
        # s1 and s4 swap places on the second bar.
        rows = rows.with_columns(pl.when((pl.col("bar") == 1) & (pl.col("symbol") == "s1")).then(5.0)
                                 .when((pl.col("bar") == 1) & (pl.col("symbol") == "s4")).then(0.0)
                                 .otherwise(pl.col("value")).alias("value"))
        result = factor.evaluate(rows, [1], 2)
        # Two group days (the last bar has no return): half of each group is new.
        self.assertEqual([group["turnover"] for group in result["groups"]], [0.5, 0.5])

    def test_group_costs_include_rebalancing_when_the_symbol_pool_shrinks_and_expands(self):
        rows = frame([1, 2, 3, 4], [0.0] * 4, bars=4).with_columns(
            pl.when((pl.col("bar") == 1) & pl.col("symbol").is_in(["s2", "s3"]))
            .then(None).otherwise(pl.col("value")).alias("value")
        )
        result = factor.evaluate(rows, [1], 2, cost_bps=10)
        expected = [0.998, 0.996004, 0.994011992, 0.994011992]
        for day, net in zip(result["days"], expected):
            self.assertEqual(day["long_short"], 1.0)
            self.assertAlmostEqual(day["net_long_short"], net)
        self.assertEqual([group["turnover"] for group in result["groups"]], [0.5, 0.5])

    def test_a_factor_returns_one_value_per_bar(self):
        symbols = {"a": {"day": ["2026-01-01", "2026-01-02"], "close": np.array([1.0, 2.0])}}
        with self.assertRaisesRegex(ValueError, r"gave \(1,\) values for the 2 bars of a"):
            factor.values(lambda close: close[:1], ["close"], {}, symbols)
        with self.assertRaisesRegex(ValueError, "failed on a: ZeroDivisionError"):
            factor.values(lambda close: 1 / 0, ["close"], {}, symbols)

    def test_segments_keep_point_in_time_prices_and_returns_align_by_trading_day(self):
        # Segment 0 sees unadjusted [100, 110]; segment 1 sees [120, 132, 135].
        symbols = {"s": {"day": ["2026-01-01", "2026-01-02", "2026-01-03"],
                         "close": np.array([120.0, 132.0, 135.0]),
                         "segments": [(0, {"close": np.array([100.0, 110.0])}),
                                      (2, {"close": np.array([120.0, 132.0, 135.0])})]}}
        evaluated = factor.values(lambda close: close, ["close"], {}, symbols)
        self.assertEqual(evaluated["value"].to_list(), [100.0, 110.0, 135.0])
        # s2 misses 2026-01-02: its 1-day return on 2026-01-01 is absent rather than taken from 2026-01-03.
        gapped = frame([1, 2, 3], [0.01, 0.02, 0.03], bars=3).filter(
            ~((pl.col("symbol") == "s2") & (pl.col("day") == "2026-01-02")))
        result = factor.evaluate(gapped, [1, 2], 2)
        self.assertEqual(result["horizons"][0]["days"], 0)
        self.assertEqual(result["horizons"][1]["days"], 1)
        self.assertAlmostEqual(result["horizons"][1]["mean"], 1.0)

    def test_columnar_dominant_bars_skip_tuple_materialization_and_segment_copies(self):
        from asterion_lab import backtest, data as lab_data
        from asterion_strategy import scale_invariant
        import asterion_engine

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            warehouse(root)
            cfg = backtest.Config(
                repository="",
                strategy="",
                params={},
                symbols=("SHFE/rb",),
                begin_day=DAYS[0].isoformat(),
                end_day=DAYS[-1].isoformat(),
                deposit=Decimal(1_000_000),
                costs=None,
                slippage_ticks=0,
                max_order_lots=Decimal(10),
                max_gross_lots=Decimal(10),
                max_contract_lots=Decimal(10),
                max_working_orders=10,
            )
            d = lab_data.Data(Warehouse(root), cfg.begin_day, cfg.end_day)
            contracts, series, first = lab_data.prepare(d, cfg)
            # Columnar ContractEntry keeps NumPy columns without materializing Python tuple lists or OI dicts.
            for entry in contracts:
                self.assertTrue(dict.__contains__(entry, "bars_columns"))
                self.assertTrue(dict.__contains__(entry, "oi_column"))
                self.assertFalse(dict.__contains__(entry, "bars"))
                self.assertFalse(dict.__contains__(entry, "open_interest"))
            engine = asterion_engine.Replay(
                lab_data.raw(cfg.deposit),
                contracts,
                series,
                (10 * lab_data.R, 10 * lab_data.R, 10, 10 * lab_data.R),
            )
            seen = [b for b in backtest.observations(engine, {engine.unit(i): s for s, i in first.items()}, contracts) if b]
            self.assertEqual(len(seen), len(DAYS) - 1)
            for entry in contracts:
                self.assertFalse(dict.__contains__(entry, "bars"))
                self.assertFalse(dict.__contains__(entry, "open_interest"))

            # Factor bars with keep_raw_prices=False retain zero _raw_prices or segment snapshots.
            prepared = lab_data.prepare(d, factor.config(d, ("SHFE/rb",)), leading_only=True)
            fast_bars = factor.bars(d, "SHFE/rb", prepared, keep_raw_prices=False)
            self.assertNotIn("_raw_prices", fast_bars)
            self.assertNotIn("segments", fast_bars)
            self.assertGreater(len(fast_bars["roll_steps"]), 1)

            @scale_invariant
            def ret1(close):
                out = np.full(len(close), np.nan)
                out[1:] = close[1:] / close[:-1] - 1.0
                return out

            full_bars = factor.bars(d, "SHFE/rb", prepared, keep_raw_prices=True)
            v_fast = factor.values(ret1, ["close"], {}, {"SHFE/rb": fast_bars})["value"].to_list()
            v_pit = factor.values(lambda close: close, ["close"], {}, {"SHFE/rb": full_bars})["value"].to_list()
            self.assertEqual(len(v_fast), len(DAYS) - 1)
            # Segment 0 (before roll on DAYS[16]) keeps unscaled May closes; final segment has October closes.
            self.assertAlmostEqual(v_pit[0], seen[0][0].close, places=6)
            self.assertAlmostEqual(v_pit[-1], seen[-1][0].close, places=6)

    def test_cross_session_minute_alignment_preserves_daytime_and_cffex_at_1500_with_linear_ic(self):
        # SHFE/rb has 21:00 night bars; SHFE/wr and CFFEX/IF jump directly from 15:00 to next morning.
        rows = []
        specs = [
            ("SHFE/rb", 1.0, 0.01, True, "09:30"),
            ("DCE/i", 2.0, 0.02, True, "09:30"),
            ("SHFE/wr", 3.0, 0.03, False, "09:30"),
            ("CFFEX/IF", 4.0, 0.04, False, "10:00"),
        ]
        for sym, val, rate, has_night, morning in specs:
            stamps = [
                f"2026-01-05 {morning}",
                "2026-01-05 15:00",
                *(["2026-01-05 22:00"] if has_night else []),
                f"2026-01-06 {morning}",
                "2026-01-06 15:00",
                *(["2026-01-06 22:00"] if has_night else []),
                f"2026-01-07 {morning}",
                "2026-01-07 15:00",
            ]
            for idx, stamp in enumerate(stamps):
                px = 100.0 * ((1.0 + rate) ** idx)
                rows.append(
                    dict(
                        symbol=sym,
                        day=stamp,
                        trading_day=(f"2026-01-{int(stamp[8:10]) + 1:02d}"
                                     if stamp.endswith("22:00") else stamp[:10]),
                        bar=idx,
                        open=px,
                        close=px,
                        volume=1000.0,
                        open_interest=5000.0,
                        value=val,
                    )
                )
        df = pl.DataFrame(rows)
        res = factor.evaluate(df, [1], 2, holdout_day="2026-01-06", return_mode="close")
        by_day = {item["day"]: item for item in res["days"]}
        # At 2026-01-05 15:00 all 4 symbols (including SHFE/wr and CFFEX/IF) keep valid 1-bar forward returns!
        self.assertEqual(by_day["2026-01-05 15:00"]["symbols"], 4)
        self.assertAlmostEqual(by_day["2026-01-05 15:00"]["ic"], 1.0, places=6)
        self.assertAlmostEqual(by_day["2026-01-05 15:00"]["linear_ic"], 1.0, places=6)
        self.assertAlmostEqual(res["horizons"][0]["linear_ic_mean"], 1.0, places=6)
        self.assertEqual(res["development_horizons"][0]["days"], 1)

    def test_open_to_open_returns_liquidity_neutralize_vol_adjust_orthogonalize_and_costs(self):
        # Build 4 symbols across 2 sectors (black: SHFE/rb, DCE/i; nonferrous: SHFE/cu, SHFE/al)
        # over 8 days with distinct open vs close trajectories.
        rows = []
        specs = [
            ("SHFE/rb", 1.5, 0.015, 5000.0, 20000.0),
            ("DCE/i", 4.0, 0.03, 5000.0, 20000.0),
            ("SHFE/cu", 10.0, 0.01, 5000.0, 20000.0),
            ("SHFE/al", 14.0, 0.04, 5000.0, 20000.0),
        ]
        for sym, val, rate, vol, oi in specs:
            for bar in range(8):
                day = f"2026-01-{bar + 1:02d}"
                close = 100.0 * ((1.0 + rate) ** bar)
                # Open prices grow at `rate`, so open[t+1] -> open[t+2] is exactly `rate`.
                opening = 99.0 * ((1.0 + rate) ** bar)
                rows.append(dict(symbol=sym, day=day, bar=bar, open=opening, close=close,
                                 volume=vol, open_interest=oi, value=val))
        df = pl.DataFrame(rows)

        # Open-to-open return uses open[t+1] -> open[t+h+1] and excludes exits on/after holdout.
        open_res = factor.evaluate(df, [1], 2, holdout_day="2026-01-06", return_mode="open")
        self.assertEqual(open_res["horizons"][0]["days"], 6)
        self.assertEqual(open_res["development_horizons"][0]["days"], 3)
        self.assertEqual(open_res["holdout_horizons"][0]["days"], 1)
        # Cost-adjusted net long-short strictly trails gross when cost_bps > 0.
        cost_res = factor.evaluate(df, [1], 2, return_mode="open", cost_bps=10.0)
        self.assertLess(cost_res["days"][-1]["net_long_short"], cost_res["days"][-1]["long_short"])

        # Sector neutralization removes the +9 level shift of nonferrous, recovering perfect intra-sector IC = 1.
        raw_res = factor.evaluate(df, [1], 2, return_mode="open")
        sec_df = factor.preprocess_frame(df, neutralize="sector")
        sec_res = factor.evaluate(sec_df, [1], 2, return_mode="open")
        self.assertLess(raw_res["horizons"][0]["mean"], 0.9)
        self.assertAlmostEqual(sec_res["horizons"][0]["mean"], 1.0, places=5)

        # Liquidity filter masks an illiquid symbol's factor values without dropping exit prices.
        illiquid = df.with_columns(
            pl.when(pl.col("symbol") == "SHFE/rb").then(10.0).otherwise(pl.col("volume")).alias("volume")
        )
        filtered = factor.filter_liquidity(illiquid, min_volume=100.0)
        rb_vals = filtered.filter(pl.col("symbol") == "SHFE/rb")["value"].to_list()
        self.assertTrue(all(v is None for v in rb_vals))
        self.assertEqual(filtered.filter(pl.col("symbol") == "SHFE/rb").height, 8)

        # Orthogonalization removes a collinear control factor completely, leaving pure incremental alpha.
        ctrl = df.with_columns(
            pl.when(pl.col("symbol").is_in(["SHFE/cu", "SHFE/al"])).then(10.0).otherwise(0.0).alias("value")
        )
        orth = factor.preprocess_frame(df, controls=[ctrl])
        orth_res = factor.evaluate(orth, [1], 2, return_mode="open")
        self.assertAlmostEqual(orth_res["horizons"][0]["mean"], 1.0, places=5)

        # Volatility adjustment normalizes high-vol vs low-vol forward returns causally.
        vol_rows = []
        for sym, val, scale in (("s1", 1.0, 0.01), ("s2", 2.0, 0.02), ("s3", 3.0, 0.03), ("s4", 4.0, 0.04)):
            price = 100.0
            for bar in range(15):
                day = f"2026-01-{bar + 1:02d}"
                price *= 1.0 + scale * (1.2 if bar % 2 == 0 else -0.6)
                vol_rows.append(dict(symbol=sym, day=day, bar=bar, open=price, close=price,
                                     volume=1000.0, open_interest=5000.0, value=val))
        vol_res = factor.evaluate(pl.DataFrame(vol_rows), [1], 2, return_mode="close", vol_adjust=True)
        self.assertGreater(vol_res["horizons"][0]["days"], 5)

    def test_signal_autocorrelation_half_life_and_intraday_timestamp_split(self):
        import math
        from asterion.common_pb2 import Period

        # Slowly decaying ranks produce 0 < autocorr < 1 and finite half_life = -ln(2)/ln(autocorr).
        rng = np.random.default_rng(7)
        rows = []
        state = {f"s{k}": float(k) for k in range(1, 7)}
        stamps = [
            f"2026-01-{day:02d} {hour:02d}:{minute:02d}"
            for day in range(5, 9)
            for hour, minute in ((9, 5), (9, 10), (9, 15), (9, 20), (9, 25))
        ]
        for idx, stamp in enumerate(stamps):
            for sym in state:
                state[sym] = 0.85 * state[sym] + float(rng.normal(0.0, 0.8))
                rows.append(dict(
                    symbol=sym, day=stamp, trading_day=stamp[:10], bar=idx,
                    open=100.0 + idx * 0.2, close=100.0 + idx * 0.2 + 0.05 * state[sym],
                    volume=500.0, open_interest=1000.0, value=state[sym],
                ))
        res = factor.evaluate(pl.DataFrame(rows), [1, 3], 2, holdout_day="2026-01-07")
        self.assertIsNotNone(res["autocorr"])
        self.assertGreater(res["autocorr"], 0.2)
        self.assertLess(res["autocorr"], 1.0)
        self.assertAlmostEqual(res["half_life"], -math.log(2.0) / math.log(res["autocorr"]), places=10)
        self.assertGreater(res["development_horizons"][0]["days"], 0)
        self.assertGreater(res["holdout_horizons"][0]["days"], 0)
        self.assertEqual(factor.period_minutes(Period.PERIOD_UNSPECIFIED), 0)
        self.assertEqual(factor.period_minutes(Period.PERIOD_DAY), 0)
        self.assertEqual(factor.period_minutes(Period.PERIOD_MINUTES_5), 5)
        with self.assertRaises(ValueError):
            factor.period_minutes(Period.PERIOD_WEEK)


class Repository(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name) / "lab"
        self.directory.mkdir()
        warehouse(self.directory)
        self.repository = Path(self.temporary.name) / "strategies"
        shutil.copytree(EXAMPLES, self.repository)
        (self.repository / "factors/broken.py").write_text("def f(close, window):\n    return close\n")
        git(self.repository, "init", "-q")
        git(self.repository, "add", ".")
        git(self.repository, "commit", "-qm", "examples")

    def tearDown(self):
        self.temporary.cleanup()

    def test_factors_are_listed_with_inputs_and_settings(self):
        listed = repository.list_strategies(str(self.repository))
        entries = {entry.id: entry for entry in listed.factors}
        self.assertEqual(sorted(entries), [
            "fundamentals.inventory_change", "fundamentals.inventory_zscore",
            "fundamentals.member_concentration_divergence",
            "fundamentals.member_net_change", "fundamentals.member_net_ratio",
            "fundamentals.receipt_change", "fundamentals.receipt_to_oi", "fundamentals.receipt_zscore",
            "liquidity.chaikin_money_flow", "liquidity.corwin_schultz_spread", "liquidity.money_flow_index",
            "liquidity.relative_volume", "liquidity.return_per_volume",
            "liquidity.turnover", "liquidity.volume_return_correlation", "liquidity.volume_weighted_return",
            "liquidity.vwap_deviation",
            "positions.interest_change", "positions.oi_price_confirmation",
            "price.blended_momentum", "price.distance_to_high", "price.ewmac", "price.hurst_exponent",
            "price.information_discreteness", "price.intraday_return", "price.mean_reversion_half_life",
            "price.momentum", "price.momentum_strength", "price.overnight_return",
            "price.return_autocorrelation", "price.reversal", "price.skip_momentum", "price.variance_ratio",
            "price.volatility",
            "risk.downside_volatility", "risk.excess_kurtosis", "risk.expected_shortfall",
            "risk.garman_klass_volatility", "risk.maximum_return", "risk.parkinson_volatility", "risk.realized_skewness",
            "risk.rogers_satchell_volatility", "risk.semivariance_balance", "risk.upside_volatility",
            "risk.volatility_ratio", "risk.yang_zhang_volatility",
            "technical.average_true_range", "technical.channel_position", "technical.commodity_channel_index",
            "technical.efficiency_ratio", "technical.log_price_slope", "technical.moving_average_gap",
            "technical.price_zscore", "technical.rsi", "technical.stochastic",
            "term_structure.basis_momentum", "term_structure.carry_to_risk", "term_structure.carry_zscore",
            "term_structure.roll_yield_carry", "term_structure.roll_yield_momentum"])
        momentum = entries["price.momentum"]
        self.assertEqual(list(momentum.inputs), ["close"])
        self.assertEqual([(item.name, item.default.integer) for item in momentum.parameters],
                         [("lookback", 20)])
        carry = entries["term_structure.roll_yield_carry"]
        self.assertEqual(list(carry.inputs), ["roll_yield"])
        self.assertEqual([(item.name, item.default.integer) for item in carry.parameters],
                         [("window", 5)])
        (error,) = listed.errors
        self.assertEqual(error.module, "factors/broken")
        self.assertIn("parameter window is no bar field", error.traceback)

    def test_research_rejects_factor_dependencies_unavailable_to_trading(self):
        (self.repository / "factors/frames.py").write_text(
            "import polars\n\ndef signal(close):\n    return close\n")
        (self.repository / "strategies/frames.py").write_text(
            "from asterion_strategy import Strategy\nfrom factors.frames import signal\n"
            "class UsesFrames(Strategy):\n    def on_bar(self, ctx, bar):\n        pass\n")
        listed = repository.list_strategies(str(self.repository))
        self.assertNotIn("frames.signal", [entry.id for entry in listed.factors])
        self.assertNotIn("frames.UsesFrames", [entry.id for entry in listed.strategies])
        for module in ("frames", "factors/frames"):
            self.assertIn("imports polars", next(error.traceback for error in listed.errors
                                                 if error.module == module))

        class Log:
            def write(self, *args, **kwargs):
                pass

        async def scenario():
            service = Service("lab", self.directory, Log())
            request = Request(id=1)
            run = request.start_factor
            run.id, run.repository, run.factor = "unsupported", str(self.repository), "frames.signal"
            run.symbols.append("SHFE/rb")
            run.first_day, run.last_day = DAYS[0].isoformat(), DAYS[-1].isoformat()
            run.horizons.append(1)
            run.groups = 2
            response = await service.reply(request)
            self.assertIn("imports polars", response.error.message)

        asyncio.run(scenario())

    def test_the_service_evaluates_a_factor_on_what_a_strategy_sees(self):
        class Log:
            def write(self, *args, **kwargs):
                pass

        async def scenario():
            service = Service("lab", self.directory, Log())
            request = Request(id=1)
            run = request.start_factor
            run.id = "momentum-1"
            run.repository, run.factor = str(self.repository), "price.momentum"
            run.params["lookback"].integer = 2
            run.symbols.extend(["SHFE/rb/2026-05", "SHFE/rb/2026-10", "SHFE/rb"])
            run.first_day, run.last_day = DAYS[0].isoformat(), DAYS[-1].isoformat()
            run.horizons.extend([1, 3])
            run.groups = 3
            result = await run_factor(service, request)
            self.assertEqual(list(result.symbols), list(run.symbols))
            self.assertEqual([item.horizon for item in result.horizons], [1, 3])
            self.assertEqual(len(result.days), len(DAYS))
            # The series begins a day later, when the open interest names its month;
            # from its third bar on every symbol has a value.
            self.assertEqual([day.symbols for day in result.days[:4]], [0, 0, 2, 3])
            self.assertGreater(result.horizons[0].days, 0)
            self.assertEqual(len(result.groups), 3)
            self.assertEqual(len(result.days[-1].groups), 3)
            self.assertIn("used", (await service.reply(request)).error.message)
            run.id = "momentum-2"
            run.params["lookback"].integer = 0
            started = await service.reply(request)
            self.assertEqual(started.WhichOneof("result"), "start_factor", started)
            failed = await wait_factor(service, "momentum-2")
            self.assertEqual(failed.state, RunState.RUN_STATE_FAILED)
            self.assertIn("lookback is at least one bar", failed.error)
            self.assertEqual(list((self.directory / "sources").glob("factor-momentum-2-*")), [])
            # The result keeps the code it evaluated; a later edit is a later evaluation's.
            module = self.repository / "factors" / "price.py"
            evaluated = module.read_text()
            module.write_text(evaluated + "\n# edited\n")
            # Factor evaluation places no orders and needs no price_ticks coverage.
            writer = Warehouse(self.directory).writer()
            writer.put_rows("price_ticks/SHFE", "price_ticks", [])
            writer.commit()
            run.id = "momentum-3"
            run.params.clear()
            run.symbols[:] = ["SHFE"]
            exchange = await run_factor(service, request)
            kept = (await service.reply(Request(id=2, get_factor_result={"id": "momentum-1"})))
            self.assertEqual(kept.get_factor_result.code, evaluated)
            self.assertEqual(kept.get_factor_result.evaluation.factor, "price.momentum")
            self.assertEqual(kept.get_factor_result, result)
            self.assertTrue(exchange.code.endswith("# edited\n"))
            listed = (await service.reply(Request(id=3, list_factor_results={}))).list_factor_results
            self.assertEqual([item.id for item in listed.results], ["momentum-3", "momentum-1"])
            self.assertFalse(listed.results[0].days)
            self.assertEqual(len(listed.results[1].groups), 3)
            self.assertEqual(list(exchange.symbols), ["SHFE/rb"])
            self.assertFalse(exchange.skipped)
            self.assertEqual(exchange.pinned.dataset_version,
                             Warehouse(self.directory).current().identity)

        asyncio.run(scenario())

    def test_expired_product_keeps_its_earlier_samples_and_missing_settlement_does_not_pick_the_runner_up(self):
        from asterion_lab.data import Data
        from warehouse_fixture import contract_row, daily

        near, far = "SHFE/old/2026-05", "SHFE/old/2026-10"
        ghost = "SHFE/empty/2026-05"
        begin, end = DAYS[0].isoformat(), DAYS[7].isoformat()
        expiry = DAYS[5].isoformat()
        writer = Warehouse(self.directory).writer()
        writer.put_rows("contracts/SHFE", "contracts", [
            {**contract_row(c), "delist_date": expiry} for c in (near, far, ghost)])
        rows = []
        for i, day in enumerate(DAYS[:8]):
            if i <= 5:
                rows.extend([daily(near, day, 100, 800), daily(far, day, 200, 300)])
                if i == 3:
                    rows[-2]["settlement"] = None
        writer.add_days("SHFE", "2026-01", rows, [d.isoformat() for d in DAYS[:8]])
        version = writer.commit().identity
        data = Data(Warehouse(self.directory), begin, end, version=version)
        chosen, excluded = factor.symbols_of(data, ["SHFE"])
        self.assertIn("SHFE/old", chosen)
        self.assertIn("SHFE/empty", dict(excluded))
        self.assertIn(f"delisted on {expiry}", dict(excluded)["SHFE/old"])
        self.assertIn(DAYS[3].isoformat(), dict(excluded)["SHFE/old"])
        prices = chosen["SHFE/old"]
        self.assertIn(DAYS[1].isoformat(), prices["day"])
        self.assertNotIn(DAYS[3].isoformat(), prices["day"])
        self.assertEqual(prices["day"][-1], expiry)

    def test_roll_open_gap_changes_signal_prices_but_adds_no_return_to_a_flat_held_contract(self):
        from asterion_lab.data import Data
        from warehouse_fixture import daily

        near, far = "SHFE/rb/2026-05", "SHFE/rb/2026-10"
        writer = Warehouse(self.directory).writer()
        rows = []
        for i, day in enumerate(DAYS[:6]):
            rows.extend([daily(near, day, 100, 800 if i < 2 else 100),
                         daily(far, day, 200 if i < 3 else 500, 400)])
        writer.add_days("SHFE", "2026-01", rows, [d.isoformat() for d in DAYS[:6]])
        version = writer.commit().identity
        data = Data(Warehouse(self.directory), DAYS[0].isoformat(), DAYS[5].isoformat(), version=version)
        columns = factor.bars(data, "SHFE/rb")
        np.testing.assert_array_equal(columns["close"], [200, 200, 500, 500, 500])
        samples = factor.values(lambda close: close, ["close"], {}, {"SHFE/rb": columns})
        np.testing.assert_array_equal(samples["value"], [100, 100, 500, 500, 500])
        result = factor._attach_forward_returns(samples, [1], "open",
                                                 {d: i for i, d in enumerate(columns["day"])}, False)
        self.assertEqual(result["ahead1"].drop_nulls().to_list(), [0.0] * 3)

    def test_exchange_panel_reads_parquet_tables_once_and_prepares_each_product_once(self):
        from unittest.mock import patch
        from asterion_lab.data import Data
        from warehouse_fixture import closes, contract_row, daily

        products = [f"p{i:02d}" for i in range(20)]
        writer = Warehouse(self.directory).writer()
        contracts = []
        jan, feb = [], []
        for idx, product in enumerate(products):
            m1, m2 = f"SHFE/{product}/2026-05", f"SHFE/{product}/2026-10"
            contracts.extend([contract_row(m1), contract_row(m2)])
            for day_i, (day, base) in enumerate(zip(DAYS, closes(len(DAYS)))):
                price = base + idx * 10
                target = jan if day.isoformat() < "2026-02" else feb
                target.append(daily(m1, day, price, 1000 if day_i < 15 else 100))
                target.append(daily(m2, day, price + 20, 500 if day_i < 15 else 2000))
        # A single-month product is skipped without failing the exchange panel.
        contracts.append(contract_row("SHFE/solo/2026-05"))
        for day, base in zip(DAYS, closes(len(DAYS))):
            (jan if day.isoformat() < "2026-02" else feb).append(
                daily("SHFE/solo/2026-05", day, base, 300))
        writer.put_rows("contracts/SHFE", "contracts", contracts)
        writer.add_days("SHFE", "2026-01", jan,
                        [day.isoformat() for day in DAYS if day.isoformat() < "2026-02"])
        writer.add_days("SHFE", "2026-02", feb,
                        [day.isoformat() for day in DAYS if day.isoformat() >= "2026-02"])
        version = writer.commit().identity

        store = Warehouse(self.directory)
        queries, real_query = [], store.query
        def count_query(*args, **kwargs):
            queries.append(args[2])
            return real_query(*args, **kwargs)
        prepares, real_prepare = [], factor.prepare
        def count_prepare(*args, **kwargs):
            prepares.append(args[1].symbols)
            return real_prepare(*args, **kwargs)
        with patch.object(store, "query", count_query), patch.object(factor, "prepare", count_prepare):
            data = Data(store, DAYS[0].isoformat(), DAYS[-1].isoformat(), version=version)
            panel, skipped = factor.symbols_of(data, ["SHFE"])
        self.assertEqual(len(panel), 20)
        self.assertEqual([item[0] for item in skipped], ["SHFE/solo"])
        # Calendar once, daily once, contract lives once, contract units once.
        self.assertLessEqual(len(queries), 4, queries)
        # 20 valid products + 1 skipped product, each prepared once instead of twice.
        self.assertEqual(len(prepares), 21)
        # Explicit multi-symbol pools skip unbuildable products the same way exchange panels do.
        pool_chosen, pool_skipped = factor.symbols_of(
            data, ["SHFE/p00", "SHFE/p01", "SHFE/solo"]
        )
        self.assertEqual(tuple(pool_chosen), ("SHFE/p00", "SHFE/p01"))
        self.assertEqual([item[0] for item in pool_skipped], ["SHFE/solo"])
        # A single explicit unbuildable symbol still surfaces its error directly.
        with self.assertRaisesRegex(ValueError, "at least two month contracts"):
            factor.symbols_of(data, ["SHFE/solo"])
        # Duplicates in explicit or mixed pools are rejected before preparing.
        with self.assertRaisesRegex(ValueError, "given twice"):
            factor.symbols_of(data, ["SHFE/p00", "SHFE/p00"])
        with self.assertRaisesRegex(ValueError, "given twice"):
            factor.symbols_of(data, ["SHFE", "SHFE/p00"])
        function, inputs, defaults = repository.factor(self.repository, "price.momentum")
        evaluated = factor.evaluate(
            factor.values(function, inputs, {"lookback": 3}, panel), [1, 3], 4)
        self.assertGreater(evaluated["horizons"][0]["days"], 20)

    def test_multi_factor_correlation_combination_standardization_and_holdout(self):
        from asterion.lab_pb2 import Request

        class Log:
            def write(self, *args, **kwargs):
                pass

        products = [f"q{i:02d}" for i in range(6)]
        writer = Warehouse(self.directory).writer()
        contracts, jan, feb = [], [], []
        from warehouse_fixture import closes, contract_row, daily
        for idx, product in enumerate(products):
            m1, m2 = f"SHFE/{product}/2026-05", f"SHFE/{product}/2026-10"
            contracts.extend([contract_row(m1), contract_row(m2)])
            for day_i, (day, base) in enumerate(zip(DAYS, closes(len(DAYS)))):
                price = base + idx * (15 + day_i)
                target = jan if day.isoformat() < "2026-02" else feb
                target.append(daily(m1, day, price, 1000 + idx * 50 + day_i * 10 if day_i < 15 else 100))
                target.append(daily(m2, day, price + 20, 500 if day_i < 15 else 2000 + idx * 60 + day_i * 10))
        writer.put_rows("contracts/SHFE", "contracts", contracts)
        writer.add_days("SHFE", "2026-01", jan,
                        [day.isoformat() for day in DAYS if day.isoformat() < "2026-02"])
        writer.add_days("SHFE", "2026-02", feb,
                        [day.isoformat() for day in DAYS if day.isoformat() >= "2026-02"])
        writer.commit()

        async def scenario():
            service = Service("lab", self.directory, Log())
            req = Request(id=1)
            ev = req.start_factor
            ev.id = "multi-ic-holdout"
            ev.repository = str(self.repository)
            ev.factor = "price.momentum"
            ev.params["lookback"].integer = 3
            ev.extra_factors.add(factor="price.reversal")
            ev.extra_factors.add(factor="positions.interest_change")
            ev.combination = "ic_weighted"
            ev.standardize = "rank"
            ev.holdout_day = DAYS[18].isoformat()
            ev.symbols.extend([f"SHFE/{p}" for p in products])
            ev.first_day, ev.last_day = DAYS[0].isoformat(), DAYS[-1].isoformat()
            ev.horizons.extend([1, 3])
            ev.groups = 3
            res = await run_factor(service, req)
            self.assertEqual(list(res.factor_names),
                             ["price.momentum", "price.reversal", "positions.interest_change"])
            self.assertEqual(len(res.correlations), 9)
            self.assertAlmostEqual(res.correlations[0].value, 1.0)
            self.assertAlmostEqual(res.correlations[4].value, 1.0)
            self.assertAlmostEqual(res.correlations[8].value, 1.0)
            # momentum and reversal (-momentum) have -1 rank correlation
            self.assertAlmostEqual(res.correlations[1].value, -1.0, places=5)
            self.assertEqual(len(res.development_horizons), 2)
            self.assertEqual(len(res.holdout_horizons), 2)
            self.assertGreater(res.development_horizons[0].days, 0)
            self.assertGreater(res.holdout_horizons[0].days, 0)
            self.assertIn("def interest_change", res.code)
            listed = (await service.reply(Request(id=2, list_factor_results={}))).list_factor_results
            summary = next(item for item in listed.results if item.id == "multi-ic-holdout")
            self.assertFalse(summary.days)
            self.assertFalse(summary.correlations)
            self.assertEqual(len(summary.groups), 3)
            self.assertEqual(len(summary.holdout_horizons), 2)
            self.assertEqual(list(summary.factor_names),
                             ["price.momentum", "price.reversal", "positions.interest_change"])

        asyncio.run(scenario())

    def test_term_structure_roll_yield_factors_evaluate_across_dominant_series(self):
        class Log:
            def write(self, *args, **kwargs):
                pass

        # 4 products with distinct backwardation/contango slopes that predict forward returns.
        writer = Warehouse(self.directory).writer()
        contracts, jan, feb = [], [], []
        from warehouse_fixture import contract_row, daily
        specs = [
            ("c0", 1.04, 0.008),   # strong backwardation -> rises fastest
            ("c1", 1.01, 0.004),   # mild backwardation
            ("c2", 0.99, -0.002),  # mild contango
            ("c3", 0.96, -0.006),  # strong contango -> falls fastest
        ]
        for product, near_far_ratio, daily_drift in specs:
            m1, m2, m3 = (
                f"SHFE/{product}/2026-05",
                f"SHFE/{product}/2026-10",
                f"SHFE/{product}/2027-01",
            )
            contracts.extend([contract_row(m1), contract_row(m2), contract_row(m3)])
            for day_i, day in enumerate(DAYS):
                near = Decimal(f"{3000 * ((1 + daily_drift) ** day_i):.2f}")
                mid = Decimal(f"{float(near) / near_far_ratio:.2f}")
                far = Decimal(f"{float(mid) / near_far_ratio:.2f}")
                target = jan if day.isoformat() < "2026-02" else feb
                target.append(daily(m1, day, near, 5000 if day_i < 15 else 200))
                target.append(daily(m2, day, mid, 2000 if day_i < 15 else 6000))
                target.append(daily(m3, day, far, 500 if day_i < 15 else 1500))
        writer.put_rows("contracts/SHFE", "contracts", contracts)
        writer.add_days("SHFE", "2026-01", jan,
                        [day.isoformat() for day in DAYS if day.isoformat() < "2026-02"])
        writer.add_days("SHFE", "2026-02", feb,
                        [day.isoformat() for day in DAYS if day.isoformat() >= "2026-02"])
        writer.commit()

        async def scenario():
            service = Service("lab", self.directory, Log())
            req = Request(id=1)
            ev = req.start_factor
            ev.id = "carry-1"
            ev.repository = str(self.repository)
            ev.factor = "term_structure.roll_yield_carry"
            ev.params["window"].integer = 3
            ev.symbols.extend([f"SHFE/{p}" for p, _, _ in specs])
            ev.first_day, ev.last_day = DAYS[0].isoformat(), DAYS[-1].isoformat()
            ev.horizons.extend([1, 3])
            ev.groups = 2
            res = await run_factor(service, req)
            self.assertGreater(res.horizons[0].days, 10)
            # Higher backwardation (roll_yield) matches higher forward drift -> positive IC = 1.0.
            self.assertAlmostEqual(res.horizons[0].mean, 1.0, places=5)
            # Top carry group outperforms bottom carry group.
            self.assertGreater(res.groups[1].mean_return, res.groups[0].mean_return)

        asyncio.run(scenario())

    def test_ic_weighted_combine_normalizes_missing_factor_weights(self):
        import polars as pl
        from asterion_lab import factor as factor_mod

        rows = []
        # 5 days x 4 symbols: f1 predicts forward close perfectly (+1), f2 is inverse (-1) on sym D only.
        for day_i in range(5):
            day = f"2026-01-{day_i + 1:02d}"
            for s_idx, sym in enumerate(("A", "B", "C", "D")):
                close = 100.0 * ((1.0 + 0.01 * (s_idx + 1)) ** day_i)
                rows.append((sym, day, day_i, close, float(s_idx + 1), None if sym == "D" else float(s_idx + 1)))
        f1 = pl.DataFrame(
            [(r[0], r[1], r[2], r[3], r[4]) for r in rows],
            schema=["symbol", "day", "bar", "close", "value"],
            orient="row",
        )
        f2 = pl.DataFrame(
            [(r[0], r[1], r[2], r[3], r[5]) for r in rows],
            schema=["symbol", "day", "bar", "close", "value"],
            orient="row",
        )
        combined = factor_mod.combine_factors([f1, f2], "ic_weighted", horizon=1)
        last_day = combined.filter(pl.col("day") == "2026-01-05").sort("symbol")
        values = dict(zip(last_day["symbol"].to_list(), last_day["value"].to_list()))
        # Symbol D is missing f2; after dividing by den = |w1|, its score equals the full z-score of f1(D)
        # (1.5 / sqrt(5/3) ≈ 1.1619) instead of being halved to ~0.5809.
        expected_d = 1.5 / ((5.0 / 3.0) ** 0.5)
        self.assertAlmostEqual(values["D"], expected_d, places=5)
        # Symbol A has both f1 (-expected_d) and f2 (-1.0 over [1, 2, 3]), averaged equally.
        self.assertAlmostEqual(values["A"], 0.5 * (-expected_d - 1.0), places=5)

    def test_evaluation_rejects_lookahead_factor_automatically(self):
        (self.repository / "factors/leaky.py").write_text(
            "import numpy as np\n\ndef future_close(close):\n    return np.roll(close, -1)\n"
        )

        class Log:
            def write(self, *args, **kwargs):
                pass

        async def scenario():
            service = Service("lab", self.directory, Log())
            req = Request(id=1)
            ev = req.start_factor
            ev.id = "leaky-1"
            ev.repository, ev.factor = str(self.repository), "leaky.future_close"
            ev.symbols.append("SHFE/rb")
            ev.first_day, ev.last_day = DAYS[0].isoformat(), DAYS[-1].isoformat()
            ev.horizons.append(1)
            ev.groups = 2
            reply = await service.reply(req)
            self.assertEqual(reply.WhichOneof("result"), "start_factor", reply)
            failed = await wait_factor(service, "leaky-1")
            self.assertEqual(failed.state, RunState.RUN_STATE_FAILED)
            self.assertIn("failed causality check", failed.error)

        asyncio.run(scenario())

    def test_service_runs_realistic_factor_hygiene_and_orthogonalization(self):
        class Log:
            def write(self, *args, **kwargs):
                pass

        products = ["rb", "hc", "cu", "al"]
        writer = Warehouse(self.directory).writer()
        contracts, jan, feb = [], [], []
        from warehouse_fixture import closes, contract_row, daily
        for idx, product in enumerate(products):
            m1, m2 = f"SHFE/{product}/2026-05", f"SHFE/{product}/2026-10"
            contracts.extend([contract_row(m1), contract_row(m2)])
            for day_i, (day, base) in enumerate(zip(DAYS, closes(len(DAYS)))):
                price = base + idx * (12 + day_i)
                target = jan if day.isoformat() < "2026-02" else feb
                target.append(daily(m1, day, price, 1000 + idx * 50 if day_i < 15 else 100))
                target.append(daily(m2, day, price + 15, 500 if day_i < 15 else 2000 + idx * 50))
        writer.put_rows("contracts/SHFE", "contracts", contracts)
        writer.add_days("SHFE", "2026-01", jan,
                        [day.isoformat() for day in DAYS if day.isoformat() < "2026-02"])
        writer.add_days("SHFE", "2026-02", feb,
                        [day.isoformat() for day in DAYS if day.isoformat() >= "2026-02"])
        writer.commit()

        async def scenario():
            service = Service("lab", self.directory, Log())
            req = Request(id=1)
            ev = req.start_factor
            ev.id = "hygiene-1"
            ev.repository = str(self.repository)
            ev.factor = "price.momentum"
            ev.params["lookback"].integer = 3
            ev.return_mode = "open"
            ev.winsorize = True
            ev.neutralize = "sector"
            ev.vol_adjust = True
            ev.min_volume = 1.0
            ev.min_open_interest = 100.0
            ev.cost_bps = 5.0
            ev.orthogonalize_against.add(factor="positions.interest_change")
            ev.symbols.extend([f"SHFE/{p}" for p in products])
            ev.first_day, ev.last_day = DAYS[0].isoformat(), DAYS[-1].isoformat()
            ev.horizons.extend([1, 3])
            ev.groups = 2
            res = await run_factor(service, req)
            self.assertEqual(res.evaluation.return_mode, "open")
            self.assertTrue(res.evaluation.winsorize)
            self.assertEqual(res.evaluation.neutralize, "sector")
            self.assertTrue(any(day.HasField("net_long_short") for day in res.days))

        asyncio.run(scenario())

    def test_basis_momentum_and_pit_fundamental_factors_evaluate_without_same_day_lookahead(self):
        class Log:
            def write(self, *args, **kwargs):
                pass

        writer = Warehouse(self.directory).writer()
        contracts, jan, feb = [], [], []
        from warehouse_fixture import contract_row, daily
        # 4 products with distinct near vs far momentum AND distinct PIT member net positioning.
        specs = [
            ("b0", 0.012, 0.004, 8000, 2000),  # strong near>far basis-momentum, net long
            ("b1", 0.008, 0.003, 6000, 4000),
            ("b2", 0.002, 0.001, 4000, 6000),
            ("b3", -0.004, -0.002, 2000, 8000),  # negative basis-momentum, net short
        ]
        for product, near_drift, far_drift, m_long, m_short in specs:
            m1, m2, m3 = (
                f"SHFE/{product}/2026-05",
                f"SHFE/{product}/2026-10",
                f"SHFE/{product}/2027-01",
            )
            contracts.extend([contract_row(m1), contract_row(m2), contract_row(m3)])
            for day_i, day in enumerate(DAYS):
                near = Decimal(f"{3000 * ((1 + near_drift) ** day_i):.2f}")
                mid = Decimal(f"{2950 * ((1 + far_drift) ** day_i):.2f}")
                far = Decimal(f"{2900 * ((1 + far_drift) ** day_i):.2f}")
                target = jan if day.isoformat() < "2026-02" else feb
                target.append(daily(m1, day, near, 5000 if day_i < 15 else 200))
                target.append(daily(m2, day, mid, 2000 if day_i < 15 else 6000))
                target.append(daily(m3, day, far, 500 if day_i < 15 else 1500))
        writer.put_rows("contracts/SHFE", "contracts", contracts)
        writer.add_days("SHFE", "2026-01", jan,
                        [day.isoformat() for day in DAYS if day.isoformat() < "2026-02"])
        writer.add_days("SHFE", "2026-02", feb,
                        [day.isoformat() for day in DAYS if day.isoformat() >= "2026-02"])
        # Write post-close member_positions, warehouse_receipts (with summary row to verify no double-count),
        # and weekly inventory.
        for day_i, day in enumerate(DAYS):
            d_iso = day.isoformat()
            member_rows = []
            receipt_rows = []
            for product, _, _, m_long, m_short in specs:
                member_rows.append(dict(
                    exchange="SHFE", product=product, contract=None, day=d_iso, member="中信期货",
                    volume=Decimal(1000), volume_change=Decimal(0),
                    long_position=Decimal(m_long), long_change=Decimal(0),
                    short_position=Decimal(m_short), short_change=Decimal(0),
                    published_ms=None, observed_ms=1,
                ))
                receipt_rows.append(dict(
                    exchange="SHFE", product=product, day=d_iso, warehouse="一号库",
                    warehouse_id="W1", warehouse_type="仓库", area="上海", crop_year=None,
                    grade=None, brand=None, origin=None, unit="吨", converted=None,
                    previous_volume=Decimal(1000), volume=Decimal(1000 + day_i * 10),
                    volume_change=Decimal(10), forecast_volume=None, premium=None,
                    published_ms=None, observed_ms=1,
                ))
                receipt_rows.append(dict(
                    exchange="SHFE", product=product, day=d_iso, warehouse="合计",
                    warehouse_id=None, warehouse_type=None, area=None, crop_year=None,
                    grade=None, brand=None, origin=None, unit="吨", converted=None,
                    previous_volume=Decimal(1000), volume=Decimal(1000 + day_i * 10),
                    volume_change=Decimal(10), forecast_volume=None, premium=None,
                    published_ms=None, observed_ms=1,
                ))
            writer.put_rows(f"member_positions/SHFE/{d_iso}", "member_positions", member_rows)
            writer.put_rows(f"warehouse_receipts/SHFE/{d_iso}", "warehouse_receipts", receipt_rows)
            if day_i % 5 == 0:
                inv_rows = [dict(
                    exchange="SHFE", product=product, day=d_iso, area="上海", warehouse="一号库",
                    warehouse_type="仓库", grade=None, unit="吨",
                    previous_total=Decimal(5000), previous_receipts=Decimal(1000),
                    total=Decimal(5000 + day_i * 50), receipts=Decimal(1000),
                    total_change=Decimal(50), receipts_change=Decimal(0),
                    previous_capacity=None, capacity=None, capacity_change=None,
                    published_ms=None, observed_ms=1,
                ) for product, *_ in specs]
                writer.put_rows(f"inventory/SHFE/{d_iso}", "inventory", inv_rows)
        writer.commit()

        async def scenario():
            service = Service("lab", self.directory, Log())
            # 1. Basis-Momentum evaluates cleanly over same-contract near/far returns.
            req = Request(id=1)
            ev = req.start_factor
            ev.id = "bm-1"
            ev.repository = str(self.repository)
            ev.factor = "term_structure.basis_momentum"
            ev.params["window"].integer = 3
            ev.symbols.extend([f"SHFE/{p}" for p, *_ in specs])
            ev.first_day, ev.last_day = DAYS[0].isoformat(), DAYS[-1].isoformat()
            ev.horizons.append(1)
            ev.groups = 2
            res1 = await run_factor(service, req)
            self.assertGreater(res1.horizons[0].days, 10)
            self.assertGreater(res1.horizons[0].mean, 0.5)

            # 2. Member net ratio evaluates cleanly using PIT post-close member positions.
            req2 = Request(id=2)
            ev2 = req2.start_factor
            ev2.id = "mem-1"
            ev2.repository = str(self.repository)
            ev2.factor = "fundamentals.member_net_ratio"
            ev2.params["window"].integer = 2
            ev2.symbols.extend([f"SHFE/{p}" for p, *_ in specs])
            ev2.first_day, ev2.last_day = DAYS[0].isoformat(), DAYS[-1].isoformat()
            ev2.horizons.append(1)
            ev2.groups = 2
            res2 = await run_factor(service, req2)
            self.assertAlmostEqual(res2.horizons[0].mean, 1.0, places=5)

        asyncio.run(scenario())

    def test_minute_factor_evaluation_through_service(self):
        import datetime
        from asterion.common_pb2 import Period
        from asterion_lab import chart
        from warehouse_fixture import contract_row, daily, price_tick, settlement

        class Log:
            def write(self, *args, **kwargs):
                pass

        # Seed 3 contracts with 5-minute bars across 2 days so cross-sectional minute IC is computable.
        products = [("rb", 3000, 1), ("cu", 70000, 3), ("al", 20000, 2)]
        contracts = [f"SHFE/{p}/2026-05" for p, _, _ in products]
        writer = Warehouse(self.directory).writer()
        writer.put_rows("contracts/SHFE", "contracts", [contract_row(c) for c in contracts])
        writer.put_rows("price_ticks/SHFE", "price_ticks", [price_tick(c) for c in contracts])
        daily_rows = []
        for day in DAYS[:4]:
            d_iso = day.isoformat()
            writer.put_rows(f"settlement/SHFE/{d_iso}", "settlement", [settlement(c, day) for c in contracts])
            for p, base, _ in products:
                daily_rows.append(daily(f"SHFE/{p}/2026-05", day, base, 5000))
            start = int(datetime.datetime.combine(day, datetime.time(9), chart.BEIJING).timestamp()) * 1000
            for p, base, slope in products:
                c = f"SHFE/{p}/2026-05"
                writer.put_rows(
                    f"minutes/SHFE/{d_iso}/{p}/2026-05",
                    "minutes",
                    [
                        dict(
                            exchange="SHFE", product=p, contract=c, day=d_iso,
                            start_ms=start + m * 60_000, partial=(p == "rb" and m == 14 and day == DAYS[0]),
                            open=Decimal(base + slope * m), high=Decimal(base + slope * m + slope + 2),
                            low=Decimal(base + slope * m - 2), close=Decimal(base + slope * m + slope),
                            volume=Decimal(100), average_price=None, open_interest=Decimal(5000),
                        )
                        for m in range(40)
                    ],
                    days=[d_iso],
                )
        writer.add_days("SHFE", "2026-01", daily_rows, [d.isoformat() for d in DAYS[:4]])
        version = writer.commit().identity

        from asterion_lab.data import Data

        store = Data(Warehouse(self.directory), DAYS[0].isoformat(), DAYS[2].isoformat(), version=version)
        sample, _ = factor.symbols_of(store, [contracts[0]], minutes=5)
        frame = factor.values(lambda close: close, ["close"], {}, sample)
        days = frame["day"].to_list()
        labeled = factor._attach_forward_returns(frame, [1], "close", {day: i for i, day in enumerate(days)}, True)
        returns = dict(labeled.select("day", "ahead1").iter_rows())
        self.assertIsNone(returns[f"{DAYS[0]} 09:10"])
        self.assertGreater(returns[f"{DAYS[0]} 09:20"], 0)

        async def scenario():
            service = Service("lab", self.directory, Log())
            req = Request(id=1)
            ev = req.start_factor
            ev.id = "min-5m-1"
            ev.repository = str(self.repository)
            ev.factor = "price.momentum"
            ev.params["lookback"].integer = 2
            ev.symbols.extend(contracts)
            ev.first_day, ev.last_day = DAYS[0].isoformat(), DAYS[2].isoformat()
            ev.period = Period.PERIOD_MINUTES_5
            ev.horizons.extend([1, 2])
            ev.groups = 2
            res = await run_factor(service, req)
            self.assertGreater(res.horizons[0].days, 10)
            self.assertTrue(any(" " in d.trading_day for d in res.days))
            self.assertTrue(res.HasField("autocorr"))
            self.assertIn("missing or incomplete 5m bars", next(row.reason for row in res.skipped if row.symbol == contracts[0]))

        asyncio.run(scenario())

    def test_factor_batch_runs_in_parallel_and_can_be_cancelled(self):
        (self.repository / "factors/slow.py").write_text(
            "import time\nimport numpy as np\n\n"
            "def nap(close):\n"
            "    if len(close) <= 280:\n"
            "        return np.zeros(len(close))\n"
            "    time.sleep(10)\n"
            "    return np.zeros(len(close))\n"
        )

        class Log:
            def write(self, *args, **kwargs):
                pass

        async def scenario():
            service = Service("lab", self.directory, Log())
            # 1. Batch evaluates multiple factors under one pinned dataset version.
            batch_req = Request(id=1)
            batch = batch_req.start_factor_batch
            batch.id = "batch-ok"
            batch.processes = 2
            for idx, name in enumerate(("price.momentum", "price.reversal"), 1):
                ev = batch.evaluations.add()
                ev.id = f"b-{idx}"
                ev.repository, ev.factor = str(self.repository), name
                ev.params["lookback"].integer = 2
                ev.symbols.extend(["SHFE/rb/2026-05", "SHFE/rb/2026-10", "SHFE/rb"])
                ev.first_day, ev.last_day = DAYS[0].isoformat(), DAYS[-1].isoformat()
                ev.horizons.append(1)
                ev.groups = 2
            started = await service.reply(batch_req)
            self.assertEqual(started.WhichOneof("result"), "start_factor_batch", started)
            done = await wait_factor(service, "batch-ok")
            self.assertEqual(done.kind, TaskKind.TASK_KIND_FACTOR_BATCH)
            self.assertEqual(done.state, RunState.RUN_STATE_SUCCEEDED)
            self.assertEqual((done.done, done.succeeded, done.failed), (2, 2, 0))
            listed = (await service.reply(Request(id=2, list_factor_results={}))).list_factor_results
            self.assertEqual({item.id for item in listed.results}, {"b-1", "b-2"})

            # 2. A running single factor evaluation is visible in activity, blocks deletion, and cancels cleanly.
            (self.repository / "factors/slow_short.py").write_text(
                "import time\nimport numpy as np\n\n"
                "def stall(close):\n"
                "    time.sleep(0.01)\n"
                "    if len(close) == 30:\n"
                "        time.sleep(10)\n"
                "    return np.zeros(len(close))\n"
            )
            slow_req = Request(id=3)
            ev = slow_req.start_factor
            ev.id = "slow-1"
            ev.repository, ev.factor = str(self.repository), "slow_short.stall"
            ev.symbols.extend(["SHFE/rb/2026-05", "SHFE/rb/2026-10"])
            ev.first_day, ev.last_day = DAYS[0].isoformat(), DAYS[-1].isoformat()
            ev.horizons.append(1)
            ev.groups = 2
            self.assertEqual((await service.reply(slow_req)).WhichOneof("result"), "start_factor")
            active = (await service.reply(Request(id=4, get_activity={}))).get_activity
            self.assertTrue(any(t.id == "slow-1" and t.kind == TaskKind.TASK_KIND_FACTOR for t in active.active))
            delete_busy = await service.reply(Request(id=5, delete_factor_result={"id": "slow-1"}))
            self.assertEqual(delete_busy.WhichOneof("result"), "error")
            cancelled = await service.reply(Request(id=6, cancel_factor={"id": "slow-1"}))
            self.assertEqual(cancelled.WhichOneof("result"), "cancel_factor", cancelled)
            interrupted = await wait_factor(service, "slow-1")
            self.assertEqual(interrupted.state, RunState.RUN_STATE_INTERRUPTED)
            self.assertFalse((self.directory / "factors" / "slow-1.binpb").exists())
            self.assertEqual(list((self.directory / "sources").glob("factor-slow-1-*")), [])

            # 3. Cancelling a batch drops queued items and terminates active ones.
            cancel_batch_req = Request(id=7)
            cb = cancel_batch_req.start_factor_batch
            cb.id = "batch-cancel"
            cb.processes = 1
            for idx in (1, 2):
                item = cb.evaluations.add()
                item.id = f"cb-{idx}"
                item.repository, item.factor = str(self.repository), "slow_short.stall"
                item.symbols.extend(["SHFE/rb/2026-05", "SHFE/rb/2026-10"])
                item.first_day, item.last_day = DAYS[0].isoformat(), DAYS[-1].isoformat()
                item.horizons.append(1)
                item.groups = 2
            self.assertEqual((await service.reply(cancel_batch_req)).WhichOneof("result"), "start_factor_batch")
            self.assertEqual(
                (await service.reply(Request(id=8, cancel_factor={"id": "batch-cancel"}))).WhichOneof("result"),
                "cancel_factor",
            )
            batch_done = await wait_factor(service, "batch-cancel")
            self.assertEqual(batch_done.state, RunState.RUN_STATE_INTERRUPTED)
            self.assertEqual(list((self.directory / "sources").glob("factor-cb-*")), [])
            unknown = await service.reply(Request(id=9, cancel_factor={"id": "no-such"}))
            self.assertEqual(unknown.WhichOneof("result"), "error")

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
