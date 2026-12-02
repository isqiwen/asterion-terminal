"""Read Trading live artifacts (runs, recorded bars, journal fills) and map symbols."""

import datetime
from decimal import Decimal
import importlib
import json
import math
from pathlib import Path
import re
import sqlite3
import sys

from asterion.common_pb2 import Offset, Period, Side
from asterion.strategy_pb2 import Bar as WireBar, Bars as WireBars, Decision, Instance
from asterion.trading_pb2 import DayClose, InstanceStatus
from asterion_strategy import Strategy
from google.protobuf import json_format

PERIOD_MINUTES = {
    Period.PERIOD_DAY: 0,
    Period.PERIOD_MINUTES_1: 1,
    Period.PERIOD_MINUTES_5: 5,
    Period.PERIOD_MINUTES_10: 10,
    Period.PERIOD_MINUTES_15: 15,
    Period.PERIOD_MINUTES_30: 30,
    Period.PERIOD_MINUTES_60: 60,
}

SIDE_NAMES = {
    Side.SIDE_BUY: "buy",
    Side.SIDE_SELL: "sell",
}
OFFSET_NAMES = {
    Offset.OFFSET_OPEN: "open",
    Offset.OFFSET_CLOSE: "close",
    Offset.OFFSET_CLOSE_TODAY: "close_today",
    Offset.OFFSET_CLOSE_YESTERDAY: "close_yesterday",
}

NATIVE_SYMBOL_RE = re.compile(r"^([A-Za-z]+)([0-9]{3,4})$")


def parse_decimal(value) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, float):
        return None if not math.isfinite(value) else Decimal(str(value))
    text = str(value).strip()
    if not text:
        return None
    parsed = Decimal(text)
    return parsed if parsed.is_finite() else None


def wire_decimal(field) -> Decimal | None:
    text = field.text.strip()
    return Decimal(text) if text else None


