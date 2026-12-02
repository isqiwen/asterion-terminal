"""A factor evaluated across symbols, in a child process of the lab service.

A factor is a plain function of the strategy repository (see repository.py):

    def momentum(close, lookback: int = 20):
        \"\"\"Return over the last `lookback` bars.\"\"\"
        result = np.full(len(close), np.nan)
        result[lookback:] = close[lookback:] / close[:-lookback] - 1
        return result

It is called once per symbol with read-only arrays of that symbol's bars, in
order: exactly what a strategy's ctx.history returns at the last bar, a
dominant series at the level of its latest month. It returns one value per bar, NaN where it has
none; the value of a bar may use that bar and those before it, never later
ones, which is also when a strategy could act on it.

Each day, the symbols with a value are ranked against their returns from that
close to the close `horizon` bars later (Spearman's rank correlation, the IC),
and split into `groups` equal groups by value, whose next-bar returns are
averaged. The child reads an AdmittedFactor on standard input, imports the
factor from the copy of the repository taken at admission, and writes a
FactorResult to standard output:

    python3 -I -B -c "...; from asterion_lab.factor import main; main()" <lab-directory>
"""
import datetime
from decimal import Decimal
import functools
import math
import os
from pathlib import Path
import sys

import numpy as np
import polars as pl

from asterion_lab import repository, statistics as lab_stats
from asterion_lab.backtest import Config
from asterion_lab.data import BEIJING, COSTS, Data, R, prepare, spans
from asterion_lab.warehouse_client import Dataset
from asterion_strategy import (
    FIELDS,
    KINDS,
    PRICES,
    product_sector,
    verify_factor_causality,
)

MINIMUM = 3  # symbols a day's IC needs


def period_minutes(period: int) -> int:
    from asterion.common_pb2 import Period

    mapping = {
        Period.PERIOD_UNSPECIFIED: 0,
        Period.PERIOD_DAY: 0,
        Period.PERIOD_MINUTES_1: 1,
        Period.PERIOD_MINUTES_5: 5,
        Period.PERIOD_MINUTES_10: 10,
        Period.PERIOD_MINUTES_15: 15,
        Period.PERIOD_MINUTES_30: 30,
        Period.PERIOD_MINUTES_60: 60,
    }
    if period not in mapping:
        raise ValueError("factor evaluation supports daily or 1 to 60 minute bars")
    return mapping[period]


def symbols_of(data: Data, symbols, minutes: int = 0, *, keep_raw_prices=True) -> tuple:
    """Build bars for the historical universe and record excluded samples by symbol."""
    candidates = []
    with data.warehouse:
        counts = {}
        for symbol in symbols:
            if "/" not in symbol:
                continue
            parts = symbol.split("/")
            if len(parts) not in (2, 3) or not all(parts):
                raise ValueError(f"a symbol is EXCHANGE/product/YYYY-MM or EXCHANGE/product: {symbol}")
            counts.setdefault(parts[0], set()).add(parts[1])
        for exchange, products in counts.items():
            if len(products) > 1:
                data.load_exchange(exchange)
        for symbol in symbols:
            if "/" in symbol:
                candidates.append(symbol)
                continue
            data.check_stored(symbol, allow_gaps=True)
            for product in data.load_exchange(symbol):
                candidates.append(f"{symbol}/{product}")
        if len(set(candidates)) != len(candidates):
            raise ValueError("a symbol is given twice")
        single_explicit = len(symbols) == 1 and "/" in symbols[0]
        chosen, skipped = {}, []
        for name in candidates:
            exclusions = []
            lives = data.contract_lives(name.split("/")[0])
            intervals = [(first, last) for contract, rows in lives.items()
                         if contract == name or contract.startswith(name + "/") for first, last in rows if first and last]
            try:
                if intervals:
                    listed = min(first for first, _ in intervals).isoformat()
                    delisted = max(last for _, last in intervals).isoformat()
                    if listed > data.begin:
                        exclusions.append(f"{name} first listed on {listed}")
                    if delisted < data.end:
                        exclusions.append(f"{name} delisted on {delisted}")
                    if listed > data.end or delisted < data.begin:
                        raise ValueError(exclusions[0])
                columns = bars(data, name, minutes=minutes, keep_raw_prices=keep_raw_prices,
                               sample_exclusions=exclusions)
                if not columns["day"]:
                    if single_explicit and exclusions:
                        raise ValueError("; ".join(dict.fromkeys(exclusions)))
                    raise ValueError(f"no priced bars of {name} in the requested range")
            except ValueError as error:
                if single_explicit:
                    raise
                exclusions.append(str(error))
            else:
                chosen[name] = columns
            if exclusions:
                skipped.append((name, "; ".join(dict.fromkeys(exclusions))))
    return chosen, skipped


def config(data: Data, symbols, minutes: int = 0) -> Config:
    """A replay that trades nothing: costs and limits play no part, but the
    account accepts only valid ones."""
    costs = [Decimal(1) if name == "margin_per_lot" else Decimal(0) for name in COSTS]
    return Config(repository="", strategy="", params={}, symbols=tuple(symbols),
                  begin_day=data.begin, end_day=data.end, deposit=Decimal(1),
                  costs=costs,
                  slippage_ticks=0, max_order_lots=Decimal(0), max_gross_lots=Decimal(0),
                  max_contract_lots=Decimal(0), max_working_orders=0, minutes=minutes)


_EPOCH_ORDINAL = 719163
_HHMM = tuple(f" {m // 60:02d}:{m % 60:02d}" for m in range(1440))


@functools.lru_cache(maxsize=4096)
def _epoch_day_iso(epoch_day: int) -> str:
    return datetime.date.fromordinal(_EPOCH_ORDINAL + epoch_day).isoformat()


