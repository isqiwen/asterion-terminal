"""Point-in-time (PIT) alignment for exchange fundamental and member-position tables.

Exchange post-close reports (warehouse_receipts, member_positions, inventory)
dated `report_day` are compiled after the exchange's daytime close (15:15 Beijing
for CFFEX treasury futures, 15:00 Beijing for commodity exchanges). When a source
records `published_ms`, visibility starts at `max(published_ms, close + 1ms)`.
When `published_ms` is absent, visibility falls back to a conservative per-exchange
post-close release cutoff (18:00 Beijing, after exchange settlement compilation and
before the 21:00 night session open), preventing same-day intraday or CFFEX 15:15
lookahead while keeping next-day daily and night-session bars consistent.
"""
from bisect import bisect_right
import datetime
import functools
import math

import numpy as np
import polars as pl

_EPOCH_ORDINAL = 719163
_BEIJING_OFFSET_MS = 8 * 3_600_000
_SUMMARY_PATTERN = "合计|总计|小计"
_DAILY_MAX_AGE_DAYS = 14
_WEEKLY_MAX_AGE_DAYS = 21

# Daytime market close (Beijing hour, minute) per exchange.
EXCHANGE_CLOSE_BEIJING: dict[str, tuple[int, int]] = {
    "SHFE": (15, 0),
    "INE": (15, 0),
    "DCE": (15, 0),
    "CZCE": (15, 0),
    "GFEX": (15, 0),
    "CFFEX": (15, 15),
}

# Conservative default post-close release cutoff (Beijing hour, minute) when `published_ms` is absent.
DEFAULT_RELEASE_BEIJING: dict[tuple[str, str], tuple[int, int]] = {
    (exchange, table): (18, 0)
    for exchange in EXCHANGE_CLOSE_BEIJING
    for table in ("warehouse_receipts", "member_positions", "inventory")
}
_FALLBACK_RELEASE_BEIJING = (18, 0)


@functools.lru_cache(maxsize=8192)
def _day_ordinal(day: str) -> int:
    return datetime.date.fromisoformat(day).toordinal()


def _beijing_ms(day: datetime.date, hour: int, minute: int) -> int:
    utc_midnight_ms = (day.toordinal() - _EPOCH_ORDINAL) * 86_400_000
    return utc_midnight_ms + (hour * 60 + minute) * 60_000 - _BEIJING_OFFSET_MS


def _close_ms(day: datetime.date, exchange: str = "") -> int:
    hour, minute = EXCHANGE_CLOSE_BEIJING.get(exchange, (15, 0))
    return _beijing_ms(day, hour, minute)


def available_ms(day: datetime.date, published_ms, exchange: str = "", table: str = "") -> int:
    post_close = _close_ms(day, exchange) + 1
    if published_ms is None:
        hour, minute = DEFAULT_RELEASE_BEIJING.get((exchange, table), _FALLBACK_RELEASE_BEIJING)
        return max(_beijing_ms(day, hour, minute), post_close)
    return max(int(published_ms), post_close)


_available_ms = available_ms


def _is_summary_expr(*columns: str) -> pl.Expr:
    expr = pl.lit(False)
    for col in columns:
        expr = expr | pl.col(col).str.contains(_SUMMARY_PATTERN).fill_null(False)
    return expr


