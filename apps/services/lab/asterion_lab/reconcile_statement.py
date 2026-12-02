"""Compare an independently supplied account statement with Trading's archived records."""

from decimal import Decimal, InvalidOperation
import hashlib
import json

from asterion_lab.reconcile_live import canonical_contract, format_decimal


def _amount(value):
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f"invalid statement amount: {value}") from None
    if not number.is_finite():
        raise ValueError(f"invalid statement amount: {value}")
    return format_decimal(number)


def _rows(entries, keys, fields, numeric):
    result = {}
    for entry in entries:
        key = tuple(entry[k] for k in keys)
        if not all(key) or key in result:
            raise ValueError(f"missing or duplicate statement identity: {key}")
        result[key] = {k: _amount(entry[k]) if k in numeric else entry[k] for k in fields}
    return result


def compare(statement, account_id: str, days: set, accounts: dict, trades: list, money_tolerance: Decimal,
            begin_day: str, end_day: str):
    if statement is None:
        return {"status": "pending"}, []
    source = json.loads(statement, parse_float=Decimal)
    if not account_id or source["account_id"] != account_id:
        raise ValueError(f"statement account differs from Trading account {account_id}")
    by_day = {}
    for item in source["days"]:
        day = item["trading_day"]
        if day in by_day:
            raise ValueError(f"duplicate statement day: {day}")
        by_day[day] = item
    diffs, matched = [], []
    fields = ("balance", "commission", "margin")
    optional_fields = ("pre_balance", "deposit", "withdraw", "close_profit", "position_profit")
    pos_fields = ("today", "yesterday")
    fill_fields = ("contract", "offset", "lots", "price")
    fills_by_day = {}
    for trade in trades:
        fills_by_day.setdefault(trade["trading_day"], []).append({
            "id": trade["trade_id"], "side": trade["side"], "contract": trade["contract"],
            "offset": trade["offset"], "lots": trade["quantity"], "price": trade["price"],
        })
    reported_days = {day for day in by_day.keys() | fills_by_day.keys() if begin_day <= day <= end_day}
    for day in sorted(days | reported_days):
        before = len(diffs)

        def check(kind, identity, live, external):
            if live != external:
                diffs.append({"trading_day": day, "kind": kind, "identity": list(identity),
                              "trading": live, "statement": external})

        report = by_day.get(day)
        actual = accounts.get(day)
        if report is None:
            diffs.append({"trading_day": day, "kind": "missing_statement"})
            continue
        if actual is None:
            diffs.append({"trading_day": day, "kind": "missing_close"})
        else:
            for name in (*fields, *(name for name in optional_fields if name in report)):
                value = _amount(report[name])
                if abs(actual[name] - Decimal(value)) > money_tolerance:
                    check("funds", (name,), _amount(actual[name]), value)
            positions = [{"contract": canonical_contract(p["venue"], p["symbol"], day), "side": p["side"],
                          "today": p["today_lots"], "yesterday": p["yesterday_lots"]} for p in actual["positions"]]
            live = _rows(positions, ("contract", "side"), pos_fields, pos_fields)
            supplied = _rows(report["positions"], ("contract", "side"), pos_fields, pos_fields)
            for key in sorted(live.keys() | supplied.keys()):
                check("position", key, live.get(key), supplied.get(key))
        live = _rows(fills_by_day.get(day, []), ("id", "side"), fill_fields, ("lots", "price"))
        supplied = _rows(report["fills"], ("id", "side"), fill_fields, ("lots", "price"))
        for key in sorted(live.keys() | supplied.keys()):
            check("fill", key, live.get(key), supplied.get(key))
        if before == len(diffs):
            matched.append(day)
    return {"status": "mismatch" if diffs else "matched" if matched else "pending",
            "account_id": account_id, "matched_days": matched,
            "sha256": hashlib.sha256(statement).hexdigest()}, diffs
