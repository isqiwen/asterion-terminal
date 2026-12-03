"""Pinned research dataset loading and contract/dominant-series input preparation.

Shared by backtests, factor evaluation, rolling validation and live reconciliation:

- A contract has a daily bar when it traded in the auction (open,
  high and low present) and settled; the bar is labelled 15:00 Shanghai.
- Its multiplier is the contract table's, times the lot in the unit the
  price is quoted per; most days with turnover must agree with it within 5%.
- A contract's price increment comes from the pinned price-tick history;
  its effective intervals must cover each replayed trading day.
- A product's dominant series (symbol EXCHANGE/product) trades its dominant
  months by the rule of dominant.py; a later month joins a day before its
  roll. Months remain available through the requested range or delisting so
  paused positions can settle and roll after a new target.
"""
from bisect import bisect_left
import datetime
from decimal import Decimal, ROUND_HALF_UP
import functools
import math
from pathlib import Path

import numpy as np
import polars as pl

from asterion_lab import chart, dominant, pit
from asterion_lab.warehouse_client import Dataset

R = 10**8
BEIJING = datetime.timezone(datetime.timedelta(hours=8))
_COLUMN_FOR_KEY = {
    "open_interest": "oi_column",
    "roll_yield": "roll_yield_column",
    "far_close": "far_close_column",
    "near_return": "near_return_column",
    "far_return": "far_return_column",
    "pit": "pit_column",
}
_SLICEABLE_COLUMNS = tuple(_COLUMN_FOR_KEY.values())


