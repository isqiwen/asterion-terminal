"""Daily account close records that match a fixture replay."""
from decimal import Decimal


def closing_funds(replay, deposit):
    previous, fees = deposit, Decimal(0)
    result = []
    for row in replay["settlements"].iter_rows(named=True):
        result.append({
            "trading_day": row["trading_day"].isoformat(),
            "funds": {
                "balance": {"text": str(row["balance"])},
                "pre_balance": {"text": str(previous)},
                "margin": {"text": str(row["margin"])},
                "commission": {"text": str(row["fees"] - fees)},
            },
        })
        previous, fees = row["balance"], row["fees"]
    return result
