"""Backtest replay and bar/decision/fill discrepancy comparisons for live reconciliation."""

from decimal import Decimal
from itertools import groupby
import math
from operator import itemgetter

from asterion_lab import backtest, chart, data as lab_data
from asterion_lab.reconcile_live import canonical_contract, format_decimal, parse_decimal
from asterion_strategy import Context, Strategy, quantize_weight, step

BAR_PRICE_FIELDS = ("open", "high", "low", "close")


def _resolve_seed_price(data: lab_data.Data, contracts: list, c_idx: int, pos: dict, seed_day: str) -> Decimal:
    explicit = pos.get("price")
    if explicit is not None and explicit > 0:
        return explicit
    contract_name = contracts[c_idx]["symbol"]
    if not pos.get("today", False):
        exchange, product, _ = contract_name.split("/")
        previous = max((d for d, opened in data.calendar(exchange).items() if opened and d < seed_day), default=None)
        month = data.product(exchange, product).get(contract_name)
        row = month.days.get(previous) if month else None
        if row and (price := row.get("settlement")) is not None and price > 0:
            return price
    cost = pos.get("cost")
    lots = pos["lots"]
    mult = Decimal(contracts[c_idx]["multiplier"]).scaleb(-8)
    if cost is not None and cost > 0 and lots > 0 and mult > 0:
        if yesterday := pos.get("yesterday_lots"):
            prior = _resolve_seed_price(data, contracts, c_idx, {"today": False, "lots": yesterday}, seed_day)
            cost -= prior * mult * yesterday
            if cost <= 0:
                raise ValueError(f"opening cost does not cover today's lots for {contract_name} on {seed_day}")
        return (cost / (lots * mult)).quantize(Decimal("0.00000001"))
    raise ValueError(f"cannot determine price basis for initial position {contract_name} on {seed_day}")