def _load_detail_or_summary_timeline(
    warehouse, version, table: str, exchange: str, lookback: str, end: str,
    value_col: str, label_cols: tuple[str, ...],
) -> dict:
    if not any(version.keys(table, exchange=exchange, begin=lookback, end=end)):
        return {}
    begin_d, end_d = datetime.date.fromisoformat(lookback), datetime.date.fromisoformat(end)
    val = pl.col(value_col).cast(pl.Float64)
    valid = val.is_not_null() & val.is_finite()
    is_sum = _is_summary_expr(*label_cols)
    df = (
        warehouse.scan(version, table, exchange=exchange, begin=lookback, end=end)
        .filter((pl.col("exchange") == exchange) & pl.col("day").is_between(begin_d, end_d))
        .select(
            "product",
            "day",
            pl.col("published_ms"),
            pl.when(valid & ~is_sum).then(val).alias("_detail"),
            pl.when(valid & is_sum).then(val).alias("_summary"),
        )
        .group_by(["product", "day"])
        .agg(
            pl.col("_detail").count().alias("n_detail"),
            pl.col("_detail").sum().alias("detail_sum"),
            pl.col("_summary").count().alias("n_summary"),
            pl.col("_summary").sum().alias("summary_sum"),
            pl.col("published_ms").max().alias("pub_ms"),
        )
        .filter((pl.col("n_detail") > 0) | (pl.col("n_summary") > 0))
        .collect()
    )
    records: dict[str, list] = {}
    for product, day, n_detail, detail_sum, _n_summary, summary_sum, pub_ms in df.iter_rows():
        total = float(detail_sum) if n_detail > 0 else float(summary_sum)
        records.setdefault(product, []).append(
            (available_ms(day, pub_ms, exchange=exchange, table=table), day.toordinal(), total)
        )
    return _build_timeline(records)


def _build_timeline(records: dict) -> dict:
    """Turn `{product: [(available_ms, day_ord, payload), ...]}` into bisect-ready timelines."""
    out = {}
    for product, items in records.items():
        items.sort(key=lambda item: (item[0], item[1]))
        # Keep the latest report_day if multiple reports share an identical available_ms.
        deduped = []
        for avail, day_ord, payload in items:
            if deduped and deduped[-1][0] == avail:
                deduped[-1] = (avail, day_ord, payload)
            else:
                deduped.append((avail, day_ord, payload))
        out[product] = (
            [item[0] for item in deduped],
            [item[1] for item in deduped],
            [item[2] for item in deduped],
        )
    return out


