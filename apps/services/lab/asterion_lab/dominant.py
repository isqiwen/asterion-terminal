"""Dominant series of a product, from the warehouse's daily bars.

Its three parts are declared separately:

- roll basis: the largest open interest on the previous trading day, among the
  listed, unexpired months with a previous settlement; never back to an earlier
  month;
- roll timing: a change takes effect on the next trading day, so the first day
  belongs to no month;
- adjustment: none, or ratio back-adjustment - each earlier month's prices are
  scaled by new over old settlement on the day before every roll after it, the
  last month keeps its prices.

Ratios and factors are exact decimals with eight places, rounded half up, as
the C++ Decimal computes them. It fails rather than guesses.
"""
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
import math

import numpy as np

PLACES = Decimal("0.00000001")
_SCALE_F64 = 100_000_000.0


def rounded(value: Decimal) -> Decimal:
    return value.quantize(PLACES, rounding=ROUND_HALF_UP)


def _round8_f64(values: np.ndarray) -> np.ndarray:
    scaled = np.floor(np.abs(values) * _SCALE_F64 + 0.5 + 1e-12)
    return np.copysign(scaled, values) / _SCALE_F64


def delivery_months(delivery_month: str) -> int:
    year, month = delivery_month.split("-")
    return int(year) * 12 + int(month)


def annualized_roll_yield(
    near_price: Decimal | int,
    far_price: Decimal | int,
    near_month: str,
    far_month: str,
) -> Decimal:
    """Annualized log roll yield 12 * ln(near / far) / delta_months (positive in backwardation)."""
    gap = delivery_months(far_month) - delivery_months(near_month)
    if gap <= 0 or near_price <= 0 or far_price <= 0:
        raise ValueError("roll yield requires positive prices and ascending delivery months")
    value = 12.0 * math.log(float(near_price) / float(far_price)) / gap
    return rounded(Decimal(f"{value:.12f}"))


def simple_return(current: Decimal | int, previous: Decimal | int) -> Decimal | None:
    """Single-bar simple return `(current - previous) / previous` in 8-decimal fixed point."""
    if previous <= 0 or current <= 0:
        return None
    return rounded((Decimal(current) - Decimal(previous)) / Decimal(previous))


def simple_return_array(current: np.ndarray, previous: np.ndarray) -> np.ndarray:
    """Vectorized 8-decimal single-bar simple return; NaN where either input is non-positive."""
    cur = np.asarray(current, dtype=np.float64)
    prev = np.asarray(previous, dtype=np.float64)
    out = np.full(cur.shape, np.nan, dtype=np.float64)
    valid = (cur > 0.0) & (prev > 0.0)
    if np.any(valid):
        out[valid] = _round8_f64((cur[valid] - prev[valid]) / prev[valid])
    return out


def roll_yield_array(
    near_price: np.ndarray,
    far_price: np.ndarray,
    near_month: str,
    far_month: str,
) -> np.ndarray:
    """Vectorized 8-decimal annualized log roll yield; NaN where either price is non-positive."""
    gap = delivery_months(far_month) - delivery_months(near_month)
    if gap <= 0:
        raise ValueError("roll yield requires ascending delivery months")
    near = np.asarray(near_price, dtype=np.float64)
    far = np.asarray(far_price, dtype=np.float64)
    out = np.full(near.shape, np.nan, dtype=np.float64)
    valid = (near > 0.0) & (far > 0.0)
    if np.any(valid):
        out[valid] = _round8_f64(12.0 * np.log(near[valid] / far[valid]) / gap)
    return out


def term_fields(
    near_close: Decimal | int | None,
    prev_near: Decimal | int | None,
    sub_close: Decimal | int | None,
    prev_sub: Decimal | int | None,
    near_month: str,
    sub_month: str = "",
) -> dict[str, Decimal]:
    """Shared single-bar term-structure fields (`near_return`, `far_close`, `roll_yield`, `far_return`)."""
    out: dict[str, Decimal] = {}
    if near_close is None or near_close <= 0:
        return out
    if prev_near is not None and prev_near > 0:
        nr = simple_return(near_close, prev_near)
        if nr is not None:
            out["near_return"] = nr
    if sub_close is not None and sub_close > 0 and sub_month:
        out["far_close"] = Decimal(sub_close)
        out["roll_yield"] = annualized_roll_yield(near_close, sub_close, near_month, sub_month)
        if prev_sub is not None and prev_sub > 0:
            fr = simple_return(sub_close, prev_sub)
            if fr is not None:
                out["far_return"] = fr
    return out


@dataclass
class Month:
    contract: str
    delivery_month: str
    settlement: dict = field(default_factory=dict)  # day -> Decimal
    open_interest: dict = field(default_factory=dict)
    last_bar: str = ""  # last day it traded; a traded series needs it from the roll on
    delist_date: str = ""  # exchange delist date when known; avoids looking past the window
    list_date: str = ""