class ContractEntry(dict):
    """Columnar contract payload that materializes legacy tuple/dict views only on demand."""

    def _ts_ns_array(self) -> np.ndarray:
        if dict.__contains__(self, "bars_columns"):
            bcols = dict.__getitem__(self, "bars_columns")
            return bcols[2] if len(bcols) == 8 else bcols[1]
        if dict.__contains__(self, "_orig_ts_ns"):
            return dict.__getitem__(self, "_orig_ts_ns")
        return np.array([b[1] for b in dict.__getitem__(self, "bars")], dtype=np.int64)

    def _materialize(self, key: str) -> bool:
        if key == "bars" and dict.__contains__(self, "bars_columns"):
            bcols = dict.__getitem__(self, "bars_columns")
            if len(bcols) == 8:
                day_list, bar_day, ts_ns, op, hi, lo, cl, vo = bcols
                bars = [
                    (day_list[d], t, o, h, lw, c, v)
                    for d, t, o, h, lw, c, v in zip(
                        bar_day.tolist(),
                        ts_ns.tolist(),
                        op.tolist(),
                        hi.tolist(),
                        lo.tolist(),
                        cl.tolist(),
                        vo.tolist(),
                    )
                ]
            else:
                days, ts_ns, op, hi, lo, cl, vo = bcols
                bars = list(
                    zip(days, ts_ns.tolist(), op.tolist(), hi.tolist(), lo.tolist(), cl.tolist(), vo.tolist())
                )
            dict.__setitem__(self, "_orig_ts_ns", ts_ns)
            dict.__setitem__(self, "bars", bars)
            self.pop("bars_columns", None)
            return True
        col_key = _COLUMN_FOR_KEY.get(key)
        if col_key is not None and dict.__contains__(self, col_key):
            ts_list = self._ts_ns_array().tolist()
            col = dict.__getitem__(self, col_key)
            if col is None:
                mapping = {}
            elif key == "open_interest":
                mapping = dict(zip(ts_list, col.tolist()))
            elif key == "pit":
                mapping = {
                    t: (r0, r1, r2, r3)
                    for t, (r0, r1, r2, r3) in zip(ts_list, col.tolist())
                    if math.isfinite(r0) or math.isfinite(r1) or math.isfinite(r2) or math.isfinite(r3)
                }
            else:
                mapping = {t: v for t, v in zip(ts_list, col.tolist()) if math.isfinite(v)}
            dict.__setitem__(self, key, mapping)
            self.pop(col_key, None)
            return True
        return False

    def __getitem__(self, key):
        if not dict.__contains__(self, key):
            self._materialize(key)
        return dict.__getitem__(self, key)

    def get(self, key, default=None):
        if not dict.__contains__(self, key):
            self._materialize(key)
        return dict.get(self, key, default)

    def __contains__(self, key):
        if dict.__contains__(self, key):
            return True
        if key == "bars":
            return dict.__contains__(self, "bars_columns")
        col_key = _COLUMN_FOR_KEY.get(key)
        return col_key is not None and dict.__contains__(self, col_key)

    def __setitem__(self, key, value):
        if key == "bars":
            self.pop("bars_columns", None)
        elif key in _COLUMN_FOR_KEY:
            self.pop(_COLUMN_FOR_KEY[key], None)
        dict.__setitem__(self, key, value)

    def slice_time_ms(self, begin_ms: int | None, end_ms: int | None):
        if begin_ms is None and end_ms is None:
            return
        if dict.__contains__(self, "bars_columns"):
            bcols = dict.__getitem__(self, "bars_columns")
            ts_ns = bcols[2] if len(bcols) == 8 else bcols[1]
            ts_ms = ts_ns // 1_000_000
            mask = np.ones(ts_ns.shape, dtype=bool)
            if begin_ms is not None:
                mask &= ts_ms >= begin_ms
            if end_ms is not None:
                mask &= ts_ms <= end_ms
            if np.all(mask):
                return
            if len(bcols) == 8:
                day_list, bar_day, ts, op, hi, lo, cl, vo = bcols
                dict.__setitem__(
                    self,
                    "bars_columns",
                    (
                        day_list,
                        np.ascontiguousarray(bar_day[mask], dtype=np.int32),
                        np.ascontiguousarray(ts[mask], dtype=np.int64),
                        np.ascontiguousarray(op[mask], dtype=np.int64),
                        np.ascontiguousarray(hi[mask], dtype=np.int64),
                        np.ascontiguousarray(lo[mask], dtype=np.int64),
                        np.ascontiguousarray(cl[mask], dtype=np.int64),
                        np.ascontiguousarray(vo[mask], dtype=np.int64),
                    ),
                )
            else:
                days, ts, op, hi, lo, cl, vo = bcols
                kept_days = [d for d, k in zip(days, mask.tolist()) if k]
                dict.__setitem__(
                    self,
                    "bars_columns",
                    (
                        kept_days,
                        np.ascontiguousarray(ts[mask], dtype=np.int64),
                        np.ascontiguousarray(op[mask], dtype=np.int64),
                        np.ascontiguousarray(hi[mask], dtype=np.int64),
                        np.ascontiguousarray(lo[mask], dtype=np.int64),
                        np.ascontiguousarray(cl[mask], dtype=np.int64),
                        np.ascontiguousarray(vo[mask], dtype=np.int64),
                    ),
                )
            for col_key in _SLICEABLE_COLUMNS:
                if dict.__contains__(self, col_key):
                    arr = dict.__getitem__(self, col_key)
                    if arr is not None:
                        dict.__setitem__(self, col_key, np.ascontiguousarray(arr[mask]))
            return
        self["bars"] = [
            bar
            for bar in self["bars"]
            if (begin_ms is None or bar[1] // 10**6 >= begin_ms)
            and (end_ms is None or bar[1] // 10**6 <= end_ms)
        ]
_DAILY_RAW_COLS = (
    "open",
    "high",
    "low",
    "close",
    "settlement",
    "volume",
    "open_interest",
    "lower_limit",
    "upper_limit",
)
_SETTLEMENT_RAW_COLS = (
    "long_margin_rate",
    "short_margin_rate",
    "fee_rate",
    "fee_per_lot",
    "close_today_fee_rate",
    "close_today_fee_per_lot",
)
COSTS = (
    "margin_per_lot",
    "open_fee",
    "close_today_fee",
    "close_yesterday_fee",
    "margin_rate",
    "open_fee_rate",
    "close_today_fee_rate",
    "close_yesterday_fee_rate",
)


def raw(value) -> int:
    """An exact decimal of at most eight places as the engine's integer."""
    value = Decimal(value)
    units = value * R
    if units != units.to_integral_value():
        raise ValueError(f"{value} has more than eight decimal places")
    return int(units)


def _dec(raw_value: int | None) -> Decimal | None:
    return None if raw_value is None else Decimal(raw_value).scaleb(-8)


def scale_fee(value, multiplier: Decimal) -> int:
    """Scale an exchange commission fee by `multiplier`, rounded to engine precision."""
    scaled = (Decimal(value) * multiplier).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
    return raw(scaled)


def _scale_fee_raw(value_raw: int, multiplier: Decimal) -> int:
    if multiplier == 1:
        return value_raw
    return scale_fee(Decimal(value_raw).scaleb(-8), multiplier)


def _scale_margin_raw(value_raw: int, multiplier: Decimal) -> int:
    if multiplier == 1:
        return value_raw
    return min(R, scale_fee(Decimal(value_raw).scaleb(-8), multiplier))


def _limit_units_raw(units: int, tick: int) -> int:
    above = units + R // 1000
    return above if above % tick == 0 and units % tick else units


def limit_units(value, tick: int) -> int:
    """Tushare stores 69 SHFE gold limits exactly 0.001 below their price tick."""
    return _limit_units_raw(raw(value), tick)


@functools.lru_cache(maxsize=8192)
def close_ns(day: str) -> int:
    # 15:00 Asia/Shanghai is 07:00 UTC.
    return int(datetime.datetime.fromisoformat(f"{day}T07:00:00+00:00").timestamp()) * 10**9


class Daily:
    """What one contract did on each day read: auction prices, settlement,
    volume, turnover and open interest."""

    def __init__(self, contract: str, days: dict | None = None, *, frame: pl.DataFrame | None = None):
        self.contract = contract
        self._days = days if days is not None else (None if frame is not None else {})
        self._frame = frame
        self._cols = None
        self._index: dict[str, int] | None = None

    def _ensure_cols(self):
        if self._cols is None:
            f = self._frame
            day_col = f["day"].to_list()
            self._cols = (
                day_col,
                f["open"].to_list(),
                f["high"].to_list(),
                f["low"].to_list(),
                f["close"].to_list(),
                f["settlement"].to_list(),
                f["volume"].to_list(),
                f["open_interest"].to_list(),
                f["lower_limit"].to_list(),
                f["upper_limit"].to_list(),
                f["amount"].to_list(),
            )
            self._index = {d: i for i, d in enumerate(day_col)}
        return self._cols

    @property
    def days(self) -> dict:
        if self._days is None:
            (
                day_col,
                open_c,
                high_c,
                low_c,
                close_c,
                settle_c,
                vol_c,
                oi_c,
                lower_c,
                upper_c,
                amt_c,
            ) = self._ensure_cols()
            materialized = {}
            for i, d in enumerate(day_col):
                o, h, lo = open_c[i], high_c[i], low_c[i]
                materialized[d] = dict(
                    auction=None not in (o, h, lo),
                    open=_dec(o),
                    high=_dec(h),
                    low=_dec(lo),
                    close=_dec(close_c[i]),
                    settlement=_dec(settle_c[i]),
                    volume=_dec(vol_c[i]),
                    amount=amt_c[i],
                    open_interest=_dec(oi_c[i]),
                    lower_limit=_dec(lower_c[i]),
                    upper_limit=_dec(upper_c[i]),
                )
            self._days = materialized
        return self._days

    def has_day_in(self, begin: str, end: str) -> bool:
        if self._days is not None:
            return any(begin <= day <= end for day in self._days)
        day_col = self._ensure_cols()[0]
        idx = bisect_left(day_col, begin)
        return idx < len(day_col) and day_col[idx] <= end

    def bars(self, begin: str, end: str) -> list:
        if self._days is not None:
            return [
                day
                for day, row in sorted(self._days.items())
                if begin <= day <= end and row["auction"] and row["settlement"] is not None
            ]
        day_col, open_c, high_c, low_c, _, settle_c, *_ = self._ensure_cols()
        lo = bisect_left(day_col, begin)
        out = []
        for i in range(lo, len(day_col)):
            d = day_col[i]
            if d > end:
                break
            if open_c[i] is not None and high_c[i] is not None and low_c[i] is not None and settle_c[i] is not None:
                out.append(d)
        return out

    def row_raw(self, day: str):
        """Return `(auction, open, high, low, close, settlement, volume, oi_float, lower, upper)` in raw units."""
        if self._days is not None:
            row = self._days.get(day)
            if row is None:
                return None
            return (
                row["auction"],
                None if row["open"] is None else raw(row["open"]),
                None if row["high"] is None else raw(row["high"]),
                None if row["low"] is None else raw(row["low"]),
                None if row["close"] is None else raw(row["close"]),
                None if row["settlement"] is None else raw(row["settlement"]),
                None if row["volume"] is None else raw(row["volume"]),
                math.nan if row["open_interest"] is None else float(row["open_interest"]),
                None if row["lower_limit"] is None else raw(row["lower_limit"]),
                None if row["upper_limit"] is None else raw(row["upper_limit"]),
            )
        cols = self._ensure_cols()
        i = self._index.get(day)
        if i is None:
            return None
        o, h, lo = cols[1][i], cols[2][i], cols[3][i]
        oi = cols[7][i]
        return (
            o is not None and h is not None and lo is not None,
            o,
            h,
            lo,
            cols[4][i],
            cols[5][i],
            cols[6][i],
            math.nan if oi is None else oi / R,
            cols[8][i],
            cols[9][i],
        )

    def settlements_raw(self, begin: str, end: str) -> list[tuple[str, int]]:
        if self._days is not None:
            return [
                (day, raw(row["settlement"]))
                for day, row in sorted(self._days.items())
                if begin <= day <= end and row["settlement"] is not None
            ]
        day_col, _, _, _, _, settle_c, *_ = self._ensure_cols()
        lo = bisect_left(day_col, begin)
        out = []
        for i in range(lo, len(day_col)):
            d = day_col[i]
            if d > end:
                break
            s = settle_c[i]
            if s is not None:
                out.append((d, s))
        return out

    def settlement_and_oi_raw(self, anchor: str, end: str) -> tuple[dict[str, int], dict[str, int]]:
        if self._days is not None:
            settlement, oi = {}, {}
            for day, row in self._days.items():
                if anchor <= day <= end:
                    if row["settlement"] is not None:
                        settlement[day] = raw(row["settlement"])
                    if row["open_interest"] is not None:
                        oi[day] = raw(row["open_interest"])
            return settlement, oi
        day_col, _, _, _, _, settle_c, _, oi_c, *_ = self._ensure_cols()
        lo = bisect_left(day_col, anchor)
        settlement, oi = {}, {}
        for i in range(lo, len(day_col)):
            d = day_col[i]
            if d > end:
                break
            s = settle_c[i]
            if s is not None:
                settlement[d] = s
            o = oi_c[i]
            if o is not None:
                oi[d] = o
        return settlement, oi

    def prev_auction_closes_raw(self) -> dict[str, int]:
        if self._days is not None:
            prev_map, last_close = {}, None
            for d, row in sorted(self._days.items()):
                if row["auction"] and row["close"] is not None:
                    c_val = raw(row["close"])
                    if last_close is not None and last_close > 0:
                        prev_map[d] = last_close
                    last_close = c_val
            return prev_map
        day_col, open_c, high_c, low_c, close_c, *_ = self._ensure_cols()
        prev_map, last_close = {}, None
        for i, d in enumerate(day_col):
            if open_c[i] is not None and high_c[i] is not None and low_c[i] is not None:
                c_val = close_c[i]
                if c_val is not None:
                    if last_close is not None and last_close > 0:
                        prev_map[d] = last_close
                    last_close = c_val
        return prev_map

    def auction_close_raw(self, day: str) -> int | None:
        if self._days is not None:
            row = self._days.get(day)
            if row and row["auction"] and row["close"] is not None:
                return raw(row["close"])
            return None
        cols = self._ensure_cols()
        i = self._index.get(day)
        if i is None:
            return None
        if cols[1][i] is not None and cols[2][i] is not None and cols[3][i] is not None:
            return cols[4][i]
        return None

    def implied_multipliers(self, begin: str, end: str) -> list[Decimal]:
        if self._days is not None:
            return [
                Decimal(row["amount"]) / Decimal(row["volume"]) / Decimal(row["settlement"])
                for day, row in self._days.items()
                if begin <= day <= end and row["amount"] and row["volume"] and row["settlement"]
            ]
        day_col, _, _, _, _, settle_c, vol_c, _, _, _, amt_c = self._ensure_cols()
        lo = bisect_left(day_col, begin)
        out = []
        scale = Decimal(R) * Decimal(R)
        for i in range(lo, len(day_col)):
            if day_col[i] > end:
                break
            amt, vol, settle = amt_c[i], vol_c[i], settle_c[i]
            if amt and vol and settle:
                out.append(Decimal(amt) * scale / Decimal(vol) / Decimal(settle))
        return out


class Data:
    """One version of the research dataset, read per exchange and product."""

    def __init__(self, warehouse: Dataset, begin: str, end: str, *, version: str = ""):
        self.warehouse = warehouse
        self.version = warehouse.version(version) if version else warehouse.current()
        self.begin, self.end = begin, end
        first, last = datetime.date.fromisoformat(begin), datetime.date.fromisoformat(end)
        window = datetime.timedelta(days=92)
        self.daily_begin = (first - min(window, first - datetime.date.min)).isoformat()
        self.daily_end = (last + min(window, datetime.date.max - last)).isoformat()
        self.calendars, self.checked = {}, set()
        self.lives, self.units, self.multipliers, self.ticks, self.settlements = {}, {}, {}, {}, {}
        self.products, self.loaded_exchanges, self.pit_cache = {}, set(), {}
        self._exchange_active: dict[str, list[str]] = {}

    def pit_fundamentals(self, exchange: str) -> pit.ExchangePit:
        if exchange not in self.pit_cache:
            self.pit_cache[exchange] = pit.load_exchange_pit(
                self.warehouse, self.version, exchange, self.begin, self.end
            )
        return self.pit_cache[exchange]

    def calendar(self, exchange: str) -> dict:
        if exchange not in self.calendars:
            df = (
                self.warehouse.scan(self.version, "calendar", exchange=exchange)
                .filter(pl.col("exchange") == exchange)
                .select(pl.col("day").dt.strftime("%Y-%m-%d").alias("day"), pl.col("open"))
                .sort("day")
                .collect()
            )
            self.calendars[exchange] = dict(zip(df["day"].to_list(), df["open"].to_list()))
        return self.calendars[exchange]

    def check_stored(self, exchange: str, *, allow_gaps=False):
        if exchange in self.checked:
            return
        calendar = self.calendar(exchange)
        opened = {day for day, is_open in calendar.items() if self.begin <= day <= self.end and is_open}
        if not opened:
            raise ValueError(f"the calendar of {exchange} is not stored for the range")
        missing = sorted(opened - self.version.days(exchange))
        if missing:
            if allow_gaps:
                return
            raise ValueError(f"daily bars of {exchange} are not stored on {', '.join(missing[:5])}")
        self.checked.add(exchange)

    def _scan_daily(self, exchange: str, product: str | None = None) -> pl.DataFrame:
        begin_d = datetime.date.fromisoformat(self.daily_begin)
        end_d = datetime.date.fromisoformat(self.daily_end)
        lf = self.warehouse.scan(
            self.version, "daily", exchange=exchange, begin=self.daily_begin, end=self.daily_end
        ).filter((pl.col("exchange") == exchange) & pl.col("day").is_between(begin_d, end_d))
        if product is not None:
            lf = lf.filter(pl.col("product") == product)
        key_cols = ["product", "contract"] if product is None else ["contract"]
        return (
            lf.select(
                *key_cols,
                pl.col("day").dt.strftime("%Y-%m-%d").alias("day"),
                *((pl.col(c) * R).cast(pl.Int64).alias(c) for c in _DAILY_RAW_COLS),
                pl.col("amount"),
            )
            .sort([*key_cols, "day"])
            .collect()
        )

    def load_exchange(self, exchange: str) -> list:
        """Load the exchange in one scan and include every product listed or observed in the range."""
        if exchange not in self.loaded_exchanges:
            df = self._scan_daily(exchange)
            by_product: dict[str, dict[str, Daily]] = {}
            if not df.is_empty():
                active = (
                    df.filter(pl.col("day").is_between(pl.lit(self.begin), pl.lit(self.end)))["product"]
                    .unique()
                    .sort()
                    .to_list()
                )
                for (prod, contract), sub in df.partition_by(
                    ["product", "contract"], as_dict=True, maintain_order=True
                ).items():
                    by_product.setdefault(prod, {})[contract] = Daily(contract, frame=sub)
            else:
                active = []
            for prod, months in by_product.items():
                self.products[exchange, prod] = months
            listed = {name.split("/")[1] for name in self.listed_contracts(exchange, self.begin, self.end)}
            self._exchange_active[exchange] = sorted(listed.union(active))
            self.loaded_exchanges.add(exchange)
        return list(self._exchange_active[exchange])

    def product(self, exchange: str, product: str) -> dict:
        """Every month of a product over the range and the windows around it."""
        key = (exchange, product)
        if key not in self.products:
            if exchange in self.loaded_exchanges:
                self.products[key] = {}
                return {}
            df = self._scan_daily(exchange, product)
            months = {}
            if not df.is_empty():
                for (contract,), sub in df.partition_by(
                    ["contract"], as_dict=True, maintain_order=True
                ).items():
                    months[contract] = Daily(contract, frame=sub)
            self.products[key] = months
        return self.products[key]

    def minute_frame(self, contract: str, begin: str, end: str) -> pl.DataFrame:
        begin_d, end_d = datetime.date.fromisoformat(begin), datetime.date.fromisoformat(end)
        return (
            self.warehouse.scan(
                self.version, "minutes", contract=contract, begin=begin, end=end
            )
            .filter((pl.col("contract") == contract) & pl.col("day").is_between(begin_d, end_d))
            .select(
                pl.col("day").dt.strftime("%Y-%m-%d").alias("day"),
                pl.col("start_ms"),
                pl.col("partial"),
                pl.col("open"),
                pl.col("high"),
                pl.col("low"),
                pl.col("close"),
                pl.col("volume"),
                pl.col("open_interest"),
            )
            .sort("start_ms")
            .collect()
        )

    def minute_raw_frame(self, contract: str, begin: str, end: str) -> pl.DataFrame:
        begin_d, end_d = datetime.date.fromisoformat(begin), datetime.date.fromisoformat(end)
        return (
            self.warehouse.scan(
                self.version, "minutes", contract=contract, begin=begin, end=end
            )
            .filter((pl.col("contract") == contract) & pl.col("day").is_between(begin_d, end_d))
            .select(
                pl.col("day").dt.strftime("%Y-%m-%d").alias("day"),
                pl.col("start_ms"),
                pl.col("partial"),
                (pl.col("open") * R).cast(pl.Int64).alias("open"),
                (pl.col("high") * R).cast(pl.Int64).alias("high"),
                (pl.col("low") * R).cast(pl.Int64).alias("low"),
                (pl.col("close") * R).cast(pl.Int64).alias("close"),
                (pl.col("volume") * R).cast(pl.Int64).alias("volume"),
                pl.col("open_interest").cast(pl.Float64).alias("open_interest"),
            )
            .sort("start_ms")
            .collect()
        )

    def minute_rows(self, contract: str, begin: str, end: str):
        return self.minute_frame(contract, begin, end).iter_rows()

    def contract_lives(self, exchange: str) -> dict:
        if exchange not in self.lives:
            df = (
                self.warehouse.scan(self.version, "contracts", exchange=exchange)
                .select("contract", "list_date", "delist_date")
                .unique()
                .collect()
            )
            lives = {}
            for name, listed, delisted in df.iter_rows():
                lives.setdefault(name, []).append((listed, delisted))
            self.lives[exchange] = lives
        return self.lives[exchange]

    def contract_life(self, exchange: str, contract: str) -> tuple[datetime.date, datetime.date] | None:
        rows = self.contract_lives(exchange).get(contract, ())
        return rows[0] if len(rows) == 1 and None not in rows[0] else None

    def listed_contracts(self, exchange: str, begin: str, end: str, product: str = "") -> set:
        start, stop = datetime.date.fromisoformat(begin), datetime.date.fromisoformat(end)
        return {name for name, lives in self.contract_lives(exchange).items()
                if (not product or name.split("/")[1] == product)
                and any(first and last and first <= stop and last >= start for first, last in lives)}

    def contract_days(self, exchange: str, life: tuple, begin: str, end: str) -> list:
        listed, delisted = life
        begin = max(datetime.date.fromisoformat(begin), listed)
        end = min(datetime.date.fromisoformat(end), delisted)
        calendar = self.calendar(exchange)
        days = [(begin + datetime.timedelta(days=n)).isoformat() for n in range((end - begin).days + 1)]
        missing = [day for day in days if calendar.get(day) is None]
        if missing:
            raise ValueError(f"the calendar of {exchange} is incomplete on {spans(missing, days)}")
        return [day for day in days if calendar[day]]

    def price_increments(self, exchange: str, contract: str, days: list) -> dict:
        if exchange not in self.ticks:
            df = (
                self.warehouse.scan(self.version, "price_ticks", exchange=exchange)
                .filter(pl.col("exchange") == exchange)
                .select("product", "contract", "effective_from", "effective_until", "price_tick")
                .collect()
            )
            self.ticks[exchange] = list(df.iter_rows())
        product = contract.split("/")[1]
        values = {day: set() for day in days}
        for item_product, item_contract, begin, end, tick in self.ticks[exchange]:
            if item_contract != contract and not (item_contract is None and item_product == product):
                continue
            if begin is None or end is None or begin >= end:
                raise ValueError(f"invalid price tick interval of {contract} on {begin or days[0]}")
            covered = days[bisect_left(days, begin.isoformat()) : bisect_left(days, end.isoformat())]
            if not covered:
                continue
            if tick is None or tick <= 0:
                raise ValueError(f"invalid price tick of {contract} on {covered[0]}")
            tick_raw = raw(tick)
            for day in covered:
                values[day].add(tick_raw)
        result = {}
        for day, ticks in values.items():
            if len(ticks) != 1:
                problem = "missing" if not ticks else "conflicting"
                raise ValueError(f"{problem} price tick of {contract} on {day}")
            result[day] = next(iter(ticks))
        return result

    def costs(
        self,
        exchange: str,
        contract: str,
        days: list,
        fee_multiplier: Decimal = Decimal(1),
        margin_multiplier: Decimal = Decimal(1),
    ) -> list:
        """The contract's exchange margin and fees on each of `days` (ascending), from the
        version's settlement parameters, as the engine's dated costs. A fee the exchange
        published for no source stops the run instead of being replaced."""
        if self.daily_begin <= days[0] and days[-1] <= self.daily_end:
            if exchange not in self.settlements:
                begin_d = datetime.date.fromisoformat(self.daily_begin)
                end_d = datetime.date.fromisoformat(self.daily_end)
                df = (
                    self.warehouse.scan(
                        self.version,
                        "settlement",
                        exchange=exchange,
                        begin=self.daily_begin,
                        end=self.daily_end,
                    )
                    .filter((pl.col("exchange") == exchange) & pl.col("day").is_between(begin_d, end_d))
                    .select(
                        "contract",
                        pl.col("day").dt.strftime("%Y-%m-%d").alias("day"),
                        *((pl.col(c) * R).cast(pl.Int64).alias(c) for c in _SETTLEMENT_RAW_COLS),
                    )
                    .collect()
                )
                by_contract: dict[str, dict[str, tuple]] = {}
                if not df.is_empty():
                    for item_contract, day, *values in df.iter_rows():
                        by_contract.setdefault(item_contract, {})[day] = tuple(values)
                self.settlements[exchange] = by_contract
            published = self.settlements[exchange].get(contract, {})
        else:
            df = (
                self.warehouse.scan(
                    self.version, "settlement", exchange=exchange, begin=days[0], end=days[-1]
                )
                .filter(pl.col("contract") == contract)
                .select(
                    pl.col("day").dt.strftime("%Y-%m-%d").alias("day"),
                    *((pl.col(c) * R).cast(pl.Int64).alias(c) for c in _SETTLEMENT_RAW_COLS),
                )
                .collect()
            )
            published = {day: tuple(values) for day, *values in df.iter_rows()}
        schedule = []
        for day in days:
            values = published.get(day)
            if values is None:
                raise ValueError(f"no settlement parameters of {contract} on {day}")
            long_r, short_r, rate_r, per_lot_r, today_rate_r, today_per_lot_r = values
            if None in (long_r, short_r, rate_r, per_lot_r):
                raise ValueError(f"missing fees of {contract} on {day}")
            has_today = today_rate_r is not None and today_per_lot_r is not None
            # As COSTS names them, plus short_margin_rate: closing yesterday costs what opening does;
            # missing close-today fees stay None and fail only if a close-today trade occurs.
            # fee_multiplier scales commission fees; margin_multiplier scales margin rates (capped at 1).
            fee_per = _scale_fee_raw(per_lot_r, fee_multiplier)
            fee_rate = _scale_fee_raw(rate_r, fee_multiplier)
            costs = [
                0,
                fee_per,
                _scale_fee_raw(today_per_lot_r, fee_multiplier) if has_today else None,
                fee_per,
                _scale_margin_raw(long_r, margin_multiplier),
                fee_rate,
                _scale_fee_raw(today_rate_r, fee_multiplier) if has_today else None,
                fee_rate,
                _scale_margin_raw(short_r, margin_multiplier),
            ]
            if not schedule or schedule[-1]["values"] != costs:
                schedule.append(dict(effective_from=day, source="warehouse", values=costs))
        return schedule

    def multiplier(self, exchange: str, contract: str) -> Decimal:
        if contract not in self.multipliers:
            self.multipliers[contract] = self.read_multiplier(exchange, contract)
        return self.multipliers[contract]

    def read_multiplier(self, exchange: str, contract: str) -> Decimal:
        product = contract.split("/")[1]
        if exchange not in self.units:
            df = (
                self.warehouse.scan(self.version, "contracts", exchange=exchange)
                .filter(pl.col("exchange") == exchange)
                .select("contract", "multiplier", "per_unit", "trade_unit", "quote_unit")
                .unique()
                .collect()
            )
            units = {}
            for name, *row in df.iter_rows():
                units.setdefault(name, []).append(tuple(row))
            self.units[exchange] = units
        rows = self.units[exchange].get(contract)
        if not rows:
            raise ValueError(f"the contract table has no {contract}")
        if len(rows) > 1:
            raise ValueError(f"the contract table's units of {contract} differ between snapshots")
        scale, per_unit, trade_unit, quote_unit = rows[0]
        lots = quoted_lots(trade_unit, quote_unit)
        if per_unit is None or per_unit <= 0 or lots is None:
            raise ValueError(f"the contract table's units of {contract} cannot be read")
        result = (Decimal(1) if scale is None else Decimal(scale)) * Decimal(per_unit) * lots
        # Turnover of a delivery month includes lots that changed hands away from the
        # day's prices, so a day agrees within a twentieth, and most days must.
        implied = self.product(exchange, product)[contract].implied_multipliers(self.begin, self.end)
        agree = sum(abs(value / result - 1) <= Decimal("0.05") for value in implied)
        if agree * 2 < len(implied):
            median = sorted(implied)[len(implied) // 2]
            raise ValueError(
                f"the contract multiplier does not match the turnover of {contract}: "
                f"its days imply about {float(median):g}"
            )
        return result


def quoted_lots(trade_unit, quote_unit):
    """A lot in units of what the price is quoted per: one where the price is per
    the unit traded in or per no unit, two where it is per 500 kg of tonnes."""
    if not trade_unit or not quote_unit:
        return None
    if "/" not in quote_unit:
        return Decimal(1)
    per = quote_unit.split("/", 1)[1]
    if per == trade_unit:
        return Decimal(1)
    if per == "500千克" and trade_unit == "吨":
        return Decimal(2)
    return None


def spans(missing: list, days: list) -> str:
    """`missing` days as runs of consecutive `days`."""
    runs = []
    indices = {day: i for i, day in enumerate(days)}
    for day in missing:
        if runs and indices[day] == indices[runs[-1][-1]] + 1:
            runs[-1].append(day)
        else:
            runs.append([day])
    return ", ".join(
        run[0] if len(run) == 1 else f"{run[0]} to {run[-1]} ({len(run)} days)" for run in runs
    )


def contract_input(
    data: Data,
    config,
    contract: str,
    begin: str,
    end: str,
    prices_until: str = "",
    minute_until: str = "",
    sample_exclusions: list | None = None,
) -> ContractEntry:
    """After handover, missing prices matter only while the outgoing month is held."""
    exchange, product, _ = contract.split("/")
    month = data.product(exchange, product).get(contract)
    life = data.contract_life(exchange, contract)
    if life is None:
        raise ValueError(f"the contract table has no unique listed life of {contract}")
    days = data.contract_days(exchange, life, begin, end)
    rows_by_day = {day: month.row_raw(day) for day in days} if month is not None else {}
    def unavailable(missing, reason):
        if missing:
            message = f"{reason} on {spans(missing, days)}"
            if sample_exclusions is None:
                raise ValueError(message)
            sample_exclusions.append(message)

    unavailable([day for day in days if rows_by_day.get(day) is None], f"daily bars of {contract} are not stored")
    days = [day for day in days if rows_by_day.get(day) is not None]
    unavailable([day for day in days if rows_by_day[day][5] is None], f"settlement prices of {contract} are missing")
    days = [day for day in days if rows_by_day[day][5] is not None]
    unpriced = []
    if not config.minutes:
        missing = [
            day
            for day in days
            if rows_by_day[day][6] != 0
            and None in rows_by_day[day][1:5]
        ]
        unpriced = [day for day in missing if day > (prices_until or end)]
        missing = [day for day in missing if day <= (prices_until or end)]
        unavailable(missing, f"daily prices of {contract} are missing")
        unpriced_set = set(unpriced)
        days = [
            day
            for day in days
            if day not in unpriced_set and rows_by_day[day][0] and rows_by_day[day][4] is not None
        ]
    if not days and sample_exclusions is None:
        raise ValueError(f"no bars of {contract} fall inside the requested trading days")

    excluded = []
    minute_gaps = {} if config.minutes and sample_exclusions is not None else None
    coverage = dict(contract=contract, missing={}, zero_volume_minutes=0, unchecked_days=[])
    if config.minutes:
        scan_end = minute_until or end
        scan_days = [day for day in days if day <= scan_end] if scan_end < end else days
        bars_columns, oi_col, stored, excluded, coverage = chart.minute_coverage_columns(
            data.minute_raw_frame(contract, begin, scan_end),
            scan_days,
            config.minutes,
            contract,
            data.calendar(exchange),
            life[0],
            minute_gaps,
        )
        missing = [day for day in days if day not in stored and rows_by_day[day][6] != 0]
        unpriced = [day for day in missing if day > (prices_until or end)]
        missing = [day for day in missing if day <= (prices_until or end)]
        unavailable(missing, f"minutes of {contract} are not stored")
        day_list, bar_day_idx, ts_ns, *_ = bars_columns
        if ts_ns.size == 0 and sample_exclusions is None:
            raise ValueError(f"no stored minutes of {contract} fall inside the requested trading days")
        bar_days_sorted = sorted({day_list[i] for i in np.unique(bar_day_idx).tolist()})
    else:
        day_list = list(days)
        n_days = len(day_list)
        bar_day_idx = np.arange(n_days, dtype=np.int32)
        ts_ns = np.array([close_ns(d) for d in day_list], dtype=np.int64)
        op = np.array([rows_by_day[d][1] for d in day_list], dtype=np.int64)
        hi = np.array([rows_by_day[d][2] for d in day_list], dtype=np.int64)
        lo = np.array([rows_by_day[d][3] for d in day_list], dtype=np.int64)
        cl = np.array([rows_by_day[d][4] for d in day_list], dtype=np.int64)
        vo = np.array([rows_by_day[d][6] for d in day_list], dtype=np.int64)
        oi_col = np.array([rows_by_day[d][7] for d in day_list], dtype=np.float64)
        bars_columns = (day_list, bar_day_idx, ts_ns, op, hi, lo, cl, vo)
        bar_days_sorted = day_list
    settlements = month.settlements_raw(begin, end) if month is not None else []
    if config.costs is None:
        first_bar_day = bar_days_sorted[0]
        tick_days = sorted(set(bar_days_sorted) | {day for day, _ in settlements if day >= first_bar_day})
        increments = data.price_increments(exchange, contract, tick_days)
        initial = current = increments[first_bar_day]
        changes = []
        for day in tick_days[1:]:
            if increments[day] != current:
                current = increments[day]
                changes.append((day, current))
        costs = data.costs(
            exchange,
            contract,
            tick_days,
            config.fee_multiplier,
            getattr(config, "margin_multiplier", Decimal(1)),
        )
    else:
        # A replay that trades nothing prices every contract from its first day on.
        initial, changes = 1, []
        costs = [
            dict(
                effective_from=config.begin_day,
                source="replay",
                values=[raw(value) for value in config.costs],
            )
        ]
    price_limits = []
    for day in bar_days_sorted:
        row = rows_by_day[day]
        lower, upper = row[8], row[9]
        if lower is None and upper is None:
            continue
        if lower is None or upper is None:
            raise ValueError(f"incomplete price limits of {contract} on {day}")
        tick = increments[day] if config.costs is None else 1
        price_limits.append((day, _limit_units_raw(lower, tick), _limit_units_raw(upper, tick)))
    pit_exchange = data.pit_fundamentals(exchange)
    pit_col = pit_exchange.lookup_columns(product, day_list, bar_day_idx, ts_ns)
    return ContractEntry(
        venue=exchange,
        symbol=contract,
        price_increment=initial,
        quantity_increment=R,
        multiplier=raw(data.multiplier(exchange, contract)) if sample_exclusions is None else R,
        costs=costs,
        increments=changes,
        slippage_ticks=config.slippage_ticks,
        competing_flow_multiple=config.competing_flow_multiple,
        price_limits=price_limits,
        bars_columns=bars_columns,
        settlements=settlements,
        oi_column=oi_col,
        pit_column=pit_col,
        excluded=excluded,
        unpriced=unpriced,
        minute_coverage=coverage,
        minute_gaps=minute_gaps,
    )


def _first_open(entry, day):
    days, day_index, stamps, opens, *_ = entry["bars_columns"]
    session = bisect_left(days, day)
    i = day_index.searchsorted(session)
    if session < len(days) and days[session] == day and i < len(stamps) and day_index[i] == session:
        return stamps[i], int(opens[i])
    return None


def series_input(data: Data, config, exchange: str, product: str, *, leading_only: bool = False,
                 sample_exclusions: list | None = None):
    """The months of a product's traded dominant series and its rolls."""
    data.check_stored(exchange, allow_gaps=sample_exclusions is not None)
    product_months = data.product(exchange, product)
    calendar = data.calendar(exchange)
    previous = max((day for day, opened in calendar.items() if opened and day < config.begin_day), default="")
    anchor = previous if previous and any(m.has_day_in(previous, previous) for m in product_months.values()) else config.begin_day
    traded = {}
    months = []
    listed = data.listed_contracts(exchange, anchor, config.end_day, product)
    observed = {name for name, month in product_months.items() if month.has_day_in(anchor, config.end_day)}
    for contract in sorted(listed | observed):
        month = product_months.get(contract)
        life = data.contract_life(exchange, contract)
        if life is None:
            raise ValueError(f"the contract table has no unique listed life of {contract}")
        traded[contract] = month.bars(config.begin_day, config.end_day) if month else []
        settlement_map, oi_map = month.settlement_and_oi_raw(anchor, config.end_day) if month else ({}, {})
        months.append(
            dominant.Month(
                contract,
                contract.rsplit("/", 1)[1],
                settlement=settlement_map,
                open_interest=oi_map,
                last_bar=traded[contract][-1] if traded[contract] else "",
                delist_date=life[1].isoformat(), list_date=life[0].isoformat(),
            )
        )
    if not observed:
        raise ValueError(f"no daily observations of {exchange}/{product} from {anchor} to {config.end_day}")
    if len(months) < 2:
        raise ValueError("a dominant series requires at least two month contracts")
    first = max(anchor, min(min(m.settlement, default=config.end_day) for m in months))
    last = min(config.end_day, max(m.delist_date for m in months))
    days = sorted(day for day, opened in calendar.items() if opened and first <= day <= last)
    plan = dominant.plan(months, traded=True, hysteresis=config.roll_hysteresis, trading_days=days,
                         sample_exclusions=sample_exclusions)
    if not plan.segments:
        raise ValueError(f"no dominant month of {exchange}/{product} can be selected from {first} to {last}")
    # Precompute previous auction close only for months used as dominant or next-dominant.
    used_contracts = {months[seg.month].contract for seg in plan.segments} | {
        months[sub_idx].contract for sub_idx in plan.second.values()
    }
    prev_daily_close = {
        c_name: product_months[c_name].prev_auction_closes_raw() for c_name in used_contracts
    }
    sub_minute_arrays: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    if config.minutes:
        needed_days = {}
        for day, sub_idx in plan.second.items():
            if config.begin_day <= day <= config.end_day:
                needed_days.setdefault(months[sub_idx].contract, set()).add(day)
        for sub_contract, days_set in needed_days.items():
            _, sub_prod, sub_month = sub_contract.split("/")
            stored = sorted(
                d for d in days_set if data.version.has(f"minutes/{exchange}/{d}/{sub_prod}/{sub_month}")
            )
            if not stored:
                continue
            raw_frame = data.minute_raw_frame(sub_contract, stored[0], stored[-1])
            if not raw_frame.is_empty():
                raw_frame = raw_frame.filter(pl.col("day").is_in(stored))
            _, bar_end_ms, bar_close, bar_partial = chart.minute_bars_raw(
                raw_frame, config.minutes, sub_contract
            )
            keep = bar_partial == 0
            sub_ts = np.ascontiguousarray(bar_end_ms[keep] * 1_000_000, dtype=np.int64)
            sub_cl = np.ascontiguousarray(bar_close[keep], dtype=np.int64)
            sub_prev = np.zeros_like(sub_cl)
            if sub_cl.size > 1:
                pos_idx = np.where(sub_cl > 0, np.arange(sub_cl.size), -1)
                np.maximum.accumulate(pos_idx, out=pos_idx)
                prev_idx = pos_idx[:-1]
                sub_prev[1:] = np.where(prev_idx >= 0, sub_cl[prev_idx], 0)
            sub_minute_arrays[sub_contract] = (sub_ts, sub_cl, sub_prev)
    contracts, rolls = [], []
    far_contracts = {day: months[idx].contract for day, idx in plan.second.items()}
    inv_r = 1.0 / R
    for i, segment in enumerate(plan.segments):
        month = months[segment.month]
        # A paused strategy can keep the old month until it gives a new target.
        begin = segment.before if i else segment.begin
        next_begin = plan.segments[i + 1].begin if i + 1 < len(plan.segments) else ""
        # A month that hands over trades through its bar on or after the roll day, and the next.
        until = minute_until = ""
        if next_begin:
            bars = traded[month.contract]
            closed = bisect_left(bars, next_begin)
            until = bars[min(closed + 1, len(bars) - 1)] if closed < len(bars) else next_begin
            minute_until = until if leading_only else bars[min(closed + 4, len(bars) - 1)]
        contract_end = until if (leading_only and until) else config.end_day
        entry = contract_input(data, config, month.contract, begin, contract_end, until, minute_until, sample_exclusions)
        entry["roll_ratio"] = float(plan.ratios[i])
        if i:
            old, new = _first_open(contracts[-1], segment.begin), _first_open(entry, segment.begin)
            entry["handover_open_ratio"] = new[1] / old[1] if old and new and old[0] == new[0] and min(old[1], new[1]) > 0 else None
            if sample_exclusions is not None and entry["handover_open_ratio"] is None:
                sample_exclusions.append(f"unmatched roll openings of {month.contract} on {segment.begin}")
        entry["far_contracts"] = far_contracts
        entry["unavailable_days"] = plan.unavailable
        day_list, bar_day_idx, ts_ns, _op, _hi, _lo, close_raw, _vo = dict.__getitem__(entry, "bars_columns")
        n = int(ts_ns.size)
        ry_col = np.full(n, np.nan, dtype=np.float64)
        fc_col = np.full(n, np.nan, dtype=np.float64)
        nr_col = np.full(n, np.nan, dtype=np.float64)
        fr_col = np.full(n, np.nan, dtype=np.float64)
        if n > 0:
            day_active = np.array(
                [(d >= segment.begin and (not next_begin or d < next_begin)) for d in day_list],
                dtype=bool,
            )
            active = day_active[bar_day_idx]
            if np.any(active):
                if config.minutes:
                    prev_near = np.zeros(n, dtype=np.int64)
                    if n > 1:
                        pos_idx = np.where(close_raw > 0, np.arange(n), -1)
                        np.maximum.accumulate(pos_idx, out=pos_idx)
                        prev_idx = pos_idx[:-1]
                        prev_near[1:] = np.where(prev_idx >= 0, close_raw[prev_idx], 0)
                else:
                    near_prev_daily = prev_daily_close.get(month.contract, {})
                    near_prev_by_day = np.array([near_prev_daily.get(d) or 0 for d in day_list], dtype=np.int64)
                    prev_near = near_prev_by_day[bar_day_idx]
                nr_col[active] = dominant.simple_return_array(close_raw[active], prev_near[active])

                day_sub = np.array(
                    [plan.second.get(d, -1) if day_active[d_i] else -1 for d_i, d in enumerate(day_list)],
                    dtype=np.int32,
                )
                bar_sub = day_sub[bar_day_idx]
                for sub_idx in np.unique(bar_sub[bar_sub >= 0]).tolist():
                    sub_month = months[sub_idx]
                    sub_mask = (bar_sub == sub_idx) & (close_raw > 0)
                    if not np.any(sub_mask):
                        continue
                    if config.minutes:
                        sub_arrs = sub_minute_arrays.get(sub_month.contract)
                        if sub_arrs is None or sub_arrs[0].size == 0:
                            continue
                        sub_ts, sub_cl_all, sub_prev_all = sub_arrs
                        target_ts = ts_ns[sub_mask]
                        pos = np.searchsorted(sub_ts, target_ts)
                        clamped = np.minimum(pos, sub_ts.size - 1)
                        matched = (pos < sub_ts.size) & (sub_ts[clamped] == target_ts) & (sub_cl_all[clamped] > 0)
                        if not np.any(matched):
                            continue
                        bar_indices = np.flatnonzero(sub_mask)[matched]
                        sub_indices = clamped[matched]
                        sub_cl = sub_cl_all[sub_indices]
                        sub_pr = sub_prev_all[sub_indices]
                    else:
                        sub_daily_obj = product_months[sub_month.contract]
                        sub_prev_map = prev_daily_close.get(sub_month.contract, {})
                        sub_cl_by_day = np.array(
                            [sub_daily_obj.auction_close_raw(d) or 0 for d in day_list], dtype=np.int64
                        )
                        sub_pr_by_day = np.array(
                            [sub_prev_map.get(d) or 0 for d in day_list], dtype=np.int64
                        )
                        all_idx = np.flatnonzero(sub_mask)
                        d_idx_sel = bar_day_idx[all_idx]
                        sub_cl_cand = sub_cl_by_day[d_idx_sel]
                        ok = sub_cl_cand > 0
                        if not np.any(ok):
                            continue
                        bar_indices = all_idx[ok]
                        sub_cl = sub_cl_cand[ok]
                        sub_pr = sub_pr_by_day[d_idx_sel[ok]]
                    fc_col[bar_indices] = sub_cl * inv_r
                    ry_col[bar_indices] = dominant.roll_yield_array(
                        close_raw[bar_indices], sub_cl, month.delivery_month, sub_month.delivery_month
                    )
                    fr_col[bar_indices] = dominant.simple_return_array(sub_cl, sub_pr)
        entry["roll_yield_column"] = ry_col if np.isfinite(ry_col).any() else None
        entry["far_close_column"] = fc_col if np.isfinite(fc_col).any() else None
        entry["near_return_column"] = nr_col if np.isfinite(nr_col).any() else None
        entry["far_return_column"] = fr_col if np.isfinite(fr_col).any() else None
        contracts.append(entry)
        rolls.append((segment.begin, i))
    return contracts, rolls


def prepare(data: Data, config, *, leading_only: bool = False, sample_exclusions: list | None = None):
    """The engine's contracts and series, and for each symbol the index of its
    first contract in them. Each contract is marked with the symbol it trades for."""
    contracts, series, first = [], [], {}
    with data.warehouse:
        counts = {}
        for symbol in config.symbols:
            parts = symbol.split("/")
            if len(parts) in (2, 3):
                counts.setdefault(parts[0], set()).add(parts[1])
        for exchange, products in counts.items():
            if len(products) > 1:
                data.load_exchange(exchange)
        for symbol in config.symbols:
            parts = symbol.split("/")
            first[symbol] = start = len(contracts)
            if len(parts) == 3:
                contracts.append(contract_input(data, config, symbol, config.begin_day, config.end_day,
                                                sample_exclusions=sample_exclusions))
            elif len(parts) == 2:
                months, rolls = series_input(data, config, *parts, leading_only=leading_only,
                                            sample_exclusions=sample_exclusions)
                offset = len(contracts)
                contracts.extend(months)
                series.append([(day, offset + index) for day, index in rolls])
            else:
                raise ValueError(f"a symbol is EXCHANGE/product/YYYY-MM or EXCHANGE/product: {symbol}")
            for item in contracts[start:]:
                item["run_symbol"] = symbol
    return contracts, series, first


def open_data(directory: Path, config) -> Data:
    """The admitted version of the research dataset."""
    if not config.dataset_version:
        raise ValueError("research inputs must name the admitted dataset version")
    return Data(Dataset(directory), config.begin_day, config.end_day, version=config.dataset_version)


def stored_span(found: dict, symbols, minutes: bool) -> tuple[str, str]:
    table = "minutes" if minutes else "daily"
    firsts, lasts = [], []
    for symbol in symbols:
        matched = [
            found[c][table]
            for c in found
            if table in found[c]
            and (c == symbol if symbol.count("/") == 2 else c.startswith(f"{symbol}/"))
        ]
        if not matched:
            raise ValueError(f"no stored {table} bars for {symbol}")
        firsts.append(min(item[0] for item in matched))
        lasts.append(max(item[1] for item in matched))
    overlap_first, overlap_last = max(firsts), min(lasts)
    if overlap_first <= overlap_last:
        return overlap_first, overlap_last
    return min(firsts), max(lasts)