class ExchangePit:
    """PIT fundamental timelines for one exchange over a date window."""

    def __init__(self, receipts: dict, members: dict, inventory: dict):
        self._receipts = receipts
        self._members = members
        self._inventory = inventory

    def empty(self) -> bool:
        return not (self._receipts or self._members or self._inventory)

    def lookup(self, product: str, bar_day: str, bar_end_ms: int) -> tuple[float, float, float, float]:
        """Return `(receipt_volume, member_long, member_short, inventory_total)` visible at `(bar_day, bar_end_ms)`."""
        if self.empty():
            return math.nan, math.nan, math.nan, math.nan
        day_ord = _day_ordinal(bar_day)
        receipt = self._latest(self._receipts, product, day_ord, bar_end_ms, _DAILY_MAX_AGE_DAYS)
        member = self._latest(self._members, product, day_ord, bar_end_ms, _DAILY_MAX_AGE_DAYS)
        inv = self._latest(self._inventory, product, day_ord, bar_end_ms, _WEEKLY_MAX_AGE_DAYS)
        m_long, m_short = member if member is not None else (math.nan, math.nan)
        return (
            receipt if receipt is not None else math.nan,
            m_long,
            m_short,
            inv if inv is not None else math.nan,
        )

    def lookup_columns(
        self,
        product: str,
        day_list: list[str],
        bar_day_idx: np.ndarray,
        ts_ns: np.ndarray,
    ) -> np.ndarray | None:
        """Vectorized `(N, 4)` float64 lookup `(receipt, member_long, member_short, inventory)`; None when all NaN."""
        n = int(ts_ns.size)
        if n == 0 or self.empty():
            return None
        r_tl = self._receipts.get(product)
        m_tl = self._members.get(product)
        i_tl = self._inventory.get(product)
        if r_tl is None and m_tl is None and i_tl is None:
            return None
        unique_ords = np.array([_day_ordinal(d) for d in day_list], dtype=np.int32)
        bar_day_ords = unique_ords[bar_day_idx]
        bar_end_ms = ts_ns // 1_000_000
        out = np.full((n, 4), np.nan, dtype=np.float64)
        if r_tl is not None:
            out[:, 0] = self._latest_scalar_col(r_tl, bar_day_ords, bar_end_ms, _DAILY_MAX_AGE_DAYS)
        if m_tl is not None:
            ml, ms = self._latest_pair_col(m_tl, bar_day_ords, bar_end_ms, _DAILY_MAX_AGE_DAYS)
            out[:, 1] = ml
            out[:, 2] = ms
        if i_tl is not None:
            out[:, 3] = self._latest_scalar_col(i_tl, bar_day_ords, bar_end_ms, _WEEKLY_MAX_AGE_DAYS)
        return out if np.isfinite(out).any() else None

    @staticmethod
    def _latest_scalar_col(timeline: tuple, bar_day_ords: np.ndarray, bar_end_ms: np.ndarray, max_age_days: int):
        times, day_ords, payloads = timeline
        out = np.full(bar_end_ms.shape, np.nan, dtype=np.float64)
        if not times:
            return out
        t_arr = np.asarray(times, dtype=np.int64)
        d_arr = np.asarray(day_ords, dtype=np.int32)
        p_arr = np.asarray(payloads, dtype=np.float64)
        idx = np.searchsorted(t_arr, bar_end_ms, side="right") - 1
        clamped = np.maximum(idx, 0)
        valid = (idx >= 0) & ((bar_day_ords - d_arr[clamped]) <= max_age_days)
        if np.any(valid):
            out[valid] = p_arr[clamped[valid]]
        return out

    @staticmethod
    def _latest_pair_col(timeline: tuple, bar_day_ords: np.ndarray, bar_end_ms: np.ndarray, max_age_days: int):
        times, day_ords, payloads = timeline
        out_l = np.full(bar_end_ms.shape, np.nan, dtype=np.float64)
        out_s = np.full(bar_end_ms.shape, np.nan, dtype=np.float64)
        if not times:
            return out_l, out_s
        t_arr = np.asarray(times, dtype=np.int64)
        d_arr = np.asarray(day_ords, dtype=np.int32)
        p_arr = np.asarray(payloads, dtype=np.float64)
        idx = np.searchsorted(t_arr, bar_end_ms, side="right") - 1
        clamped = np.maximum(idx, 0)
        valid = (idx >= 0) & ((bar_day_ords - d_arr[clamped]) <= max_age_days)
        if np.any(valid):
            sel = clamped[valid]
            out_l[valid] = p_arr[sel, 0]
            out_s[valid] = p_arr[sel, 1]
        return out_l, out_s

    def latest_snapshot(self, product: str) -> dict | None:
        """Latest available PIT fundamental entries for `product` across receipts, members and inventory."""
        if self.empty():
            return None
        out: dict = {}
        r_tl = self._receipts.get(product)
        if r_tl and r_tl[0] and math.isfinite(r_tl[2][-1]):
            out["receipt"] = (
                int(r_tl[0][-1]),
                datetime.date.fromordinal(int(r_tl[1][-1])).isoformat(),
                float(r_tl[2][-1]),
            )
        m_tl = self._members.get(product)
        if m_tl and m_tl[0]:
            ml, ms = m_tl[2][-1]
            if math.isfinite(ml) or math.isfinite(ms):
                out["member"] = (
                    int(m_tl[0][-1]),
                    datetime.date.fromordinal(int(m_tl[1][-1])).isoformat(),
                    float(ml) if math.isfinite(ml) else None,
                    float(ms) if math.isfinite(ms) else None,
                )
        i_tl = self._inventory.get(product)
        if i_tl and i_tl[0] and math.isfinite(i_tl[2][-1]):
            out["inventory"] = (
                int(i_tl[0][-1]),
                datetime.date.fromordinal(int(i_tl[1][-1])).isoformat(),
                float(i_tl[2][-1]),
            )
        return out or None

    @staticmethod
    def _latest(table: dict, product: str, day_ord: int, bar_end_ms: int, max_age_days: int):
        timeline = table.get(product)
        if timeline is None:
            return None
        times, day_ords, payloads = timeline
        idx = bisect_right(times, bar_end_ms) - 1
        if idx < 0:
            return None
        if day_ord - day_ords[idx] > max_age_days:
            return None
        return payloads[idx]