def replay_backtest(
    dataset,
    config: backtest.Config,
    strategy: Strategy,
    *,
    begin_ms: int | None = None,
    end_ms: int | None = None,
    execute_from_ms: int | None = None,
    initial_positions: list | None = None,
) -> dict:
    """Run Lab backtest replay and capture bar-by-bar inputs, strategy decisions, and fills."""
    import asterion_engine

    data = lab_data.Data(dataset, config.begin_day, config.end_day, version=config.dataset_version)
    contracts, series, first = lab_data.prepare(data, config)
    if begin_ms is not None or end_ms is not None:
        for contract in contracts:
            if hasattr(contract, "slice_time_ms"):
                contract.slice_time_ms(begin_ms, end_ms)
            else:
                contract["bars"] = [
                    bar
                    for bar in contract["bars"]
                    if (begin_ms is None or bar[1] // 10**6 >= begin_ms)
                    and (end_ms is None or bar[1] // 10**6 <= end_ms)
                ]
    contract_views = backtest._contract_views(contracts)
    engine = asterion_engine.Replay(
        lab_data.raw(config.deposit),
        contracts,
        series,
        (
            lab_data.raw(config.max_order_lots),
            lab_data.raw(config.max_gross_lots),
            config.max_working_orders,
            lab_data.raw(config.max_contract_lots),
            config.max_daily_cancels_per_contract,
            lab_data.raw(config.max_price_deviation),
        ),
    )
    symbols = {engine.unit(index): symbol for symbol, index in first.items()}
    units = {symbol: unit for unit, symbol in symbols.items()}
    contract_index_by_name = {c["symbol"]: idx for idx, c in enumerate(contracts)}
    context = Context(
        [symbols[unit] for unit in sorted(symbols)],
        backtest.rolls(contracts),
        max_history=getattr(strategy, "history_limit", None),
    )

    replayed_bars = {}
    decisions = {}
    prev_contracts = {}
    last_decision = {}
    next_opens = {}
    closing_positions = {}
    opening_positions = []
    seed_list = list(initial_positions or ())
    seeded = not seed_list

    while not engine.finished:
        while not engine.day_done:
            if not seeded:
                next_ns = engine.next_time_ns
                if next_ns is not None and (execute_from_ms is None or next_ns // 10**6 >= execute_from_ms):
                    seed_day = engine.trading_day
                    for pos in seed_list:
                        c_idx = contract_index_by_name.get(pos["contract"])
                        if c_idx is None or pos["lots"] <= 0:
                            continue
                        price = _resolve_seed_price(data, contracts, c_idx, pos, seed_day)
                        opening_positions.append({"contract": pos["contract"], "side": pos["side"],
                                                  "bucket": "today" if pos["today"] else "yesterday",
                                                  "lots": format_decimal(pos["lots"]), "price": format_decimal(price)})
                        engine.seed_position(
                            c_idx,
                            pos["side"] == "buy",
                            lab_data.raw(pos["lots"]),
                            lab_data.raw(price),
                            bool(pos.get("today", False)),
                        )
                    seeded = True
            replayed = engine.next()
            for _, c_idx, unit, _, _, time_ns, open_raw, *_ in replayed:
                next_opens[(time_ns, contracts[c_idx]["symbol"])] = (
                    last_decision.get(unit), Decimal(open_raw).scaleb(-8)
                )
            bars = backtest.visible(replayed, symbols, contracts, contract_views)
            if not bars:
                continue
            raw_by_symbol = {}
            end_ms = None
            for _, _, unit, leading, day, time_ns, *prices in replayed:
                if leading:
                    end_ms = time_ns // 10 ** 6
                    raw_by_symbol[symbols[unit]] = (
                        day,
                        *(Decimal(value).scaleb(-8) for value in prices),
                    )
            for bar in bars:
                day, open_, high, low, close, volume = raw_by_symbol[bar.symbol]
                rolled = bar.symbol in prev_contracts and prev_contracts[bar.symbol] != bar.contract
                roll_ratio = parse_decimal(context.rolls.get(bar.contract)) if rolled else None
                prev_contracts[bar.symbol] = bar.contract
                replayed_bars[(end_ms, bar.symbol)] = {
                    "end_ms": end_ms,
                    "symbol": bar.symbol,
                    "contract": bar.contract,
                    "trading_day": day,
                    "open": open_,
                    "high": high,
                    "low": low,
                    "close": close,
                    "volume": volume,
                    "open_interest": parse_decimal(bar.open_interest),
                    "roll_ratio": roll_ratio,
                    "roll_yield": parse_decimal(bar.roll_yield),
                    "far_close": parse_decimal(bar.far_close),
                    "far_contract": contracts[contract_index_by_name[bar.contract]].get("far_contracts", {}).get(day),
                    "near_return": parse_decimal(bar.near_return),
                    "far_return": parse_decimal(bar.far_return),
                    "receipt_volume": parse_decimal(bar.receipt_volume),
                    "member_long": parse_decimal(bar.member_long),
                    "member_short": parse_decimal(bar.member_short),
                    "inventory_total": parse_decimal(bar.inventory_total),
                }
            wanted = step(strategy, context, bars)
            targets = {}
            for symbol, val in wanted.items():
                if context.mode == "weights":
                    targets[symbol] = {"mode": "weight", "value": quantize_weight(val)}
                else:
                    targets[symbol] = {"mode": "lots", "value": Decimal(val)}
            decisions[end_ms] = {
                "end_ms": end_ms,
                "ready": context.ready,
                "mode": context.mode,
                "targets": targets,
            }
            if not context.ready or (execute_from_ms is not None and end_ms < execute_from_ms):
                for unit in symbols:
                    engine.want(unit, None)
                continue
            if context.mode == "weights" and wanted:
                sized = engine.weights(
                    {units[s]: lab_data.raw(quantize_weight(w)) for s, w in wanted.items()},
                    lab_data.raw(config.max_gross_weight),
                    lab_data.raw(config.max_net_weight),
                    lab_data.raw(config.max_margin_ratio),
                    lab_data.raw(config.min_rebalance_weight),
                )
            else:
                sized = {units[s]: lots * lab_data.R for s, lots in wanted.items()}
            for unit, quantity in sized.items():
                engine.want(unit, quantity)
            engine.decide()
            for bar in bars:
                last_decision[units[bar.symbol]] = end_ms
        positions = {}
        for c_idx, buy, today, raw_qty in engine.position_lots:
            key = (contracts[c_idx]["symbol"], "buy" if buy else "sell", "today" if today else "yesterday")
            positions[key] = positions.get(key, Decimal(0)) + Decimal(raw_qty).scaleb(-8)
        closing_positions[engine.trading_day] = positions
        engine.settle()

    backtest.held_without_prices(engine, contracts)
    all_tables = backtest.tables(engine, contracts)
    return {
        "data": data,
        "contracts": contracts,
        "bars": replayed_bars,
        "decisions": decisions,
        "fills": all_tables["fills"],
        "order_benchmarks": {order: next_opens[(time_ns, name)] for order, time_ns, name in
                             all_tables["orders"].select("order", "time_ns", "contract").iter_rows()},
        "closing_positions": closing_positions,
        "opening_positions": opening_positions,
        "settlements": all_tables["settlements"],
    }


def _percentile(values: list[float], q: float) -> float:
    if len(values) == 1:
        return values[0]
    pos = (len(values) - 1) * q
    lo = math.floor(pos)
    hi = math.ceil(pos)
    return values[lo] if lo == hi else values[lo] + (values[hi] - values[lo]) * (pos - lo)


def tick_lookup(contracts: list):
    schedules = {}
    for item in contracts:
        initial = Decimal(item["price_increment"]).scaleb(-8)
        changes = [(day, Decimal(val).scaleb(-8)) for day, val in item.get("increments", ())]
        schedules[item["symbol"]] = (initial, changes)

    def lookup(contract: str, day: str) -> Decimal | None:
        entry = schedules.get(contract)
        if entry is None:
            return None
        tick, changes = entry
        for effective_day, next_tick in changes:
            if day >= effective_day:
                tick = next_tick
            else:
                break
        return tick if tick > 0 else None

    return lookup


def warehouse_contract_bars(
    data: lab_data.Data,
    canonical_contracts: set[str],
    minutes: int,
    begin_day: str,
    end_day: str,
) -> dict:
    """Load Warehouse bars for raw per-contract comparison against Trading's `bars.sqlite`."""
    result = {}
    with data.warehouse:
        for contract in sorted(canonical_contracts):
            exchange, product, _month = contract.split("/")
            if minutes == 0:
                daily = data.product(exchange, product).get(contract)
                if daily is None:
                    continue
                for day, row in sorted(daily.days.items()):
                    if not (begin_day <= day <= end_day) or not row["auction"] or row["close"] is None:
                        continue
                    end_ms = lab_data.close_ns(day) // 10 ** 6
                    result[(end_ms, contract)] = {
                        "trading_day": day,
                        "open": parse_decimal(row["open"]),
                        "high": parse_decimal(row["high"]),
                        "low": parse_decimal(row["low"]),
                        "close": parse_decimal(row["close"]),
                        "volume": parse_decimal(row["volume"]),
                        "open_interest": parse_decimal(row["open_interest"]),
                    }
            else:
                for _day, group in groupby(
                    data.minute_rows(contract, begin_day, end_day), key=itemgetter(0)
                ):
                    for bar in chart.minute_bars(list(group), minutes, contract):
                        if bar["partial"]:
                            continue
                        result[(bar["time_ms"], contract)] = {
                            "trading_day": bar["trading_day"],
                            "open": parse_decimal(bar["open"]),
                            "high": parse_decimal(bar["high"]),
                            "low": parse_decimal(bar["low"]),
                            "close": parse_decimal(bar["close"]),
                            "volume": parse_decimal(bar["volume"]),
                            "open_interest": parse_decimal(bar["open_interest"]),
                        }
    return result


def compare_decimal(
    live_val: Decimal | None,
    bt_val: Decimal | None,
    tol: Decimal,
) -> tuple[bool, Decimal | None]:
    if live_val is None and bt_val is None:
        return True, None
    if live_val is None or bt_val is None:
        return False, None
    delta = live_val - bt_val
    return abs(delta) <= tol, delta


def compare_bar_maps(
    live_bars: dict,
    bt_bars: dict,
    price_tol: Decimal,
    volume_tol: Decimal,
    roll_yield_tol: Decimal,
    include_series_fields: bool,
    *,
    include_pit_fields: bool = False,
    cold_start_ms: int | None = None,
) -> tuple[dict, list]:
    diffs = []
    matched = missing_in_live = extra_in_live = mismatched = 0
    max_close_diff = Decimal(0)
    max_volume_diff = Decimal(0)

    for key in sorted(set(live_bars) | set(bt_bars)):
        live = live_bars.get(key)
        bt = bt_bars.get(key)
        end_ms, label = key
        if live is None:
            missing_in_live += 1
            diffs.append({
                "kind": "missing_in_live",
                "end_ms": end_ms,
                "trading_day": bt["trading_day"],
                "symbol": label,
                "contract": bt.get("contract", label),
                "backtest_close": format_decimal(bt["close"]),
            })
            continue
        if bt is None:
            extra_in_live += 1
            diffs.append({
                "kind": "extra_in_live",
                "end_ms": end_ms,
                "trading_day": live["trading_day"],
                "symbol": label,
                "contract": live.get("contract", label),
                "live_close": format_decimal(live["close"]),
            })
            continue
        field_diffs = {}
        if include_series_fields and live.get("contract") != bt.get("contract"):
            field_diffs["contract"] = {"live": live.get("contract"), "backtest": bt.get("contract")}
        for field in ((*BAR_PRICE_FIELDS, "far_close") if include_series_fields else BAR_PRICE_FIELDS):
            ok, delta = compare_decimal(live.get(field), bt.get(field), price_tol)
            if not ok:
                field_diffs[field] = {
                    "live": format_decimal(live.get(field)),
                    "backtest": format_decimal(bt.get(field)),
                    "delta": format_decimal(delta),
                }
            if field == "close" and delta is not None and abs(delta) > max_close_diff:
                max_close_diff = abs(delta)
        ok_vol, vol_delta = compare_decimal(live["volume"], bt["volume"], volume_tol)
        if not ok_vol:
            field_diffs["volume"] = {
                "live": format_decimal(live["volume"]),
                "backtest": format_decimal(bt["volume"]),
                "delta": format_decimal(vol_delta),
            }
        if vol_delta is not None and abs(vol_delta) > max_volume_diff:
            max_volume_diff = abs(vol_delta)
        ok_oi, oi_delta = compare_decimal(live["open_interest"], bt["open_interest"], volume_tol)
        if not ok_oi:
            field_diffs["open_interest"] = {
                "live": format_decimal(live["open_interest"]),
                "backtest": format_decimal(bt["open_interest"]),
                "delta": format_decimal(oi_delta),
            }
        if include_series_fields:
            for series_field in ("roll_ratio", "roll_yield", "near_return", "far_return"):
                if (
                    cold_start_ms is not None
                    and end_ms == cold_start_ms
                    and series_field in ("near_return", "far_return")
                    and live.get(series_field) is None
                ):
                    continue
                ok_s, s_delta = compare_decimal(
                    live.get(series_field), bt.get(series_field), roll_yield_tol
                )
                if not ok_s:
                    field_diffs[series_field] = {
                        "live": format_decimal(live.get(series_field)),
                        "backtest": format_decimal(bt.get(series_field)),
                        "delta": format_decimal(s_delta),
                    }
        if include_pit_fields:
            for pit_field in ("receipt_volume", "member_long", "member_short", "inventory_total"):
                ok_p, p_delta = compare_decimal(live.get(pit_field), bt.get(pit_field), volume_tol)
                if not ok_p:
                    field_diffs[pit_field] = {
                        "live": format_decimal(live.get(pit_field)),
                        "backtest": format_decimal(bt.get(pit_field)),
                        "delta": format_decimal(p_delta),
                    }
        if field_diffs:
            mismatched += 1
            diffs.append({
                "kind": "field_mismatch",
                "end_ms": end_ms,
                "trading_day": live["trading_day"],
                "symbol": label,
                "contract": live.get("contract", label),
                **({"far_contract": bt["far_contract"]} if "far_close" in field_diffs and bt.get("far_contract") else {}),
                "fields": field_diffs,
            })
        else:
            matched += 1

    summary = {
        "matched": matched,
        "missing_in_live": missing_in_live,
        "extra_in_live": extra_in_live,
        "mismatched": mismatched,
        "max_close_diff": format_decimal(max_close_diff),
        "max_volume_diff": format_decimal(max_volume_diff),
        "ok": missing_in_live == 0 and extra_in_live == 0 and mismatched == 0,
    }
    return summary, diffs


def compare_decisions(
    live_decisions: dict,
    bt_decisions: dict,
    bar_diff_times: set[int],
    weight_tol: Decimal,
) -> tuple[dict, list]:
    diffs = []
    matched = missing_in_live = extra_in_live = mismatched = 0
    for end_ms in sorted(set(live_decisions) | set(bt_decisions)):
        live = live_decisions.get(end_ms)
        bt = bt_decisions.get(end_ms)
        if live is None:
            missing_in_live += 1
            diffs.append({
                "kind": "missing_in_live",
                "end_ms": end_ms,
                "caused_by_bar_diff": end_ms in bar_diff_times,
                "backtest_ready": bt["ready"],
            })
            continue
        if bt is None:
            extra_in_live += 1
            diffs.append({
                "kind": "extra_in_live",
                "end_ms": end_ms,
                "caused_by_bar_diff": end_ms in bar_diff_times,
                "live_ready": live["ready"],
            })
            continue
        problems = {}
        if live["ready"] != bt["ready"]:
            problems["ready"] = {"live": live["ready"], "backtest": bt["ready"]}
        target_diffs = {}
        for sym in sorted(set(live["targets"]) | set(bt["targets"])):
            lt = live["targets"].get(sym)
            bt_t = bt["targets"].get(sym)
            if lt is None or bt_t is None or lt["mode"] != bt_t["mode"]:
                target_diffs[sym] = {
                    "live": None if lt is None else f"{lt['mode']}:{format_decimal(lt['value'])}",
                    "backtest": None if bt_t is None else f"{bt_t['mode']}:{format_decimal(bt_t['value'])}",
                }
                continue
            tol = weight_tol if lt["mode"] == "weight" else Decimal(0)
            ok, delta = compare_decimal(lt["value"], bt_t["value"], tol)
            if not ok:
                target_diffs[sym] = {
                    "mode": lt["mode"],
                    "live": format_decimal(lt["value"]),
                    "backtest": format_decimal(bt_t["value"]),
                    "delta": format_decimal(delta),
                }
        if target_diffs:
            problems["targets"] = target_diffs
        if problems:
            mismatched += 1
            diffs.append({
                "kind": "decision_mismatch",
                "end_ms": end_ms,
                "sequence": live.get("sequence"),
                "caused_by_bar_diff": end_ms in bar_diff_times,
                **problems,
            })
        else:
            matched += 1
    summary = {
        "matched": matched,
        "missing_in_live": missing_in_live,
        "extra_in_live": extra_in_live,
        "mismatched": mismatched,
        "ok": missing_in_live == 0 and extra_in_live == 0 and mismatched == 0,
    }
    return summary, diffs


def aggregate_fills(rows: list, source: str) -> dict:
    grouped = {}
    for row in rows:
        offset = row["offset"]
        if row["contract"].split("/", 1)[0] not in ("SHFE", "INE") and offset in ("close_today", "close_yesterday"):
            offset = "close"
        seq = row.get("target_sequence")
        # An absent decision is evidence on one side only, including across missing live bars.
        unknown = "" if seq is not None else f"{source}:{row.get('decision_ms') or row.get('order_id', '')}"
        key = (row["trading_day"], row["contract"], row["side"], offset, seq or 0, unknown)
        grouped.setdefault(key, []).append(row)
    return grouped


def fill_evidence(row):
    return {
        "order_id": row["order_id"], "trade_id": row["trade_id"], "leg": row.get("leg"),
        "quantity": format_decimal(row["quantity"]), "price": format_decimal(row["price"]),
    }


def compare_fills(live_fills: list, bt_fills: list, fill_price_tol: Decimal, *, orders=(), tick_lookup=None) -> tuple[dict, list]:
    live, replay = aggregate_fills(live_fills, "live"), aggregate_fills(bt_fills, "replay")
    attempts = aggregate_fills(orders, "live")
    rows = []
    counts = dict(matched=0, live_only=0, backtest_only=0, mismatched=0, unfilled_order=0)
    max_price_diff = Decimal(0)
    absolute_ticks, relative_ticks = [], []
    for key in sorted(live.keys() | replay.keys() | attempts.keys()):
        day, contract, side, offset, seq, unknown = key
        actual, expected = live.get(key, []), replay.get(key, [])
        filled = {}
        for trade in actual:
            oid = trade["order_id"]
            filled[oid] = filled.get(oid, Decimal(0)) + trade["quantity"]
        row = {"trading_day": day, "contract": contract, "side": side, "offset": offset,
               "target_sequence": None if unknown else seq, "live_fills": [fill_evidence(t) for t in actual],
               "orders": [{"order_id": order["order_id"], "leg": order["leg"],
                           "quantity": format_decimal(order["quantity"]),
                           "filled": format_decimal(filled.get(order["order_id"], Decimal(0))),
                           "reported_filled": format_decimal(order.get("reported_filled"))}
                          for order in attempts.get(key, ())],
               "backtest_fills": [fill_evidence(t) for t in expected]}
        receipt_diff = any(o["reported_filled"] is not None and o["reported_filled"] != o["filled"] for o in row["orders"])
        if expected:
            row["decision_ms"] = expected[0].get("decision_ms")
        for prefix, trades in (("live", actual), ("backtest", expected)):
            if trades:
                qty = sum(t["quantity"] for t in trades)
                row[prefix + "_qty"] = format_decimal(qty)
                row[prefix + "_vwap"] = format_decimal(sum(t["quantity"] * t["price"] for t in trades) / qty)
        if actual and expected:
            quantity = sum(t["quantity"] for t in expected)
            sign = 1 if side == "buy" else -1
            live_price = Decimal(row["live_vwap"])
            delta = live_price - Decimal(row["backtest_vwap"])
            max_price_diff = max(max_price_diff, abs(delta))
            row["price_delta"] = format_decimal(delta)
            row["qty_delta"] = format_decimal(Decimal(row["live_qty"]) - quantity)
            price_ok = abs(delta) <= fill_price_tol
            quantity_ok = Decimal(row["live_qty"]) == quantity
            kind = "matched" if price_ok and quantity_ok else "fill_mismatch"
            tick = tick_lookup(contract, day) if tick_lookup else None
            if tick is not None and tick > 0:
                relative = float(sign * delta / tick)
                relative_ticks.append(relative)
                row["relative_ticks"] = round(relative, 4)
                if all(t.get("reference_open") is not None for t in expected):
                    reference = sum(t["reference_open"] * t["quantity"] for t in expected) / quantity
                    row["reference_open"] = format_decimal(reference)
                    absolute = float(sign * (live_price - reference) / tick)
                    row["absolute_ticks"] = round(absolute, 4)
                    if quantity_ok and not receipt_diff:
                        absolute_ticks.append(absolute)
                    for fill, detail in zip(actual, row["live_fills"]):
                        detail["absolute_ticks"] = round(float(sign * (fill["price"] - reference) / tick), 4)
                        detail["relative_ticks"] = round(float(sign * (fill["price"] - Decimal(row["backtest_vwap"])) / tick), 4)
        else:
            kind = "live_only" if actual else "backtest_only" if expected else "unfilled_order"
        if receipt_diff:
            kind = "receipt_mismatch"
        counts["mismatched" if kind in ("fill_mismatch", "receipt_mismatch") else kind] += 1
        rows.append({**row, "kind": kind})

    absolute_ticks.sort()
    relative_ticks.sort()
    summary = {
        "slippage_buckets": [sum(v <= 0 for v in absolute_ticks), sum(0 < v <= 1 for v in absolute_ticks),
                             sum(1 < v <= 2 for v in absolute_ticks), sum(v > 2 for v in absolute_ticks)],
        **counts, "live_fill_count": len(live_fills), "backtest_fill_count": len(bt_fills),
        "max_price_diff": format_decimal(max_price_diff), "slippage_samples": len(absolute_ticks),
        "mean_slippage_ticks": round(sum(absolute_ticks) / len(absolute_ticks), 4) if absolute_ticks else None,
        "median_slippage_ticks": round(_percentile(absolute_ticks, 0.5), 4) if absolute_ticks else None,
        "p90_slippage_ticks": round(_percentile(absolute_ticks, 0.9), 4) if absolute_ticks else None,
        "max_slippage_ticks": round(absolute_ticks[-1], 4) if absolute_ticks else None,
        "p90_relative_ticks": round(_percentile(relative_ticks, 0.9), 4) if relative_ticks else None,
        "ok": counts["matched"] + counts["unfilled_order"] == len(rows),
    }
    return summary, rows


def compare_accounts(
    live_days: dict,
    bt_settlements,
    *,
    initial_deposit: Decimal,
    execution_day: str,
    fill_begin_day: str,
    end_day: str,
    closed_through: str,
    warmup_only: bool,
    expected_days: set[str],
    account_tol: Decimal = Decimal("0.01"),
    closing_positions: dict | None = None,
    opening_account: dict | None = None,
) -> tuple[dict, list]:
    """Compare daily live account commission, margin, net PnL, and settled balance vs backtest."""
    bt_by_day = {}
    prev_balance = initial_deposit
    prev_fees = Decimal(0)
    for row in bt_settlements.iter_rows(named=True):
        day = (
            row["trading_day"].isoformat()
            if hasattr(row["trading_day"], "isoformat")
            else str(row["trading_day"])
        )
        bal = Decimal(row["balance"])
        fees = Decimal(row["fees"])
        margin = Decimal(row["margin"])
        daily_fee = fees - prev_fees
        daily_net_pnl = bal - prev_balance
        if opening_account and day == execution_day:
            daily_fee += opening_account["commission"]
            daily_net_pnl += opening_account["close_profit"] - opening_account["commission"]
        prev_balance = bal
        prev_fees = fees
        if fill_begin_day <= day <= end_day:
            bt_by_day[day] = {
                "balance": bal,
                "commission": daily_fee,
                "margin": margin,
                "net_pnl": daily_net_pnl,
            }

    days = sorted(day for day in expected_days | bt_by_day.keys() | live_days.keys()
                  if not warmup_only and fill_begin_day <= day <= end_day)
    closed = [day for day in days if day <= closed_through]
    coverage = {
        "days": len(closed),
        "matched_days": [],
        "pending_days": [day for day in days if day > closed_through],
        "missing_in_live": [day for day in closed if day not in live_days],
        "missing_in_backtest": [day for day in closed if day not in bt_by_day],
    }
    complete = not coverage["missing_in_live"] and not coverage["missing_in_backtest"]
    if not any(day in live_days and day in bt_by_day for day in closed):
        return {
            **coverage,
            "matched": 0,
            "mismatched": 0,
            "live_commission": None,
            "backtest_commission": None,
            "commission_diff": None,
            "live_net_pnl": None,
            "backtest_net_pnl": None,
            "net_pnl_diff": None,
            "latest_live_margin": None,
            "latest_backtest_margin": None,
            "margin_diff": None,
            "latest_live_balance": None,
            "latest_backtest_balance": None,
            "balance_diff": None,
            "ok": complete,
        }, []

    diffs = []
    matched = mismatched = 0
    total_live_comm = Decimal(0)
    total_bt_comm = Decimal(0)
    total_live_pnl = Decimal(0)
    total_bt_pnl = Decimal(0)
    def extra_cashflow(day, live):
        net = live["deposit"] - live["withdraw"]
        if day == execution_day:
            return net - opening_account["deposit"] + opening_account["withdraw"] if opening_account else Decimal(0)
        return net

    cum_extra_cashflow = sum((extra_cashflow(day, live) for day, live in live_days.items()
                              if execution_day <= day < fill_begin_day), Decimal(0))
    latest_live_mgn = latest_bt_mgn = Decimal(0)
    latest_live_bal = latest_bt_bal = Decimal(0)

    for day in closed:
        if day not in live_days:
            continue
        live = live_days[day]
        cum_extra_cashflow += extra_cashflow(day, live)
        if day not in bt_by_day:
            continue
        bt = bt_by_day[day]
        expected_bt_bal = bt["balance"] + cum_extra_cashflow
        live_net_pnl = live["balance"] - live["pre_balance"] - live["deposit"] + live["withdraw"]

        total_live_comm += live["commission"]
        total_bt_comm += bt["commission"]
        total_live_pnl += live_net_pnl
        total_bt_pnl += bt["net_pnl"]
        latest_live_mgn = live["margin"]
        latest_bt_mgn = bt["margin"]
        latest_live_bal = live["balance"]
        latest_bt_bal = expected_bt_bal

        ok_comm, comm_delta = compare_decimal(live["commission"], bt["commission"], account_tol)
        ok_mgn, mgn_delta = compare_decimal(live["margin"], bt["margin"], account_tol)
        ok_pnl, pnl_delta = compare_decimal(live_net_pnl, bt["net_pnl"], account_tol)
        ok_bal, bal_delta = compare_decimal(live["balance"], expected_bt_bal, account_tol)
        position_diffs = []
        if closing_positions is not None:
            actual = {}
            for pos in live.get("positions", ()):
                contract = canonical_contract(pos["venue"], pos["symbol"], day)
                for bucket in ("today", "yesterday"):
                    key = (contract, pos["side"], bucket)
                    actual[key] = actual.get(key, 0) + pos[bucket + "_lots"]
            expected = closing_positions[day]
            for key in sorted(actual.keys() | expected.keys()):
                if actual.get(key, 0) != expected.get(key, 0):
                    position_diffs.append({"contract": key[0], "side": key[1], "bucket": key[2],
                                           "live": format_decimal(Decimal(actual.get(key, 0))),
                                           "backtest": format_decimal(Decimal(expected.get(key, 0)))})
        if position_diffs or not (ok_comm and ok_mgn and ok_pnl and ok_bal):
            mismatched += 1
            diffs.append({
                "trading_day": day,
                "positions": position_diffs,
                "live_commission": format_decimal(live["commission"]),
                "backtest_commission": format_decimal(bt["commission"]),
                "commission_delta": format_decimal(comm_delta),
                "live_margin": format_decimal(live["margin"]),
                "backtest_margin": format_decimal(bt["margin"]),
                "margin_delta": format_decimal(mgn_delta),
                "live_net_pnl": format_decimal(live_net_pnl),
                "backtest_net_pnl": format_decimal(bt["net_pnl"]),
                "net_pnl_delta": format_decimal(pnl_delta),
                "live_balance": format_decimal(live["balance"]),
                "backtest_balance": format_decimal(expected_bt_bal),
                "balance_delta": format_decimal(bal_delta),
            })
        else:
            matched += 1
            coverage["matched_days"].append(day)

    summary = {
        **coverage,
        "matched": matched,
        "mismatched": mismatched,
        "live_commission": format_decimal(total_live_comm),
        "backtest_commission": format_decimal(total_bt_comm),
        "commission_diff": format_decimal(total_live_comm - total_bt_comm),
        "live_net_pnl": format_decimal(total_live_pnl),
        "backtest_net_pnl": format_decimal(total_bt_pnl),
        "net_pnl_diff": format_decimal(total_live_pnl - total_bt_pnl),
        "latest_live_margin": format_decimal(latest_live_mgn),
        "latest_backtest_margin": format_decimal(latest_bt_mgn),
        "margin_diff": format_decimal(latest_live_mgn - latest_bt_mgn),
        "latest_live_balance": format_decimal(latest_live_bal),
        "latest_backtest_balance": format_decimal(latest_bt_bal),
        "balance_diff": format_decimal(latest_live_bal - latest_bt_bal),
        "ok": complete and mismatched == 0,
    }
    return summary, diffs