def _format_beijing_minutes(ts_ns: np.ndarray) -> list[str]:
    total_min = (ts_ns // 1_000_000_000 + 28_800) // 60
    epoch_days = total_min // 1440
    mins = total_min % 1440
    return [_epoch_day_iso(d) + _HHMM[m] for d, m in zip(epoch_days.tolist(), mins.tolist())]


def _readonly(array: np.ndarray) -> np.ndarray:
    view = array.view()
    view.flags.writeable = False
    return view


def _needs_raw_prices(function, inputs) -> bool:
    return bool(set(inputs) & set(PRICES)) and not bool(getattr(function, "scale_invariant", False))


def bars(
    data: Data,
    symbol: str,
    prepared=None,
    minutes: int = 0,
    *,
    keep_raw_prices: bool = True,
    sample_exclusions: list | None = None,
) -> dict:
    """A symbol's bars as a strategy sees them: its timestamps and an array of each
    field. Builds leading segments directly from columnar arrays without eager per-roll
    deep copies, matching Context.observe without running a trading Replay."""
    if sample_exclusions is None:
        sample_exclusions = []
    contracts, series, _ = prepared or prepare(data, config(data, (symbol,), minutes), leading_only=True,
                                               sample_exclusions=sample_exclusions)
    schedule = series[0] if series else [("", 0)]
    calendar = sorted(d for d, opened in data.calendar(symbol.split("/")[0]).items() if opened)
    gap_ends = []
    active = []
    for k, (seg_begin, c_idx) in enumerate(schedule):
        next_begin = schedule[k + 1][0] if k + 1 < len(schedule) else ""
        entry = contracts[c_idx]
        gaps = {d: ends for d, ends in (entry.get("minute_gaps") or {}).items()
                if d >= seg_begin and (not next_begin or d < next_begin)}
        if gaps:
            count = sum(map(len, gaps.values()))
            sample_exclusions.append(f"{count} missing or incomplete {minutes}m bars of {entry['symbol']} on {spans(sorted(gaps), calendar)}")
            gap_ends.extend(end * 1_000_000 for ends in gaps.values() for end in ends)
        if dict.__contains__(entry, "bars_columns") and dict.__contains__(entry, "oi_column"):
            bcols = dict.__getitem__(entry, "bars_columns")
            if len(bcols) == 8:
                day_list, bar_day_idx, ts_ns, op, hi, lo, cl, vo = bcols
                day_keep = np.array(
                    [(not seg_begin or d >= seg_begin) and (not next_begin or d < next_begin)
                     and d not in entry.get("unavailable_days", ()) for d in day_list],
                    dtype=bool,
                )
                idx = np.flatnonzero(day_keep[bar_day_idx])
                if idx.size:
                    sl = slice(int(idx[0]), int(idx[-1]) + 1) if (idx[-1] - idx[0] + 1 == idx.size) else idx
                    active.append((True, entry, sl, int(idx.size)))
                continue
        seg_bars = [
            bar
            for bar in entry["bars"]
            if (not seg_begin or bar[0] >= seg_begin) and (not next_begin or bar[0] < next_begin)
        ]
        if seg_bars:
            active.append((False, entry, seg_bars, len(seg_bars)))

    total = sum(seg_len for *_, seg_len in active)
    gap_ends = np.array(sorted(gap_ends), dtype=np.int64)
    bar_index = np.arange(total)
    cols = {field: np.full(total, np.nan, dtype=float) for field in FIELDS}
    days: list[str] = []
    trading_days: list[str] = []
    roll_steps: list[tuple[int, int, float]] = []
    start, offset, prev_contract, seg_ratio = 0, 0, None, 1.0
    segment_of = {contracts[c]["symbol"]: i for i, (_, c) in enumerate(schedule)}
    return_open, return_close = np.empty(total), np.empty(total)
    return_group = np.zeros(total, dtype=np.int32)
    scale, group = 1.0, 0
    inv_r = 1.0 / R
    for is_col, entry, seg_data, seg_len in active:
        if offset and entry["symbol"] != prev_contract:
            roll_steps.append((start, offset, seg_ratio))
            prev, current = segment_of[prev_contract], segment_of[entry["symbol"]]
            seg_ratio = math.prod(float(contracts[c]["roll_ratio"]) for _, c in schedule[prev + 1:current + 1])
            handover = entry.get("handover_open_ratio")
            if handover and current == prev + 1:
                scale /= handover
            else:
                scale, group = 1.0, group + 1
            start = offset
        prev_contract = entry["symbol"]
        end = offset + seg_len
        if is_col:
            sl = seg_data
            day_list, bar_day_idx, ts_ns, op, hi, lo, cl, vo = dict.__getitem__(entry, "bars_columns")
            if minutes:
                days.extend(_format_beijing_minutes(ts_ns[sl]))
                trading_days.extend(day_list[i] for i in bar_day_idx[sl].tolist())
                if gap_ends.size:
                    bar_index[offset:end] += gap_ends.searchsorted(ts_ns[sl])
            else:
                days.extend(day_list[i] for i in bar_day_idx[sl].tolist())
            cols["open"][offset:end] = op[sl] * inv_r
            cols["high"][offset:end] = hi[sl] * inv_r
            cols["low"][offset:end] = lo[sl] * inv_r
            cols["close"][offset:end] = cl[sl] * inv_r
            cols["volume"][offset:end] = vo[sl] * inv_r
            cols["open_interest"][offset:end] = dict.__getitem__(entry, "oi_column")[sl]
            for name in ("roll_yield", "far_close", "near_return", "far_return"):
                col_arr = dict.get(entry, f"{name}_column")
                if col_arr is not None:
                    cols[name][offset:end] = col_arr[sl]
            pit_arr = dict.get(entry, "pit_column")
            if pit_arr is not None:
                pit_slice = pit_arr[sl]
                cols["receipt_volume"][offset:end] = pit_slice[:, 0]
                cols["member_long"][offset:end] = pit_slice[:, 1]
                cols["member_short"][offset:end] = pit_slice[:, 2]
                cols["inventory_total"][offset:end] = pit_slice[:, 3]
        else:
            seg_bars = seg_data
            if minutes:
                days.extend(
                    datetime.datetime.fromtimestamp(bar[1] / 10**9, BEIJING).strftime("%Y-%m-%d %H:%M")
                    for bar in seg_bars
                )
                trading_days.extend(bar[0] for bar in seg_bars)
                if gap_ends.size:
                    bar_index[offset:end] += gap_ends.searchsorted([bar[1] for bar in seg_bars])
            else:
                days.extend(bar[0] for bar in seg_bars)
            cols["open"][offset:end] = np.fromiter((bar[2] for bar in seg_bars), float, seg_len) * inv_r
            cols["high"][offset:end] = np.fromiter((bar[3] for bar in seg_bars), float, seg_len) * inv_r
            cols["low"][offset:end] = np.fromiter((bar[4] for bar in seg_bars), float, seg_len) * inv_r
            cols["close"][offset:end] = np.fromiter((bar[5] for bar in seg_bars), float, seg_len) * inv_r
            cols["volume"][offset:end] = np.fromiter((bar[6] for bar in seg_bars), float, seg_len) * inv_r
            oi_map = entry["open_interest"]
            cols["open_interest"][offset:end] = np.fromiter(
                (oi_map[bar[1]] for bar in seg_bars), float, seg_len
            )
            for name in ("roll_yield", "far_close", "near_return", "far_return"):
                mapping = entry.get(name)
                if mapping:
                    cols[name][offset:end] = np.fromiter(
                        (mapping.get(bar[1], math.nan) for bar in seg_bars), float, seg_len
                    )
            pit_map = entry.get("pit")
            if pit_map:
                pit_rows = [pit_map.get(bar[1]) for bar in seg_bars]
                if any(row is not None for row in pit_rows):
                    for idx, name in enumerate(("receipt_volume", "member_long", "member_short", "inventory_total")):
                        cols[name][offset:end] = np.fromiter(
                            (math.nan if row is None else row[idx] for row in pit_rows), float, seg_len
                        )
        return_open[offset:end] = cols["open"][offset:end] * scale
        return_close[offset:end] = cols["close"][offset:end] * scale
        return_group[offset:end] = group
        offset = end

    if offset > start or not roll_steps:
        roll_steps.append((start, offset, seg_ratio))
    raw_prices = (
        {field: cols[field].copy() for field in PRICES}
        if keep_raw_prices and len(roll_steps) > 1
        else None
    )
    for seg_start, _seg_end, ratio in roll_steps[1:]:
        for field in PRICES:
            cols[field][:seg_start] *= ratio

    snapshot = {field: _readonly(cols[field]) for field in FIELDS}
    session_index = {d: i for i, d in enumerate(calendar)}
    trading_days = trading_days if minutes else days
    sessions = np.array([session_index[d] for d in trading_days], dtype=np.int32)
    if minutes and total > 1:
        bar_index[1:] += np.cumsum(np.maximum(np.diff(sessions) - 1, 0))
    out = {"day": days, "trading_day": trading_days, "session_index": sessions, "bar": bar_index,
           "roll_steps": roll_steps, "return_open": return_open, "return_close": return_close,
           "return_group": return_group, **snapshot}
    if raw_prices is not None:
        out["_raw_prices"] = raw_prices
    return out


def values(function, inputs, settings, symbols: dict) -> pl.DataFrame:
    """The factor's value and the close of every symbol's bars."""
    single_pass = not _needs_raw_prices(function, inputs)
    frames = []
    for symbol, columns in symbols.items():
        count = len(columns["day"])
        explicit_segments = columns.get("segments")
        roll_steps = columns.get("roll_steps") or ()
        if explicit_segments is not None:
            segments = [(0, explicit_segments[-1][1])] if single_pass and len(explicit_segments) > 1 else explicit_segments
            parts = []
            for start, snapshot in segments:
                end = len(snapshot["close"])
                try:
                    computed = function(**{name: snapshot[name] for name in inputs}, **settings)
                    part = np.asarray(computed, dtype=float)
                except Exception as error:
                    raise ValueError(f"the factor failed on {symbol}: {type(error).__name__}: {error}")
                if part.shape != (end,):
                    raise ValueError(
                        f"the factor gave {part.shape} values for the {end} bars of {symbol}")
                parts.append(part[start:end])
            result = np.concatenate(parts) if parts else np.empty(0, dtype=float)
        elif single_pass or len(roll_steps) <= 1:
            try:
                computed = function(**{name: columns[name] for name in inputs}, **settings)
                result = np.asarray(computed, dtype=float)
            except Exception as error:
                raise ValueError(f"the factor failed on {symbol}: {type(error).__name__}: {error}")
            if result.shape != (count,):
                raise ValueError(
                    f"the factor gave {result.shape} values for the {count} bars of {symbol}")
        else:
            raw_prices = columns["_raw_prices"]
            work = {name: raw_prices[name].copy() for name in inputs if name in PRICES}
            parts = []
            for seg_start, seg_end, ratio in roll_steps:
                if seg_start > 0:
                    for arr in work.values():
                        arr[:seg_start] *= ratio
                snap = {
                    name: _readonly(work[name][:seg_end] if name in work else columns[name][:seg_end])
                    for name in inputs
                }
                try:
                    computed = function(**snap, **settings)
                    part = np.asarray(computed, dtype=float)
                except Exception as error:
                    raise ValueError(f"the factor failed on {symbol}: {type(error).__name__}: {error}")
                if part.shape != (seg_end,):
                    raise ValueError(
                        f"the factor gave {part.shape} values for the {seg_end} bars of {symbol}")
                parts.append(part[seg_start:seg_end].copy())
            result = np.concatenate(parts) if parts else np.empty(0, dtype=float)
        opening = columns.get("return_open", columns.get("open", columns["close"]))
        vol = columns["volume"] if "volume" in columns else np.full(count, np.nan)
        oi = columns["open_interest"] if "open_interest" in columns else np.full(count, np.nan)
        frames.append(pl.DataFrame({
            "symbol": [symbol] * count, "day": columns["day"], "bar": columns["bar"] if "bar" in columns else np.arange(count),
            **{name: columns[name] for name in ("trading_day", "session_index", "return_group") if name in columns},
            "open": opening, "close": columns.get("return_close", columns["close"]), "volume": vol,
            "open_interest": oi, "value": result}))
    return pl.concat(frames).with_columns(
        pl.when(pl.col("value").is_finite()).then(pl.col("value")).otherwise(None))


def filter_liquidity(frame: pl.DataFrame, min_volume: float = 0.0,
                     min_open_interest: float = 0.0, window: int = 20) -> pl.DataFrame:
    """Mask factor values on symbol-days below trailing mean volume or open-interest floors."""
    if not math.isfinite(min_volume) or min_volume < 0:
        raise ValueError("min_volume must be a non-negative finite number")
    if not math.isfinite(min_open_interest) or min_open_interest < 0:
        raise ValueError("min_open_interest must be a non-negative finite number")
    if (min_volume == 0.0 and min_open_interest == 0.0) or frame.is_empty():
        return frame
    ordered = frame.sort("symbol", "day")
    keep = pl.lit(True)
    if min_volume > 0.0 and "volume" in ordered.columns:
        mean_vol = (
            pl.when(pl.col("volume").is_finite()).then(pl.col("volume")).otherwise(None)
            .rolling_mean(window_size=window, min_samples=1)
            .over("symbol")
        )
        keep = keep & mean_vol.is_not_null() & (mean_vol >= min_volume)
    if min_open_interest > 0.0 and "open_interest" in ordered.columns:
        mean_oi = (
            pl.when(pl.col("open_interest").is_finite()).then(pl.col("open_interest")).otherwise(None)
            .rolling_mean(window_size=window, min_samples=1)
            .over("symbol")
        )
        keep = keep & mean_oi.is_not_null() & (mean_oi >= min_open_interest)
    return ordered.with_columns(
        pl.when(keep).then(pl.col("value")).otherwise(None).alias("value")
    )


def winsorize_frame(frame: pl.DataFrame, n: float = 5.0) -> pl.DataFrame:
    """Vectorized cross-sectional MAD clipping (`median +- n * 1.4826 * MAD`) per day."""
    if frame.is_empty():
        return frame
    val = pl.when(pl.col("value").is_finite()).then(pl.col("value")).otherwise(None)
    cnt = val.count().over("day")
    med = val.median().over("day")
    mad = (val - med).abs().median().over("day")
    bound = float(n) * 1.4826 * mad
    clipped = (
        pl.when(val.is_null())
        .then(None)
        .when((cnt >= 2) & (mad > 0.0) & mad.is_finite())
        .then(val.clip(med - bound, med + bound))
        .otherwise(val)
    )
    return frame.with_columns(clipped.cast(pl.Float64).alias("value"))


def sector_neutralize_frame(frame: pl.DataFrame) -> pl.DataFrame:
    """Vectorized cross-sectional sector demeaning per day."""
    if frame.is_empty():
        return frame
    symbols = frame["symbol"].unique().to_list()
    sector_map = {s: product_sector(s) for s in symbols}
    val = pl.when(pl.col("value").is_finite()).then(pl.col("value")).otherwise(None)
    return (
        frame.with_columns(pl.col("symbol").replace_strict(sector_map, default="").alias("_sector"))
        .with_columns(
            pl.when(val.is_not_null())
            .then(val - val.mean().over(["day", "_sector"]))
            .otherwise(None)
            .cast(pl.Float64)
            .alias("value")
        )
        .drop("_sector")
    )


def orthogonalize_frame(frame: pl.DataFrame, controls: list) -> pl.DataFrame:
    """Replace each day's factor values with OLS residuals against `controls`."""
    if not controls or frame.is_empty():
        return frame
    k = len(controls)
    joined = frame.select("day", "symbol", pl.col("value").alias("y")).filter(pl.col("y").is_finite())
    ctrl_cols = []
    for idx, ctrl in enumerate(controls):
        col_name = f"c{idx}"
        ctrl_cols.append(col_name)
        joined = joined.join(
            ctrl.select("day", "symbol", pl.col("value").alias(col_name)).filter(
                pl.col(col_name).is_finite()
            ),
            on=["day", "symbol"],
            how="inner",
        )
    if joined.is_empty():
        return frame.with_columns(pl.lit(None, dtype=pl.Float64).alias("value"))
    joined = (
        joined.with_columns(pl.len().over("day").alias("_n"))
        .filter(pl.col("_n") >= k + 2)
        .sort("day", "symbol")
    )
    if joined.is_empty():
        return frame.with_columns(pl.lit(None, dtype=pl.Float64).alias("value"))
    y_all = joined["y"].to_numpy()
    x_cols = [np.ones(joined.height, dtype=float), *(joined[c].to_numpy() for c in ctrl_cols)]
    x_all = np.column_stack(x_cols)
    resid_all = np.full(joined.height, np.nan, dtype=float)
    day_counts = joined.group_by("day", maintain_order=True).len()["len"].to_numpy()
    offset = 0
    for count in day_counts:
        end = offset + int(count)
        x_slice = x_all[offset:end]
        y_slice = y_all[offset:end]
        beta, *_ = np.linalg.lstsq(x_slice, y_slice, rcond=None)
        resid_all[offset:end] = y_slice - x_slice @ beta
        offset = end
    updated = (
        joined.select("day", "symbol")
        .with_columns(pl.Series("value", resid_all, dtype=pl.Float64))
        .filter(pl.col("value").is_finite())
    )
    return frame.drop("value").join(updated, on=["day", "symbol"], how="left")


def preprocess_frame(frame: pl.DataFrame, *, winsorize: bool = False, standardize: str = "",
                     neutralize: str = "", controls: list | None = None) -> pl.DataFrame:
    """Cross-sectional cleaning pipeline: MAD clip -> standardize -> neutralize -> orthogonalize."""
    if neutralize not in ("", "none", "sector"):
        raise ValueError(f"unknown factor neutralization: {neutralize!r}")
    if winsorize:
        frame = winsorize_frame(frame)
    frame = standardize_frame(frame, standardize)
    if neutralize == "sector":
        frame = sector_neutralize_frame(frame)
    if controls:
        frame = orthogonalize_frame(frame, controls)
    return frame


def standardize_frame(frame: pl.DataFrame, method: str) -> pl.DataFrame:
    """Cross-sectionally transform each day's factor values ('none', 'zscore' or 'rank')."""
    if method in ("", "none"):
        return frame
    if method not in ("zscore", "rank"):
        raise ValueError(f"unknown factor standardization: {method!r}")
    if frame.is_empty():
        return frame
    value = pl.when(pl.col("value").is_finite()).then(pl.col("value")).otherwise(None)
    count = value.count().over("day")
    if method == "zscore":
        mean_val = value.mean().over("day")
        std_val = value.std(ddof=1).over("day")
        expr = (
            pl.when(value.is_null() | (count < 2))
            .then(None)
            .when((std_val > 0) & std_val.is_finite())
            .then(((value - mean_val) / std_val).clip(-3.0, 3.0))
            .otherwise(0.0)
        )
    else:
        ranked = value.rank(method="average").over("day") - 1.0
        expr = (
            pl.when(value.is_null() | (count < 2))
            .then(None)
            .otherwise(2.0 * ranked / (count - 1) - 1.0)
        )
    return frame.sort("day", "symbol").with_columns(expr.cast(pl.Float64).alias("value"))


def factor_correlations(frames: list) -> list:
    """Mean daily Spearman rank correlation matrix (K x K flattened) across K factors."""
    k = len(frames)
    if k < 2:
        return []
    joined = frames[0].select("symbol", "day", pl.col("value").alias("v0"))
    for idx in range(1, k):
        joined = joined.join(
            frames[idx].select("symbol", "day", pl.col("value").alias(f"v{idx}")),
            on=["symbol", "day"],
            how="full",
            coalesce=True,
        )
    matrix = [None] * (k * k)
    for i in range(k):
        for j in range(i, k):
            pair = joined.filter(pl.col(f"v{i}").is_finite() & pl.col(f"v{j}").is_finite())
            daily = (
                pair.group_by("day")
                .agg(
                    pl.len().alias("count"),
                    pl.corr(f"v{i}", f"v{j}", method="spearman").alias("corr"),
                )
                .filter((pl.col("count") >= MINIMUM) & pl.col("corr").is_finite())
            )
            corr = {"days": daily.height, "samples": int(daily["count"].sum())}
            if daily.height:
                corr["value"] = float(daily["corr"].mean())
            matrix[i * k + j] = corr
            matrix[j * k + i] = corr
    return matrix


def _attach_forward_returns(
    frame: pl.DataFrame,
    horizons: list[int],
    return_mode: str,
    day_to_idx: dict[str, int],
    is_intraday: bool,
) -> pl.DataFrame:
    """Attach `ahead{h}` and `_exit{h}` columns aligned across daily or cross-session intraday bars."""
    ordered = frame.sort("symbol", "day").with_columns(
        pl.col("day").replace_strict(day_to_idx, return_dtype=pl.Int32).alias("day_index")
    )
    if "trading_day" not in ordered.columns:
        ordered = ordered.with_columns(pl.col("day").alias("trading_day"))
    if "session_index" in ordered.columns:
        calendar = pl.col("session_index")
    else:
        sessions = sorted(set(ordered["trading_day"]))
        calendar = pl.col("trading_day").replace_strict({d: i for i, d in enumerate(sessions)}, return_dtype=pl.Int32)
    ordered = ordered.with_columns(calendar.alias("_cal_idx"))
    if "return_group" not in ordered.columns:
        ordered = ordered.with_columns(pl.lit(0).alias("return_group"))

    opening = return_mode == "open"
    price = "open" if opening else "close"
    if price not in ordered.columns:
        raise ValueError("open-to-open return evaluation requires open prices")
    if is_intraday:
        def ahead(column, n):
            return pl.col(column).shift(-n).over("symbol")

        entry = ahead(price, int(opening))
        entry_cal = ahead("_cal_idx", int(opening))
        entry_group = ahead("return_group", int(opening))
        exprs = []
        for h in horizons:
            n = h + int(opening)
            exit_price = ahead(price, n)
            valid = ((entry > 0) & (exit_price > 0) & exit_price.is_finite()
                     & (ahead("bar", n) - pl.col("bar") == n)
                     & (entry_cal - pl.col("_cal_idx") <= 1)
                     & (ahead("_cal_idx", n) - entry_cal <= h)
                     & (entry_group == ahead("return_group", n)))
            exprs.extend([
                pl.when(valid).then(exit_price / entry - 1).otherwise(None).alias(f"ahead{h}"),
                ahead("day_index", n).alias(f"_exit{h}"),
                ahead("trading_day", n).alias(f"_exit_day{h}"),
            ])
        return ordered.with_columns(exprs)

    prices = ordered.select("symbol", "_cal_idx", price, "return_group", "day_index", "trading_day")
    if opening:
        ordered = ordered.join(prices.select("symbol", pl.col("_cal_idx") - 1,
            pl.col(price).alias("_entry"), pl.col("return_group").alias("_entry_group")),
            on=["symbol", "_cal_idx"], how="left")
    entry = pl.col("_entry" if opening else price)
    entry_group = pl.col("_entry_group" if opening else "return_group")
    for h in horizons:
        n = h + int(opening)
        ordered = ordered.join(prices.select("symbol", pl.col("_cal_idx") - n, pl.col(price).alias("_future"),
            pl.col("return_group").alias("_future_group"), pl.col("day_index").alias(f"_exit{h}"),
            pl.col("trading_day").alias(f"_exit_day{h}")), on=["symbol", "_cal_idx"], how="left")
        valid = (entry > 0) & (pl.col("_future") > 0) & (entry_group == pl.col("_future_group"))
        ordered = ordered.with_columns(pl.when(valid).then(pl.col("_future") / entry - 1)
                                      .otherwise(None).alias(f"ahead{h}")).drop("_future", "_future_group")
    return ordered.drop("_entry", "_entry_group") if opening else ordered


def combine_factors(frames: list, method: str, horizon: int, standardize: str = "",
                    return_mode: str = "") -> pl.DataFrame:
    """Combine multiple factor frames by 'equal' or trailing 'ic_weighted' weights."""
    if method not in ("", "equal", "ic_weighted"):
        raise ValueError(f"unknown factor combination: {method!r}")
    if return_mode not in ("", "close", "open"):
        raise ValueError(f"unknown factor return mode: {return_mode!r}")
    norm = standardize if standardize in ("zscore", "rank") else "zscore"
    std_frames = [standardize_frame(f, norm) for f in frames]
    k = len(std_frames)
    meta_cols = [c for c in ("symbol", "day", "trading_day", "session_index", "return_group", "bar", "open", "close", "volume", "open_interest")
                 if c in std_frames[0].columns]
    base = std_frames[0].select(*meta_cols, pl.col("value").alias("v0"))
    for idx in range(1, k):
        base = base.join(
            std_frames[idx].select("symbol", "day", pl.col("value").alias(f"v{idx}")),
            on=["symbol", "day"],
            how="left",
        )
    days = sorted(set(base["day"]))
    day_to_idx = {d: i for i, d in enumerate(days)}
    if method in ("", "equal"):
        cols = [pl.col(f"v{idx}") for idx in range(k)]
        return (
            base.with_columns(pl.mean_horizontal(*cols).alias("value"))
            .select(*meta_cols, "value")
            .with_columns(pl.when(pl.col("value").is_finite()).then(pl.col("value")).otherwise(None))
        )
    if base.is_empty():
        return base.select(*meta_cols).with_columns(
            pl.lit(None, dtype=pl.Float64).alias("value")
        )
    # Trailing IC-weighted combination: bar t uses only cross-sectional ICs whose exits completed <= t.
    is_intraday = bool(days and " " in days[0])
    indexed = _attach_forward_returns(
        base, [horizon], return_mode if (return_mode != "open" or "open" in base.columns) else "close",
        day_to_idx, is_intraday,
    )
    ahead_col = f"ahead{horizon}"
    exit_col = f"_exit{horizon}"
    daily_ics = [{} for _ in range(k)]
    realized_at = [{} for _ in range(k)]
    for idx in range(k):
        valid = indexed.filter(
            pl.col(f"v{idx}").is_not_null() & pl.col(ahead_col).is_finite() & pl.col(exit_col).is_not_null()
        )
        agg = (
            valid.group_by("day_index")
            .agg(
                pl.len().alias("count"),
                pl.corr(f"v{idx}", ahead_col, method="spearman").alias("ic"),
                pl.col(exit_col).max().alias("max_exit"),
            )
            .filter((pl.col("count") >= MINIMUM) & pl.col("ic").is_finite())
        )
        for d_idx, ic_val, max_ex in zip(
            agg["day_index"].to_list(), agg["ic"].to_list(), agg["max_exit"].to_list()
        ):
            daily_ics[idx][int(d_idx)] = float(ic_val)
            realized_at[idx].setdefault(int(max_ex), []).append(int(d_idx))
    sum_ic = [0.0] * k
    cnt_ic = [0.0] * k
    weight_rows = np.empty((len(days), k), dtype=float)
    for t in range(len(days)):
        for idx in range(k):
            for completed_d in realized_at[idx].get(t, ()):
                sum_ic[idx] += daily_ics[idx][completed_d]
                cnt_ic[idx] += 1.0
        trailing = [sum_ic[idx] / cnt_ic[idx] if cnt_ic[idx] else 0.0 for idx in range(k)]
        denom = sum(abs(w) for w in trailing)
        weight_rows[t] = [w / denom for w in trailing] if denom > 0 else [1.0 / k] * k
    day_idx = base["day"].replace_strict(day_to_idx).to_numpy()
    w_mat = weight_rows[day_idx]
    v_mat = np.column_stack([
        base[f"v{idx}"].cast(pl.Float64).fill_null(np.nan).to_numpy() for idx in range(k)
    ])
    valid = np.isfinite(v_mat)
    num = np.sum(np.where(valid, w_mat * v_mat, 0.0), axis=1)
    den = np.sum(np.where(valid, np.abs(w_mat), 0.0), axis=1)
    combined = np.divide(num, den, out=np.full(len(num), np.nan), where=den > 0)
    combined_series = pl.Series("value", combined, dtype=pl.Float64)
    return base.select(*meta_cols).with_columns(
        pl.when(combined_series.is_finite()).then(combined_series).otherwise(None).alias("value")
    )


def evaluate(frame: pl.DataFrame, horizons: list, groups: int, holdout_day: str = "", *,
             return_mode: str = "", vol_adjust: bool = False, cost_bps: float = 0.0) -> dict:
    """IC at each horizon, the days' IC and group returns at the first, and
    each group's mean return and turnover; optionally split at `holdout_day`."""
    if return_mode not in ("", "close", "open"):
        raise ValueError(f"unknown factor return mode: {return_mode!r}")
    if not math.isfinite(cost_bps) or cost_bps < 0:
        raise ValueError("cost_bps must be a non-negative finite number")
    days = sorted(set(frame["day"]))
    is_intraday = bool(days and " " in days[0])
    if holdout_day:
        sessions = frame["trading_day"] if is_intraday else frame["day"]
        if not len(sessions) or not sessions.min() < holdout_day <= sessions.max():
            raise ValueError("the holdout day leaves no days before it or after it")
    index = {day: i for i, day in enumerate(days)}
    all_horizons = sorted({1, *horizons})
    frame = _attach_forward_returns(frame, all_horizons, return_mode, index, is_intraday)
    if vol_adjust:
        ret1 = (pl.col("close") / pl.col("close").shift(1) - 1).over("symbol")
        vol20 = (
            pl.when(ret1.is_finite()).then(ret1).otherwise(None)
            .rolling_std(window_size=20, min_samples=5)
            .over("symbol")
        )
        frame = frame.with_columns(
            pl.when(vol20.is_finite() & (vol20 > 0)).then(vol20).otherwise(None).alias("_vol20")
        )
        frame = frame.with_columns(pl.col("_vol20").median().over("day").alias("_med_vol"))
        frame = frame.with_columns([
            pl.when(pl.col("_vol20").is_not_null() & pl.col("_med_vol").is_not_null())
            .then(pl.col(f"ahead{h}") * (pl.col("_med_vol") / pl.col("_vol20")))
            .otherwise(None)
            .alias(f"ahead{h}")
            for h in all_horizons
        ]).drop("_vol20", "_med_vol")
    summary, dev_summary, holdout_summary, first_ic, first_linear_ic = [], [], [], {}, {}

    def _agg_ic(sub: pl.DataFrame, h: int) -> pl.DataFrame:
        return (
            sub.group_by("day", "day_index")
            .agg(
                pl.len().alias("count"),
                pl.corr("value", f"ahead{h}", method="spearman").alias("ic"),
                pl.corr("value", f"ahead{h}", method="pearson").alias("linear_ic"),
            )
            .filter((pl.col("count") >= MINIMUM) & pl.col("ic").is_finite())
            .sort("day")
        )

    for n, h in enumerate(horizons):
        ranked = frame.filter(pl.col("value").is_not_null() & pl.col(f"ahead{h}").is_finite())
        daily = _agg_ic(ranked, h)
        ic = daily["ic"].to_numpy()
        lin_ic = daily["linear_ic"].to_numpy()
        if n == 0:
            first_ic = dict(zip(daily["day"], ic))
            first_linear_ic = {
                d: float(v)
                for d, v in zip(daily["day"].to_list(), lin_ic.tolist())
                if v is not None and math.isfinite(float(v))
            }
        summary.append(statistics(h, ic, lin_ic))
        if holdout_day:
            dev_rows = ranked.filter((pl.col("trading_day") < holdout_day) & (pl.col(f"_exit_day{h}") < holdout_day))
            out_rows = ranked.filter(pl.col("trading_day") >= holdout_day)
            dev_daily = _agg_ic(dev_rows, h)
            out_daily = _agg_ic(out_rows, h)
            dev_summary.append(statistics(h, dev_daily["ic"].to_numpy(), dev_daily["linear_ic"].to_numpy()))
            holdout_summary.append(statistics(h, out_daily["ic"].to_numpy(), out_daily["linear_ic"].to_numpy()))
    # Groups hold for one bar: compounding a longer horizon daily would count
    # its overlapping returns again and again.
    returns, members = group_returns(frame, 1, groups)
    # Cumulative from the first day with groups; a day without them keeps the last.
    total, long_short, net_long_short, state, history = [1.0] * groups, 1.0, 1.0, None, []
    prev_top, prev_bot = None, None
    cost_rate = cost_bps / 10000.0
    for day in days:
        if day in returns:
            total = [value * (1 + r) for value, r in zip(total, returns[day])]
            gross_r = returns[day][-1] - returns[day][0]
            long_short *= 1 + gross_r
            net_val = None
            if cost_bps > 0:
                top_set, bot_set = members[day][-1], members[day][0]
                if prev_top is None:
                    one_way = 2.0
                else:
                    one_way = weight_turnover(prev_top, top_set) + weight_turnover(prev_bot, bot_set)
                prev_top, prev_bot = top_set, bot_set
                net_long_short *= max(0.0, 1.0 + gross_r - one_way * cost_rate)
                net_val = net_long_short
            state = (total, long_short, net_val)
        history.append(state)
    counts = dict(frame.filter(pl.col("value").is_not_null()).group_by("day").len().iter_rows())
    # Lag-1 cross-sectional Spearman rank autocorrelation & implied signal half-life in bars.
    if is_intraday:
        ac_base = (
            frame.with_columns(
                pl.col("value").shift(1).over("symbol").alias("prev_value"),
                (pl.col("_cal_idx") - pl.col("_cal_idx").shift(1).over("symbol")).alias("_cal_gap"),
            )
            .filter(
                pl.col("value").is_not_null()
                & pl.col("prev_value").is_not_null()
                & (pl.col("_cal_gap") <= 1)
            )
        )
    else:
        prev_val = frame.select("symbol", (pl.col("day_index") + 1).alias("day_index"),
                                pl.col("value").alias("prev_value"))
        ac_base = (
            frame.select("symbol", "day", "day_index", "value")
            .join(prev_val, on=["symbol", "day_index"], how="inner")
            .filter(pl.col("value").is_not_null() & pl.col("prev_value").is_not_null())
        )
    ac_daily = (
        ac_base.group_by("day")
        .agg(pl.len().alias("count"), pl.corr("value", "prev_value", method="spearman").alias("ac"))
        .filter((pl.col("count") >= MINIMUM) & pl.col("ac").is_finite())
    )
    autocorr = float(ac_daily["ac"].mean()) if ac_daily.height else None
    half_life = (
        -math.log(2.0) / math.log(autocorr)
        if autocorr is not None and 0.0 < autocorr < 1.0
        else None
    )
    return {
        "horizons": summary,
        "development_horizons": dev_summary,
        "holdout_horizons": holdout_summary,
        "autocorr": autocorr,
        "half_life": half_life,
        "days": [{"day": day, "symbols": counts.get(day, 0), "ic": first_ic.get(day),
                  "linear_ic": first_linear_ic.get(day),
                  "groups": state[0] if state else [], "long_short": state[1] if state else None,
                  "net_long_short": state[2] if state else None}
                 for day, state in zip(days, history)],
        "groups": [{"group": g + 1,
                    "mean_return": mean([day[g] for day in returns.values()]),
                    "turnover": turnover([day[g] for day in members.values()])}
                   for g in range(groups)],
    }


def group_returns(frame: pl.DataFrame, horizon: int, groups: int):
    """Each day with at least `groups` symbols: the mean return `horizon` bars
    ahead of each group, and its members. Equal values keep symbol order."""
    returns, members = {}, {}
    ahead_col = f"ahead{horizon}"
    ranked = (
        frame.filter(pl.col("value").is_not_null() & pl.col(ahead_col).is_finite())
        .sort("day", "value", "symbol")
        .with_columns(pl.len().over("day").alias("_size"))
        .filter(pl.col("_size") >= groups)
    )
    if ranked.is_empty():
        return returns, members
    agg = (
        ranked.with_columns(
            ((pl.int_range(0, pl.len()).over("day") * groups) // pl.col("_size")).alias("_g")
        )
        .group_by("day", "_g")
        .agg(
            pl.col(ahead_col).mean().alias("ret"),
            pl.col("symbol").alias("syms"),
        )
        .sort("day", "_g")
    )
    cur_day = None
    day_rets: list[float] = []
    day_mems: list[set[str]] = []
    for day, _g, ret, syms in agg.iter_rows():
        if day != cur_day:
            if cur_day is not None:
                returns[cur_day] = day_rets
                members[cur_day] = day_mems
            cur_day = day
            day_rets = []
            day_mems = []
        day_rets.append(float(ret))
        day_mems.append(set(syms))
    if cur_day is not None:
        returns[cur_day] = day_rets
        members[cur_day] = day_mems
    return returns, members


def statistics(horizon: int, ic, linear_ic=None) -> dict:
    count = len(ic)
    lin_mean = lin_ir = None
    if linear_ic is not None:
        lin_arr = np.asarray(linear_ic, dtype=float)
        lin_arr = lin_arr[np.isfinite(lin_arr)]
        if len(lin_arr):
            lin_mean = float(np.mean(lin_arr))
            if len(lin_arr) > 1:
                lin_std = float(np.std(lin_arr, ddof=1))
                if lin_std > 0:
                    lin_ir = lin_mean / lin_std
    result = {
        "horizon": horizon,
        "days": count,
        "mean": mean(ic),
        "deviation": None,
        "ir": None,
        "t": None,
        "t_hac": None,
        "positive": float((ic > 0).mean()) if count else None,
        "linear_ic_mean": lin_mean,
        "linear_ic_ir": lin_ir,
    }
    if count > 1:
        deviation = float(np.std(ic, ddof=1))
        result["deviation"] = deviation
        if deviation > 0:
            result["ir"] = result["mean"] / deviation
            # Returns over `horizon` bars overlap: about count / horizon are independent.
            result["t"] = result["ir"] * math.sqrt(count / horizon)
            if count >= horizon:
                nw = lab_stats.newey_west_tstat(ic, max_lag=horizon - 1)
                if nw is not None:
                    result["t_hac"] = nw["t"]
    return result


def mean(values) -> float | None:
    return float(np.mean(values)) if len(values) else None


def weight_turnover(before: set, today: set) -> float:
    """Total weight traded when an equal-weight group's membership changes."""
    previous = {symbol: 1.0 / len(before) for symbol in before}
    current = {symbol: 1.0 / len(today) for symbol in today}
    return sum(abs(current.get(symbol, 0.0) - previous.get(symbol, 0.0)) for symbol in before | today)


def turnover(sets: list) -> float | None:
    """Mean one-way turnover of an equal-weight group."""
    changes = [weight_turnover(before, today) / 2 for before, today in zip(sets, sets[1:])]
    return mean(changes)


def settings_of(request, defaults: dict) -> dict:
    """The request's settings over the factor's defaults, each of its kind."""
    unknown = sorted(set(request.params) - set(defaults))
    if unknown:
        raise ValueError(f"unknown parameters: {', '.join(unknown)}")
    settings = dict(defaults)
    for name, value in request.params.items():
        field = value.WhichOneof("value")
        given = getattr(value, field) if field else None
        kind = type(defaults[name])
        if kind is float and type(given) is int:
            given = float(given)
        if type(given) is not kind:
            raise ValueError(f"parameter {name} is a {KINDS[kind]}, not {given!r}")
        settings[name] = given
    return settings


def run(directory: Path, admitted, reply, *, cache: dict | None = None):
    """Evaluates an AdmittedFactor into a FactorResult."""
    request = admitted.evaluation
    if not request.horizons or any(h < 1 for h in request.horizons) \
            or len(set(request.horizons)) != len(request.horizons):
        raise ValueError("horizons are distinct whole numbers of bars, at least one")
    if request.groups < 2:
        raise ValueError("a factor is split into at least two groups")
    if not request.symbols:
        raise ValueError("a factor is evaluated over one or more symbols")
    function, inputs, defaults = repository.factor(Path(admitted.source), request.factor)
    settings = settings_of(request, defaults)
    verify_factor_causality(function, inputs, settings, request.factor)
    extras = []
    for item in request.extra_factors:
        ex_fn, ex_inputs, ex_defaults = repository.factor(Path(admitted.source), item.factor)
        ex_settings = settings_of(item, ex_defaults)
        verify_factor_causality(ex_fn, ex_inputs, ex_settings, item.factor)
        extras.append((item.factor, ex_fn, ex_inputs, ex_settings))
    controls = []
    for item in request.orthogonalize_against:
        c_fn, c_inputs, c_defaults = repository.factor(Path(admitted.source), item.factor)
        c_settings = settings_of(item, c_defaults)
        verify_factor_causality(c_fn, c_inputs, c_settings, item.factor)
        controls.append((item.factor, c_fn, c_inputs, c_settings))
    minutes = period_minutes(request.period)
    cache_key = (
        admitted.pinned.dataset_version,
        request.first_day,
        request.last_day,
        tuple(request.symbols),
        minutes,
    )
    if cache is not None and cache.get("key") == cache_key:
        symbol_bars, skipped = cache["value"]
    else:
        data = Data(Dataset(directory), request.first_day, request.last_day,
                    version=admitted.pinned.dataset_version)
        keep_raw = cache is not None or (
            _needs_raw_prices(function, inputs)
            or any(_needs_raw_prices(fn, inp) for _, fn, inp, _ in extras)
            or any(_needs_raw_prices(fn, inp) for _, fn, inp, _ in controls)
        )
        symbol_bars, skipped = symbols_of(data, list(request.symbols), minutes, keep_raw_prices=keep_raw)
        if not symbol_bars:
            if skipped:
                raise ValueError(skipped[0][1])
            kind = f"{minutes}m" if minutes else "daily"
            raise ValueError(f"no symbol has {kind} bars in the range")
        if cache is not None:
            cache["key"] = cache_key
            cache["value"] = (symbol_bars, skipped)
    primary = filter_liquidity(
        values(function, inputs, settings, symbol_bars),
        request.min_volume,
        request.min_open_interest,
    )
    control_frames = [
        filter_liquidity(values(fn, inp, cfg, symbol_bars),
                         request.min_volume, request.min_open_interest)
        for _, fn, inp, cfg in controls
    ]
    if extras:
        all_frames = [
            primary,
            *(filter_liquidity(values(fn, inp, cfg, symbol_bars),
                               request.min_volume, request.min_open_interest)
              for _, fn, inp, cfg in extras),
        ]
        if request.winsorize:
            all_frames = [winsorize_frame(f) for f in all_frames]
        corr_matrix = factor_correlations(all_frames)
        combined = combine_factors(
            all_frames,
            request.combination,
            request.horizons[0],
            request.standardize,
            request.return_mode,
        )
        evaluated_frame = preprocess_frame(
            combined,
            neutralize=request.neutralize,
            controls=control_frames,
        )
        factor_names = [request.factor, *(name for name, _, _, _ in extras)]
    else:
        corr_matrix = []
        factor_names = []
        evaluated_frame = preprocess_frame(
            primary,
            winsorize=request.winsorize,
            standardize=request.standardize,
            neutralize=request.neutralize,
            controls=control_frames,
        )
    result = evaluate(
        evaluated_frame,
        list(request.horizons),
        request.groups,
        request.holdout_day,
        return_mode=request.return_mode,
        vol_adjust=request.vol_adjust,
        cost_bps=request.cost_bps,
    )
    reply.pinned.CopyFrom(admitted.pinned)
    reply.symbols.extend(symbol_bars)
    for symbol, reason in skipped:
        reply.skipped.add(symbol=symbol, reason=reason)
    def fill_horizons(target, rows):
        for item in rows:
            entry = target.add(horizon=item["horizon"], days=item["days"])
            for name, field in (("mean", "mean"), ("deviation", "deviation"), ("ir", "ir"),
                                ("t", "t"), ("t_hac", "t_hac"), ("positive", "positive_share"),
                                ("linear_ic_mean", "linear_ic_mean"), ("linear_ic_ir", "linear_ic_ir")):
                if item.get(name) is not None:
                    setattr(entry, field, item[name])
    fill_horizons(reply.horizons, result["horizons"])
    fill_horizons(reply.development_horizons, result["development_horizons"])
    fill_horizons(reply.holdout_horizons, result["holdout_horizons"])
    if result["autocorr"] is not None:
        reply.autocorr = result["autocorr"]
    if result["half_life"] is not None:
        reply.half_life = result["half_life"]
    reply.factor_names.extend(factor_names)
    for correlation in corr_matrix:
        reply.correlations.add(**correlation)
    for item in result["days"]:
        entry = reply.days.add(trading_day=item["day"], symbols=item["symbols"],
                               groups=item["groups"])
        if item["ic"] is not None:
            entry.ic = item["ic"]
        if item.get("linear_ic") is not None:
            entry.linear_ic = item["linear_ic"]
        if item["long_short"] is not None:
            entry.long_short = item["long_short"]
        if item["net_long_short"] is not None:
            entry.net_long_short = item["net_long_short"]
    for item in result["groups"]:
        entry = reply.groups.add(group=item["group"])
        for name in ("mean_return", "turnover"):
            if item[name] is not None:
                setattr(entry, name, item[name])


def main():
    from asterion.lab_pb2 import AdmittedFactor, FactorResult
    from asterion_lab import worker

    # What factor code prints goes to standard error; standard output carries the reply.
    output = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    if len(sys.argv) >= 3 and sys.argv[1] == "--worker":
        directory = Path(sys.argv[2])
        cache: dict = {}
        current_source: str | None = None
        while (payload := worker.read_frame(sys.stdin.buffer)) is not None:
            request, reply = AdmittedFactor(), FactorResult()
            request.ParseFromString(payload)
            try:
                current_source = worker.switch_source(current_source, request.source)
                run(directory, request, reply, cache=cache)
                worker.write_frame(output, b"\x00" + reply.SerializeToString())
            except Exception as error:
                print(error, file=sys.stderr, flush=True)
                worker.write_frame(output, b"\x01" + str(error).encode())
        return
    request, reply = AdmittedFactor(), FactorResult()
    request.ParseFromString(sys.stdin.buffer.read())
    try:
        run(Path(sys.argv[1]), request, reply)
    except Exception as error:
        print(error, file=sys.stderr)
        sys.exit(1)
    output.write(reply.SerializeToString())
    output.flush()