@dataclass
class Segment:
    month: int
    begin: str
    before: str
    factor: Decimal = Decimal(1)


@dataclass
class Plan:
    days: list
    segments: list
    ratios: list  # of each segment's roll; 1 for the first
    second: dict = field(default_factory=dict)  # day -> next-dominant month index
    unavailable: set = field(default_factory=set)


def day_segments(plan_result: Plan, months: list) -> dict[str, tuple[int, str]]:
    """Map each active trading day of `plan_result` to `(segment_index, contract)`."""
    result: dict[str, tuple[int, str]] = {}
    for seg_idx, seg in enumerate(plan_result.segments):
        end_bound = (
            plan_result.segments[seg_idx + 1].begin
            if seg_idx + 1 < len(plan_result.segments)
            else ""
        )
        contract = months[seg.month].contract
        for day in plan_result.days:
            if day >= seg.begin and (not end_bound or day < end_bound):
                result[day] = (seg_idx, contract)
    return result


def plan(months: list, traded: bool, end: str = "", hysteresis: Decimal = Decimal(0), *,
         trading_days=None, sample_exclusions: list | None = None) -> Plan:
    if hysteresis < 0:
        raise ValueError("dominant roll hysteresis must be non-negative")
    for i in range(1, len(months)):
        if months[i].delivery_month <= months[i - 1].delivery_month:
            raise ValueError("a dominant series lists each month once, in delivery order")
    days = (list(trading_days) if trading_days is not None else
            sorted({day for month in months for day in month.settlement if not end or day <= end}))
    if len(days) < 2:
        raise ValueError("a dominant series requires at least two trading days")
    segments, ratios, second, unavailable = [], [], {}, set()
    roll_threshold = Decimal(1) + hysteresis
    for d in range(1, len(days)):
        day, previous = days[d], days[d - 1]
        first = segments[-1].month if segments else 0
        if not segments and sum(m.list_date <= day and (not m.delist_date or day <= m.delist_date)
                                for m in months) < 2:
            if sample_exclusions is not None:
                sample_exclusions.append(f"fewer than two listed months on {day}")
            continue
        chosen = ending = None
        current_eligible = False
        eligible = [m for m in range(first, len(months))
                    if previous in months[m].open_interest and previous in months[m].settlement
                    and months[m].list_date <= previous
                    and (not months[m].delist_date or day <= months[m].delist_date)]
        for m in eligible:
            interest = months[m].open_interest[previous]
            if traded and day == months[m].delist_date and any(
                j > m and months[j].delist_date > day for j in eligible
            ):
                ending = m
                continue
            if segments and m == first:
                current_eligible = True
            if chosen is None or interest > months[chosen].open_interest[previous]:
                chosen = m
        if (
            segments
            and current_eligible
            and chosen is not None
            and chosen != first
            and hysteresis > 0
            and months[chosen].open_interest[previous] <= months[first].open_interest[previous] * roll_threshold
        ):
            chosen = first
        if chosen is None:
            apart = f", apart from {months[ending].contract} on its last day" if ending is not None else ""
            reason = f"no listed month on {day} has settlement and open interest on {previous}{apart}"
            if sample_exclusions is None:
                raise ValueError(reason)
            sample_exclusions.append(reason)
            unavailable.add(day)
            continue
        sub = max((m for m in eligible if m > chosen),
                  key=lambda m: months[m].open_interest[previous], default=None)
        if sub is not None:
            second[day] = sub
        if segments and chosen == segments[-1].month:
            continue
        ratio = Decimal(1)
        if segments:
            old, new = months[segments[-1].month], months[chosen]
            # What is held of it is closed on its next bar: it needs one.
            if traded and sample_exclusions is None and old.last_bar < day:
                raise ValueError(f"the outgoing month has no bars from the roll day on: "
                                 f"{old.contract} from {day}")
            if previous not in old.settlement or previous not in new.settlement:
                reason = f"the roll lacks both settlement prices on the previous day: {old.contract} on {day}"
                if sample_exclusions is None:
                    raise ValueError(reason)
                sample_exclusions.append(reason)
                unavailable.add(day)
                continue
            ratio = rounded(Decimal(new.settlement[previous]) / Decimal(old.settlement[previous]))
            if ratio <= 0:
                raise ValueError(f"invalid roll adjustment ratio on {day}")
        segments.append(Segment(chosen, day, previous))
        ratios.append(ratio)
    for i in range(len(segments) - 1, 0, -1):
        segments[i - 1].factor = rounded(segments[i].factor * ratios[i])
    return Plan(days, segments, ratios, second, unavailable)