EMPTY_PIT = ExchangePit({}, {}, {})


def load_exchange_pit(warehouse, version, exchange: str, begin: str, end: str) -> ExchangePit:
    """Load PIT fundamentals for `exchange` over `[begin - 30d, end]`.

    Skips querying any table absent from the pinned version so price-only
    datasets incur zero extra Parquet scans.
    """
    first = datetime.date.fromisoformat(begin)
    lookback = (first - min(datetime.timedelta(days=30), first - datetime.date.min)).isoformat()

    receipts = _load_detail_or_summary_timeline(
        warehouse, version, "warehouse_receipts", exchange, lookback, end, "volume", ("warehouse", "area")
    )

    members_raw: dict[str, list] = {}
    if any(version.keys("member_positions", exchange=exchange, begin=lookback, end=end)):
        begin_d, end_d = datetime.date.fromisoformat(lookback), datetime.date.fromisoformat(end)
        lp = pl.col("long_position").cast(pl.Float64)
        sp = pl.col("short_position").cast(pl.Float64)
        lp_ok = pl.when(lp.is_not_null() & lp.is_finite()).then(lp)
        sp_ok = pl.when(sp.is_not_null() & sp.is_finite()).then(sp)
        is_prod = pl.col("contract").is_null() | (pl.col("contract") == "")
        df = (
            warehouse.scan(version, "member_positions", exchange=exchange, begin=lookback, end=end)
            .filter(
                (pl.col("exchange") == exchange)
                & pl.col("day").is_between(begin_d, end_d)
                & pl.col("member").is_not_null()
                & (pl.col("member") != "")
                & ~_is_summary_expr("member")
            )
            .select(
                "product",
                "day",
                is_prod.alias("_is_prod"),
                pl.col("published_ms"),
                lp_ok.alias("_lp"),
                sp_ok.alias("_sp"),
            )
            .group_by(["product", "day"])
            .agg(
                pl.col("_is_prod").any().alias("has_prod"),
                pl.when(pl.col("_is_prod")).then(pl.col("_lp")).count().alias("p_nl"),
                pl.when(pl.col("_is_prod")).then(pl.col("_lp")).sum().alias("p_l"),
                pl.when(pl.col("_is_prod")).then(pl.col("_sp")).count().alias("p_ns"),
                pl.when(pl.col("_is_prod")).then(pl.col("_sp")).sum().alias("p_s"),
                pl.when(pl.col("_is_prod")).then(pl.col("published_ms")).max().alias("p_pub"),
                pl.col("_lp").count().alias("a_nl"),
                pl.col("_lp").sum().alias("a_l"),
                pl.col("_sp").count().alias("a_ns"),
                pl.col("_sp").sum().alias("a_s"),
                pl.col("published_ms").max().alias("a_pub"),
            )
            .collect()
        )
        for product, day, has_prod, p_nl, p_l, p_ns, p_s, p_pub, a_nl, a_l, a_ns, a_s, a_pub in df.iter_rows():
            nl, l_sum, ns, s_sum, pub = (
                (p_nl, p_l, p_ns, p_s, p_pub) if has_prod else (a_nl, a_l, a_ns, a_s, a_pub)
            )
            if nl == 0 and ns == 0:
                continue
            avail = available_ms(day, pub, exchange=exchange, table="member_positions")
            members_raw.setdefault(product, []).append((
                avail,
                day.toordinal(),
                (float(l_sum) if nl > 0 else math.nan, float(s_sum) if ns > 0 else math.nan),
            ))

    inventory = _load_detail_or_summary_timeline(
        warehouse, version, "inventory", exchange, lookback, end, "total", ("area", "warehouse")
    )

    return ExchangePit(receipts, _build_timeline(members_raw), inventory)