def format_decimal(value: Decimal | None) -> str | None:
    if value is None:
        return None
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def canonical_contract(exchange: str, symbol: str, reference_day: str = "") -> str:
    """Convert native CTP instrument (e.g. SHFE, rb2610) to canonical EXCHANGE/product/YYYY-MM."""
    match = NATIVE_SYMBOL_RE.fullmatch(symbol)
    if not match:
        raise ValueError(f"cannot parse native contract symbol: {exchange}/{symbol}")
    product, digits = match.group(1).lower(), match.group(2)
    if len(digits) == 4:
        year = 2000 + int(digits[:2])
        month = int(digits[2:])
    else:
        ref_year = int(reference_day[:4]) if len(reference_day) >= 4 else datetime.date.today().year
        decade = (ref_year // 10) * 10
        year = decade + int(digits[0])
        if year < ref_year - 2:
            year += 10
        elif year > ref_year + 8:
            year -= 10
        month = int(digits[1:])
    return f"{exchange}/{product}/{year:04d}-{month:02d}"


def _open_readonly(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise FileNotFoundError(f"missing SQLite file: {path}")
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def default_instance_id(trading_account: Path) -> str:
    status_path = trading_account / "strategies" / "instance.pb"
    if not status_path.is_file():
        raise FileNotFoundError(f"no instance.pb in {trading_account / 'strategies'}; pass --instance")
    status = InstanceStatus()
    status.ParseFromString(status_path.read_bytes())
    if not status.HasField("instance") or not status.instance.id:
        raise ValueError("instance.pb contains no strategy instance; pass --instance")
    return status.instance.id


def instance_symbol_maps(instance: Instance, reference_day: str = ""):
    """Build native->(symbol, canonical_contract) and canonical symbol list for an Instance."""
    native_to_symbol = {}
    native_to_contract = {}
    symbols = []
    for inst in instance.instruments:
        native = f"{inst.exchange}/{inst.symbol}"
        contract = canonical_contract(inst.exchange, inst.symbol, reference_day)
        native_to_symbol[native] = contract
        native_to_contract[native] = contract
        symbols.append(contract)
    for series in instance.series:
        series_sym = f"{series.exchange}/{series.product.lower()}"
        symbols.append(series_sym)
        for entry in series.contracts:
            native = f"{entry.instrument.exchange}/{entry.instrument.symbol}"
            contract = f"{series_sym}/{entry.delivery_month}"
            native_to_symbol[native] = series_sym
            native_to_contract[native] = contract
    return symbols, native_to_symbol, native_to_contract


def read_live_run(trading_account: Path, instance_id: str) -> dict:
    """Read Trading's recorded instance configuration, delivered step inputs, decisions and events."""
    run_path = trading_account / "strategies" / "runs" / f"{instance_id}.sqlite"
    with _open_readonly(run_path) as conn:
        row = conn.execute("SELECT value FROM configuration").fetchone()
        if row is None:
            raise ValueError(f"strategy run has no configuration: {run_path}")
        instance = Instance()
        instance.ParseFromString(row[0])
        steps = []
        for seq, raw_input, raw_decision in conn.execute(
            "SELECT sequence, input, decision FROM steps ORDER BY sequence ASC"
        ):
            bars = WireBars()
            bars.ParseFromString(raw_input)
            decision = None
            if raw_decision is not None:
                decision = Decision()
                decision.ParseFromString(raw_decision)
            steps.append((seq, bars, decision))
        events = [
            {"time_ms": time_ms, "kind": kind, "text": text}
            for time_ms, kind, text in conn.execute(
                "SELECT time_ms, kind, event FROM events ORDER BY rowid ASC"
            )
        ]
        opening = None
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='opening_account'").fetchone():
            row = conn.execute("SELECT value FROM opening_account").fetchone()
            if row:
                opening = decode_day_close(DayClose.FromString(row[0]))
    return {"instance": instance, "steps": steps, "events": events, "opening_account": opening}


def read_recorded_bars(trading_account: Path, period: int, contracts: set[str],
                       first_ms: int, last_ms: int) -> list:
    """Read raw per-contract bars persisted in Trading's `strategies/bars.sqlite`."""
    bars_path = trading_account / "strategies" / "bars.sqlite"
    if not bars_path.is_file():
        return []
    result = []
    with _open_readonly(bars_path) as conn:
        for end_ms, exchange, symbol, blob in conn.execute(
            "SELECT end_ms, exchange, symbol, bar FROM bars WHERE period = ? "
            "AND end_ms BETWEEN ? AND ? ORDER BY end_ms ASC, exchange ASC, symbol ASC",
            (period, first_ms, last_ms),
        ):
            native = f"{exchange}/{symbol}"
            if native not in contracts:
                continue
            bar = WireBar()
            bar.ParseFromString(blob)
            result.append((end_ms, native, bar))
    return result


def _journal_bodies(trading_account: Path):
    query = "SELECT body FROM records WHERE sequence > 0 ORDER BY sequence ASC"
    with _open_readonly(trading_account / "journal.sqlite") as current:
        # Archiving moves rows from the current journal into a new immutable segment.
        current.execute("BEGIN")
        for (name,) in current.execute("SELECT name FROM segments ORDER BY first ASC"):
            with _open_readonly(trading_account / "archives" / name) as segment:
                yield from segment.execute(query)
        yield from current.execute(query)


def read_live_fills(trading_account: Path, instance_id: str) -> dict:
    """Read the final owner of each broker fill, including later journal corrections."""
    orders = {}
    strategy_orders = {}
    fills_by_key = {}
    for (body,) in _journal_bodies(trading_account):
        record = json.loads(body)
        cmd = record.get("command", {})
        if cmd.get("action") == "submit":
            origin = record.get("strategy", {})
            orders[cmd["order_id"]] = origin
            if origin.get("instance") == instance_id:
                strategy_orders[cmd["order_id"]] = {**origin, **cmd, "quantity": parse_decimal(cmd["quantity"]),
                    "trading_day": datetime.date.fromisoformat(record["trading_day"]).isoformat()}
        for terminal in record.get("orders_terminal", ()):
            if (order := strategy_orders.get(terminal["order_id"])) is not None:
                order["reported_filled"] = parse_decimal(terminal["filled"])
        for trade in record.get("trades_recorded", ()):
            key = (trade["trading_day"], trade["id"], trade["side"])
            fills_by_key[key] = trade
    fills, other_fills = [], []
    for trade in sorted(fills_by_key.values(), key=lambda t: (t["trading_day"], t.get("received_ms", 0), t["id"], t["side"])):
        order_id = trade["order_id"]
        origin = orders.get(order_id, {})
        owner = origin.get("instance", "")
        row = {
            **trade, "trade_id": trade["id"], "quantity": parse_decimal(trade["quantity"]),
            "price": parse_decimal(trade["price"]), "strategy_instance": owner,
            "target_sequence": origin.get("target_sequence"), "leg": origin.get("leg"),
            "external": order_id not in orders,
        }
        (fills if owner == instance_id else other_fills).append(row)
    return {"fills": fills, "other_fills": other_fills, "orders": strategy_orders.values()}


def decode_day_close(close: DayClose) -> dict | None:
    if not close.trading_day or not close.HasField("funds"):
        return None
    funds = close.funds
    bal = wire_decimal(funds.balance)
    pre = wire_decimal(funds.pre_balance)
    if bal is None and pre is None:
        return None
    positions = []
    for pos in close.positions:
        side = SIDE_NAMES.get(pos.side)
        today_lots = wire_decimal(pos.today_lots) or Decimal(0)
        yesterday_lots = wire_decimal(pos.yesterday_lots) or Decimal(0)
        if not side or (today_lots <= 0 and yesterday_lots <= 0):
            continue
        positions.append({
            "trading_day": close.trading_day,
            "venue": pos.instrument.exchange,
            "symbol": pos.instrument.symbol,
            "side": side,
            "today_lots": today_lots,
            "yesterday_lots": yesterday_lots,
            "cost": wire_decimal(pos.cost) or Decimal(0),
            "price": None,
        })
    return {
        "trading_day": close.trading_day,
        "pre_balance": pre or Decimal(0),
        "balance": bal or Decimal(0),
        "commission": wire_decimal(funds.commission) or Decimal(0),
        "close_profit": wire_decimal(funds.close_profit) or Decimal(0),
        "position_profit": wire_decimal(funds.position_profit) or Decimal(0),
        "margin": wire_decimal(funds.margin) or Decimal(0),
        "deposit": wire_decimal(funds.deposit) or Decimal(0),
        "withdraw": wire_decimal(funds.withdraw) or Decimal(0),
        "positions": positions,
    }


def read_live_day_accounts(trading_account: Path) -> list[dict]:
    """Read journaled closing funds and positions after the counter advances its trading day."""
    by_day = {}
    journal_path = trading_account / "journal.sqlite"
    if journal_path.is_file():
        for (body,) in _journal_bodies(trading_account):
            record = json.loads(body)
            if "day_closed" in record:
                close = json_format.ParseDict(
                    record["day_closed"], DayClose(), ignore_unknown_fields=True
                )
                decoded = decode_day_close(close)
                if decoded is not None:
                    by_day[decoded["trading_day"]] = decoded
    return [by_day[d] for d in sorted(by_day)]


def load_package_strategy(package_dir: Path, params: dict) -> Strategy:
    manifest = json.loads((package_dir / "strategy.json").read_text())
    module_name, class_name = manifest["entry"].split(":")
    if str(package_dir) not in sys.path:
        sys.path.insert(0, str(package_dir))
    module = importlib.import_module(module_name)
    return getattr(module, class_name)(**params)


def instance_params(instance: Instance) -> dict:
    params = {}
    for key, value in instance.params.items():
        field = value.WhichOneof("value")
        if field is not None:
            params[key] = getattr(value, field)
    return params
