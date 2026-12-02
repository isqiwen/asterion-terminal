"""Daily account close records that match a fixture replay."""
from decimal import Decimal

from asterion.trading_pb2 import DayClose


def record_flat_opening(conn, instance, steps, closes):
    first = next((b.bars[0].trading_day for seq, b, _ in steps if seq > instance.warmup_steps), None)
    if first and not any(c.get("trading_day", c.get("tradingDay", "")) < first for c in (closes or [])):
        opening = DayClose(trading_day=first, funds={"pre_balance": {"text": "1000000"}, "balance": {"text": "1000000"}})
        conn.execute("CREATE TABLE opening_account(value BLOB NOT NULL)")
        conn.execute("INSERT INTO opening_account VALUES (?)", (opening.SerializeToString(),))


def closing_positions(replay, day):
    by_side = {}
    for (contract, side, bucket), lots in replay["closing_positions"][day].items():
        ex, product, month = contract.split("/")
        suffix = month[3:4] + month[5:] if ex == "CZCE" else month[2:4] + month[5:]
        row = by_side.setdefault((contract, side), {
            "instrument": {"exchange": ex, "symbol": product + suffix},
            "side": "SIDE_" + side.upper(), "today_lots": {"text": "0"}, "yesterday_lots": {"text": "0"},
        })
        row[bucket + "_lots"] = {"text": str(lots)}
    return list(by_side.values())


def closing_funds(replay, deposit):
    previous, fees = deposit, Decimal(0)
    result = []
    for row in replay["settlements"].iter_rows(named=True):
        result.append({
            "trading_day": row["trading_day"].isoformat(),
            "positions": closing_positions(replay, row["trading_day"].isoformat()),
            "funds": {
                "balance": {"text": str(row["balance"])},
                "pre_balance": {"text": str(previous)},
                "margin": {"text": str(row["margin"])},
                "commission": {"text": str(row["fees"] - fees)},
            },
        })
        previous, fees = row["balance"], row["fees"]
    return result
