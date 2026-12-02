"""A small warehouse for lab's tests: SHFE/rb with two months over 30 weekdays.

The end-to-end tests write it into the test Warehouse's data directory as its
research dataset:
python3 -I -B warehouse_fixture.py <lab-source> <market-data-directory>
"""
import datetime
from decimal import Decimal
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path[:0] = [sys.argv.pop(1), str(Path(__file__).parent)]
from warehouse_writer import Warehouse  # noqa: E402
from asterion_lab.warehouse import SCHEMAS  # noqa: E402

FIRST = datetime.date(2026, 1, 5)


def weekdays(count):
    days, day = [], FIRST
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day += datetime.timedelta(days=1)
    return days


DAYS = weekdays(30)


def daily(contract, day, close, interest, auction=True, lower_limit=None, upper_limit=None):
    exchange, product, _ = contract.split("/")
    close = Decimal(close)
    return dict(exchange=exchange, product=product, contract=contract, day=day.isoformat(),
                open=close if auction else None, high=close + 15 if auction else None,
                low=close - 15 if auction else None, close=close if auction else None,
                settlement=close, previous_close=None, previous_settlement=None,
                volume=Decimal(100), amount=Decimal(100) * close * 10, open_interest=Decimal(interest),
                open_interest_change=None, delivery_settlement=None,
                lower_limit=None if lower_limit is None else Decimal(lower_limit),
                upper_limit=None if upper_limit is None else Decimal(upper_limit))


def contract_row(contract):
    exchange, product, month = contract.split("/")
    return dict(exchange=exchange, contract=contract, product=product, delivery_month=month,
                source_instrument=contract, name=contract, list_date="2025-01-02",
                delist_date="2026-12-15", last_delivery_date=None, multiplier=Decimal(10),
                per_unit=Decimal(1), trade_unit="吨", quote_unit="元/吨",
                tick_description="1元/吨", delivery_description="", trading_hours="")


def price_tick(contract, value="1", begin=None, end=None, source="https://example.test/tick-notice"):
    exchange, product, _ = contract.split("/")
    return dict(exchange=exchange, product=product, contract=contract,
                effective_from=begin or DAYS[0].isoformat(),
                effective_until=end or (DAYS[-1] + datetime.timedelta(days=1)).isoformat(),
                price_tick=Decimal(value), source_url=source)


def settlement(contract, day, fee="3", today_fee="3", margin="0.1", short_margin=None):
    exchange, product, _ = contract.split("/")
    def rate(value):
        return Decimal(value) if value else None
    return dict(exchange=exchange, product=product, contract=contract, day=day.isoformat(),
                long_margin_rate=rate(margin),
                short_margin_rate=rate(margin if short_margin is None else short_margin),
                fee_rate=Decimal(0), fee_per_lot=rate(fee),
                close_today_fee_rate=Decimal(0) if today_fee else None,
                close_today_fee_per_lot=rate(today_fee))


def closes(count):
    """Up for a while, then down, each leg with pullbacks: rules that follow a
    trend take a side, and a price decided at a close comes back to fill."""
    result, close = [], 3000
    for i in range(count):
        rising = i < count // 2
        close += (30 if i % 2 == 0 else -10) * (1 if rising else -1)
        result.append(close)
    return result


def warehouse(directory: Path, *, fundamentals=False, rising=False, missing_settlement=False):
    """SHFE/rb with two months: 2605 most held until day 15, then 2610."""
    rows = []
    prices = [3000 + 10*i for i in range(len(DAYS))] if rising else closes(len(DAYS))
    for i, (day, close) in enumerate(zip(DAYS, prices)):
        near_dominant = rising or i < 15
        rows.append(daily("SHFE/rb/2026-05", day, close, 1000 if near_dominant else 100))
        rows.append(daily("SHFE/rb/2026-10", day, close + 20, 500 if near_dominant else 2000))
    writer = Warehouse(directory).writer()
    writer.partitions.clear()
    calendar_days = [FIRST + datetime.timedelta(days=n)
                     for n in range((DAYS[-1] - FIRST).days + 1)]
    writer.put_rows("calendar/SHFE/2026", "calendar", [
        dict(exchange="SHFE", day=day.isoformat(), open=day in DAYS, previous_trading_day=None)
        for day in calendar_days])
    writer.put_rows("contracts/SHFE", "contracts",
                    [contract_row("SHFE/rb/2026-05"), contract_row("SHFE/rb/2026-10")])
    writer.put_rows("price_ticks/SHFE", "price_ticks",
                    [price_tick("SHFE/rb/2026-05"), price_tick("SHFE/rb/2026-10")])
    for day in DAYS:
        if missing_settlement and day == DAYS[0]:
            continue
        writer.put_rows(f"settlement/SHFE/{day.isoformat()}", "settlement",
                        [settlement("SHFE/rb/2026-05", day), settlement("SHFE/rb/2026-10", day)])
    writer.add_days("SHFE", "2026-01", [row for row in rows if row["day"] < "2026-02"],
                    [day.isoformat() for day in DAYS if day.isoformat() < "2026-02"])
    writer.add_days("SHFE", "2026-02", [row for row in rows if row["day"] >= "2026-02"],
                    [day.isoformat() for day in DAYS if day.isoformat() >= "2026-02"])
    if fundamentals:
        for table, values in (
                ('warehouse_receipts', dict(warehouse='测试仓库', unit='吨', volume=Decimal('353.123456'))),
                ('member_positions', dict(member='测试会员', long_position=Decimal('100'))),
                ('inventory', dict(warehouse='总计', unit='吨', total=Decimal('428')))):
            row = dict.fromkeys(SCHEMAS[table])
            row.update(exchange='SHFE', product='rb', day='2026-01-09',
                       observed_ms=1767960000000, **values)
            writer.put_rows(f'{table}/SHFE/2026-01-09', table, [row], days=['2026-01-09'])
    writer.commit()


if __name__ == "__main__":
    target = Path(sys.argv[1])
    target.mkdir(parents=True, exist_ok=True)
    warehouse(target, fundamentals='--fundamentals' in sys.argv[2:], rising='--rising' in sys.argv[2:],
              missing_settlement='--missing-settlement' in sys.argv[2:])
