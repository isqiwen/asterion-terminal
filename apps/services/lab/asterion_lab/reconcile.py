"""Live Trading <-> Lab backtest reconciliation orchestration, RPC and CLI."""

import argparse
import asyncio
import datetime
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import sys

import asterion_engine
from asterion.strategy_pb2 import Instance, Manifest
from google.protobuf import json_format
from asterion_lab import backtest, reconcile_diff, reconcile_live, reconcile_statement, repository, worker
from asterion_lab.data import BEIJING
from asterion_lab.runs import Runs
from asterion_lab.warehouse_client import Dataset, Endpoint
from asterion_lab.warmup import update_batch_digest


def _frozen_source(lab_directory: Path, runs: Runs, run_id: str) -> Path | None:
    row = runs.get(run_id)
    prefixes = [f"run-{run_id}"]
    if row and row.get("sweep"):
        prefixes.append(f"sweep-{row['sweep']}")
    for name in prefixes:
        matches = sorted(
            path for path in (lab_directory / "sources").glob(f"{name}-*")
            if path.name.rsplit("-", 1)[0] == name
        )
        if matches:
            if len(matches) > 1:
                raise ValueError(f"ambiguous frozen source for {name}")
            return matches[0]
    return None


def _warmup_steps(instance: Instance, steps: list) -> int:
    if instance.HasField("warmup_steps"):
        return instance.warmup_steps
    if not instance.local_bars and not instance.resume_from:
        if not instance.HasField("warmup"):
            return 0
        digest = hashlib.sha256()
        for sequence, batch, _ in steps:
            update_batch_digest(digest, batch)
            if digest.hexdigest() == instance.warmup.sha256:
                return sequence
    raise ValueError("strategy run has no verifiable warmup boundary")


def recording_bounds(steps, begin_day, end_day):
    first = steps[0][1].bars[0].end_ms
    for _, batch, _ in steps:
        bar = batch.bars[0]
        if bar.trading_day >= begin_day:
            break
        first = bar.end_ms + 1
    if not end_day:
        return first, steps[-1][1].bars[0].end_ms
    midnight = datetime.datetime.combine(datetime.date.fromisoformat(end_day) + datetime.timedelta(days=1),
                                         datetime.time(), BEIJING)
    return first, int(midnight.timestamp() * 1000) - 1


def _extract_live_window(
    instance: Instance,
    steps: list,
    recorded_raw: list,
    native_to_symbol: dict,
    native_to_contract: dict,
    begin_day: str,
    end_day: str,
) -> dict:
    warmup_steps = _warmup_steps(instance, steps)
    first_live = next(
        (batch.bars[0] for seq, batch, _ in steps if seq > warmup_steps and batch.bars), None
    )
    execute_from_ms = first_live.end_ms if first_live is not None else steps[-1][1].bars[0].end_ms + 1
    live_step_bars = {}
    live_decisions = {}
    for seq, wire_bars, decision in steps:
        if not wire_bars.bars:
            continue
        end_ms = wire_bars.bars[0].end_ms
        step_day = wire_bars.bars[0].trading_day
        if begin_day and step_day < begin_day:
            continue
        if end_day and step_day > end_day:
            continue
        for bar in wire_bars.bars:
            native = f"{bar.instrument.exchange}/{bar.instrument.symbol}"
            symbol = native_to_symbol.get(native) or reconcile_live.canonical_contract(
                bar.instrument.exchange, bar.instrument.symbol, bar.trading_day
            )
            contract = native_to_contract.get(native) or reconcile_live.canonical_contract(
                bar.instrument.exchange, bar.instrument.symbol, bar.trading_day
            )
            live_step_bars[(end_ms, symbol)] = {
                "end_ms": end_ms,
                "symbol": symbol,
                "contract": contract,
                "trading_day": bar.trading_day,
                "open": reconcile_live.wire_decimal(bar.open),
                "high": reconcile_live.wire_decimal(bar.high),
                "low": reconcile_live.wire_decimal(bar.low),
                "close": reconcile_live.wire_decimal(bar.close),
                "volume": Decimal(bar.volume),
                "open_interest": (
                    reconcile_live.wire_decimal(bar.open_interest)
                    if bar.HasField("open_interest")
                    else None
                ),
                "roll_ratio": (
                    reconcile_live.wire_decimal(bar.roll_ratio)
                    if bar.HasField("roll_ratio")
                    else None
                ),
                "roll_yield": (
                    reconcile_live.wire_decimal(bar.roll_yield)
                    if bar.HasField("roll_yield")
                    else None
                ),
                "far_close": reconcile_live.wire_decimal(bar.far_close) if bar.HasField("far_close") else None,
                "near_return": (
                    reconcile_live.wire_decimal(bar.near_return)
                    if bar.HasField("near_return")
                    else None
                ),
                "far_return": (
                    reconcile_live.wire_decimal(bar.far_return)
                    if bar.HasField("far_return")
                    else None
                ),
                "receipt_volume": (
                    reconcile_live.wire_decimal(bar.receipt_volume)
                    if bar.HasField("receipt_volume")
                    else None
                ),
                "member_long": (
                    reconcile_live.wire_decimal(bar.member_long)
                    if bar.HasField("member_long")
                    else None
                ),
                "member_short": (
                    reconcile_live.wire_decimal(bar.member_short)
                    if bar.HasField("member_short")
                    else None
                ),
                "inventory_total": (
                    reconcile_live.wire_decimal(bar.inventory_total)
                    if bar.HasField("inventory_total")
                    else None
                ),
            }
        if decision is not None:
            targets = {}
            mode = None
            for target in decision.targets:
                native = f"{target.instrument.exchange}/{target.instrument.symbol}"
                symbol = native_to_symbol.get(native) or reconcile_live.canonical_contract(
                    target.instrument.exchange, target.instrument.symbol, step_day
                )
                size_case = target.WhichOneof("size")
                if size_case == "lots":
                    mode = "lots"
                    targets[symbol] = {"mode": "lots", "value": Decimal(target.lots)}
                elif size_case == "weight":
                    mode = "weight"
                    targets[symbol] = {"mode": "weight", "value": reconcile_live.wire_decimal(target.weight)}
            live_decisions[end_ms] = {
                "end_ms": end_ms,
                "sequence": seq,
                "ready": decision.ready,
                "mode": mode,
                "targets": targets,
            }

    first, last = steps[0][1].bars[0], steps[-1][1].bars[0]
    window_begin_day = begin_day or first.trading_day
    window_end_day = end_day or last.trading_day
    if window_begin_day > window_end_day or window_end_day < first.trading_day:
        raise ValueError(f"no strategy run in {window_begin_day} to {window_end_day}")
    window_last_ms = None if end_day else last.end_ms
    execution_day = first_live.trading_day if first_live else (
        datetime.date.fromisoformat(last.trading_day) + datetime.timedelta(days=1)).isoformat()

    live_recorded_bars = {}
    recorded_start_ms = execute_from_ms
    recorded_contracts = {
        bar["contract"] for (ms, _), bar in live_step_bars.items() if ms >= recorded_start_ms
    }
    if not instance.series and first_live and window_end_day >= first_live.trading_day:
        recorded_contracts.update(native_to_contract.values())
    for end_ms, native, bar in recorded_raw:
        if (not window_begin_day <= bar.trading_day <= window_end_day or end_ms < recorded_start_ms
                or (window_last_ms is not None and end_ms > window_last_ms)):
            continue
        contract = native_to_contract.get(native) or reconcile_live.canonical_contract(
            bar.instrument.exchange, bar.instrument.symbol, bar.trading_day
        )
        recorded_contracts.add(contract)
        live_recorded_bars[(end_ms, contract)] = {
            "trading_day": bar.trading_day,
            "open": reconcile_live.wire_decimal(bar.open),
            "high": reconcile_live.wire_decimal(bar.high),
            "low": reconcile_live.wire_decimal(bar.low),
            "close": reconcile_live.wire_decimal(bar.close),
            "volume": Decimal(bar.volume),
            "open_interest": (
                reconcile_live.wire_decimal(bar.open_interest)
                if bar.HasField("open_interest")
                else None
            ),
        }

    return {
        "step_bars": live_step_bars,
        "decisions": live_decisions,
        "recorded_bars": live_recorded_bars,
        "recorded_contracts": recorded_contracts,
        "recorded_start_ms": recorded_start_ms,
        "last_ms": window_last_ms,
        "begin_day": window_begin_day,
        "end_day": window_end_day,
        "execute_from_ms": execute_from_ms,
        "execution_day": execution_day,
        "warmup_steps": warmup_steps,
        "fill_begin_day": max(window_begin_day, execution_day),
        "warmup_only": window_end_day < execution_day,
    }


def _resolve_backtest_spec(
    lab_directory: Path,
    instance: Instance,
    *,
    symbols: list[str],
    minutes: int,
    first_step_day: str,
    last_step_day: str,
    trading_account: Path | None,
    run_id: str,
    dataset_version: str,
    strategy_source: Path | None,
    fallback_source: Path | None,
    deposit: Decimal | None,
):
    if run_id:
        runs = Runs(lab_directory)
        record = runs.record(run_id)
        data_rec = record["data"]
        version_id = dataset_version or data_rec["dataset_version"]
        run_period = data_rec["bars"]["period"]
        run_minutes = 0 if run_period == "day" else int(run_period[:-1])
        if run_minutes != minutes:
            raise ValueError(f"period mismatch: live={minutes}m vs backtest run={run_period}")
        risk = record["risk"]
        costs = record["costs"]
        resolved_deposit = deposit if deposit is not None and deposit > 0 else Decimal(costs["deposit"])
        config = backtest.Config(
            repository=record["strategy"]["repository"],
            strategy=record["strategy"]["id"],
            params=record["params"],
            symbols=tuple(data_rec["symbols"]),
            begin_day=first_step_day,
            end_day=last_step_day,
            deposit=resolved_deposit,
            costs=None,
            slippage_ticks=int(costs["slippage_ticks"]),
            competing_flow_multiple=costs.get("competing_flow_multiple", 0),
            fee_multiplier=Decimal(str(costs.get("fee_multiplier", "1"))),
            margin_multiplier=Decimal(str(costs.get("margin_multiplier", "1"))),
            max_order_lots=Decimal(risk["max_order_lots"]),
            max_gross_lots=Decimal(risk["max_gross_lots"]),
            max_contract_lots=Decimal(risk["max_contract_lots"]),
            max_working_orders=int(risk["max_working_orders"]),
            max_gross_weight=Decimal(risk.get("max_gross_weight", "0")),
            max_net_weight=Decimal(risk.get("max_net_weight", "0")),
            max_margin_ratio=Decimal(risk.get("max_margin_ratio", "0")),
            min_rebalance_weight=Decimal(risk.get("min_rebalance_weight", "0")),
            max_price_deviation=Decimal(risk.get("max_price_deviation", "0")),
            max_daily_cancels_per_contract=int(risk.get("max_daily_cancels_per_contract", 0)),
            minutes=run_minutes,
            dataset_version=version_id,
        )
        source_dir = strategy_source or _frozen_source(lab_directory, runs, run_id) or fallback_source
        if source_dir is not None:
            strategy = repository.load(source_dir, config.strategy, config.params)
        elif trading_account is not None:
            pkg_dir = (
                trading_account / "strategies" / "packages"
                / instance.package_name / instance.package_version
            )
            strategy = reconcile_live.load_package_strategy(pkg_dir, config.params)
        else:
            raise ValueError(f"strategy source for run {run_id} is unavailable")
        return config, strategy, data_rec["dataset_version"]

    version_id = dataset_version or (instance.warmup.dataset_version if instance.HasField("warmup") else "")
    if not version_id:
        raise ValueError("dataset_version is required when --run-id is omitted and instance has no warmup")
    params = reconcile_live.instance_params(instance)
    wl = instance.weight_limits if instance.HasField("weight_limits") else None
    source_dir = strategy_source or fallback_source
    config = backtest.Config(
        repository=str(source_dir or ""),
        strategy=instance.package_name,
        params=params,
        symbols=tuple(symbols),
        begin_day=first_step_day,
        end_day=last_step_day,
        deposit=deposit if deposit is not None and deposit > 0 else Decimal("1000000"),
        costs=None,
        slippage_ticks=0,
        max_order_lots=Decimal("1000"),
        max_gross_lots=Decimal("10000"),
        max_contract_lots=Decimal("10000"),
        max_working_orders=100,
        max_gross_weight=Decimal(wl.gross.text) if wl and wl.gross.text else Decimal(0),
        max_net_weight=Decimal(wl.net.text) if wl and wl.net.text else Decimal(0),
        max_margin_ratio=Decimal(wl.max_margin_ratio.text) if wl and wl.max_margin_ratio.text else Decimal(0),
        min_rebalance_weight=(
            Decimal(wl.min_rebalance_weight.text) if wl and wl.min_rebalance_weight.text else Decimal(0)
        ),
        minutes=minutes,
        dataset_version=version_id,
    )
    if source_dir is not None:
        strategy = repository.load(source_dir, instance.package_name, params)
    elif trading_account is not None:
        pkg_dir = (
            trading_account / "strategies" / "packages"
            / instance.package_name / instance.package_version
        )
        strategy = reconcile_live.load_package_strategy(pkg_dir, params)
    else:
        raise ValueError("strategy repository or run_id is required")
    return config, strategy, ""


def _prepare_live_accounts(
    window: dict,
    native_to_contract: dict,
    initial_positions_raw: list | None,
    day_accounts_raw: list | None,
    opening_account: dict | None,
) -> tuple[dict, Decimal | None, list]:
    day_accounts = {
        item["trading_day"]: item for item in (day_accounts_raw or ()) if item.get("trading_day")
    }
    if window["warmup_only"]:
        return day_accounts, None, []

    execution_day = window["execution_day"]
    prior_day = max((day for day in day_accounts if day < execution_day), default="")
    prior_acct = day_accounts.get(prior_day)
    live_start_balance = None
    if opening_account and opening_account["trading_day"] != execution_day:
        raise ValueError(f"opening account belongs to {opening_account['trading_day']}, expected {execution_day}")
    if opening_account or execution_day in day_accounts:
        first_acct = opening_account or day_accounts[execution_day]
        base = first_acct["pre_balance"] + first_acct["deposit"] - first_acct["withdraw"]
        if opening_account:
            base += first_acct["close_profit"] - first_acct["commission"]
        if base > 0:
            live_start_balance = base
    elif prior_acct and prior_acct["balance"] > 0:
        live_start_balance = prior_acct["balance"]

    source_positions = list(initial_positions_raw or ())
    from_prior_close = False
    if opening_account:
        source_positions = opening_account["positions"]
    elif not source_positions and prior_acct:
        source_positions = list(prior_acct.get("positions", ()))
        from_prior_close = True

    seeded_positions = []
    for pos in source_positions:
        native = f"{pos['venue']}/{pos['symbol']}"
        if native_to_contract and native not in native_to_contract:
            continue
        ref_day = pos.get("trading_day") or execution_day
        contract = native_to_contract.get(native) or reconcile_live.canonical_contract(
            pos["venue"], pos["symbol"], ref_day
        )
        today_lots = pos.get("today_lots") or Decimal(0)
        yesterday_lots = pos.get("yesterday_lots") or Decimal(0)
        total_lots = today_lots + yesterday_lots
        if total_lots <= 0:
            continue
        raw_cost = pos.get("cost")
        if from_prior_close:
            seeded_positions.append({
                "contract": contract,
                "side": pos["side"],
                "lots": total_lots,
                "today": False,
            })
        else:
            if yesterday_lots > 0:
                seeded_positions.append({
                    "contract": contract,
                    "side": pos["side"],
                    "lots": yesterday_lots,
                    "today": False,
                    "cost": raw_cost if not today_lots else None,
                    "price": pos.get("price"),
                })
            if today_lots > 0:
                seeded_positions.append({
                    "contract": contract,
                    "side": pos["side"],
                    "lots": today_lots,
                    "today": True,
                    "cost": raw_cost,
                    "yesterday_lots": yesterday_lots,
                    "price": pos.get("price"),
                })
    return day_accounts, live_start_balance, seeded_positions


def reconcile_records(
    lab_directory: Path,
    *,
    instance: Instance,
    steps: list,
    recorded_raw: list,
    live_fills_raw: list,
    strategy_orders=(),
    publication=None,
    initial_positions_raw: list | None = None,
    day_accounts_raw: list | None = None,
    opening_account: dict | None = None,
    account_id: str = "",
    settlement_statement: bytes | None = None,
    events: list | None = None,
    trading_account: Path | None = None,
    run_id: str = "",
    dataset_version: str = "",
    strategy_source: Path | None = None,
    fallback_source: Path | None = None,
    dataset=None,
    begin_day: str = "",
    end_day: str = "",
    deposit: Decimal | None = None,
    price_tol: Decimal = Decimal(0),
    volume_tol: Decimal = Decimal(0),
    roll_yield_tol: Decimal = Decimal("0.00000001"),
    weight_tol: Decimal = Decimal("0.000001"),
    fill_price_tol: Decimal = Decimal(0),
    account_tol: Decimal = Decimal("0.01"),
) -> dict:
    """Reconcile in-memory live strategy records against a Lab backtest replay."""
    instance_id = instance.id
    if not steps:
        raise ValueError(f"strategy instance {instance_id} recorded no steps")
    minutes = reconcile_live.PERIOD_MINUTES.get(instance.period)
    if minutes is None:
        raise ValueError(f"unsupported strategy period: {instance.period}")

    first_step_day = steps[0][1].bars[0].trading_day
    symbols, native_to_symbol, native_to_contract = reconcile_live.instance_symbol_maps(
        instance, first_step_day
    )
    window = _extract_live_window(
        instance, steps, recorded_raw, native_to_symbol, native_to_contract, begin_day, end_day
    )
    day_accounts, live_start_balance, seeded_positions = _prepare_live_accounts(
        window, native_to_contract, initial_positions_raw, day_accounts_raw, opening_account
    )
    effective_deposit = deposit if deposit is not None and deposit > 0 else live_start_balance
    replay_end_day = window["end_day"]
    config, strategy, reference_version = _resolve_backtest_spec(
        lab_directory,
        instance,
        symbols=symbols,
        minutes=minutes,
        first_step_day=first_step_day,
        last_step_day=replay_end_day,
        trading_account=trading_account,
        run_id=run_id,
        dataset_version=dataset_version,
        strategy_source=strategy_source,
        fallback_source=fallback_source,
        deposit=effective_deposit,
    )

    store = dataset if dataset is not None else Dataset(lab_directory)
    replayed = reconcile_diff.replay_backtest(
        store,
        config,
        strategy,
        begin_ms=steps[0][1].bars[0].end_ms,
        end_ms=window["last_ms"],
        execute_from_ms=window["execute_from_ms"],
        initial_positions=seeded_positions,
    )

    # Align backtest step bars & decisions to the live instance window.
    bt_step_bars = {
        key: val for key, val in replayed["bars"].items()
        if window["begin_day"] <= val["trading_day"] <= window["end_day"]
    }
    decision_times = {key[0] for key in bt_step_bars}
    bt_decisions = {
        end_ms: val for end_ms, val in replayed["decisions"].items()
        if end_ms in decision_times
    }
    has_pit_snapshot = bool(instance.HasField("warmup") and instance.warmup.pit_snapshots)
    bar_summary, bar_diffs = reconcile_diff.compare_bar_maps(
        window["step_bars"],
        bt_step_bars,
        price_tol,
        volume_tol,
        roll_yield_tol,
        include_series_fields=True,
        include_pit_fields=has_pit_snapshot,
        cold_start_ms=steps[0][1].bars[0].end_ms if window["warmup_steps"] == 0 else None,
    )
    bar_diff_times = {item["end_ms"] for item in bar_diffs}
    decision_summary, decision_diffs = reconcile_diff.compare_decisions(
        window["decisions"], bt_decisions, bar_diff_times, weight_tol
    )

    # Compare raw per-contract bars in Trading's `bars.sqlite` against Warehouse.
    live_recorded_bars = window["recorded_bars"]
    wh_recorded = {
        key: val for key, val in reconcile_diff.warehouse_contract_bars(
            replayed["data"], window["recorded_contracts"], minutes, window["begin_day"], window["end_day"]
        ).items()
        if window["recorded_start_ms"] <= key[0] and (window["last_ms"] is None or key[0] <= window["last_ms"])
    }
    recorded_summary, recorded_diffs = reconcile_diff.compare_bar_maps(
        live_recorded_bars, wh_recorded, price_tol, volume_tol, roll_yield_tol,
        include_series_fields=False,
    )

    account_fills, live_fills, other_fills = [], [], []
    for fill in live_fills_raw:
        day = fill["trading_day"]
        if not (window["begin_day"] <= day <= window["end_day"]):
            continue
        native = f"{fill['venue']}/{fill['symbol']}"
        contract = native_to_contract.get(native) or reconcile_live.canonical_contract(
            fill["venue"], fill["symbol"], day
        )
        account_fills.append({**fill, "contract": contract})
        if fill["strategy_instance"] == instance_id:
            live_fills.append({**fill, "contract": contract})
        else:
            other_fills.append({
                **reconcile_diff.fill_evidence(fill), "trading_day": day, "contract": contract,
                "side": fill["side"], "offset": fill["offset"], "strategy_instance": fill["strategy_instance"],
                "source": "strategy" if fill["strategy_instance"] else "external" if fill["external"] else "manual",
            })
    fill_window_begin = window["fill_begin_day"]
    bt_fills = []
    sequences = {batch.bars[0].end_ms: seq for seq, batch, _ in steps}
    for row in replayed["fills"].iter_rows(named=True):
        day = row["trading_day"].isoformat() if hasattr(row["trading_day"], "isoformat") else str(row["trading_day"])
        if not (fill_window_begin <= day <= window["end_day"]):
            continue
        decision_ms, reference_open = replayed["order_benchmarks"][row["order"]]
        bt_fills.append({
            "target_sequence": sequences.get(decision_ms), "decision_ms": decision_ms,
            "reference_open": reference_open, "trade_id": row["fill"], "order_id": row["order"],
            "trading_day": day,
            "contract": row["contract"],
            "side": row["side"],
            "offset": row["offset"],
            "quantity": Decimal(row["quantity"]),
            "price": Decimal(row["price"]),
        })
    orders = [{**o, "contract": reconcile_live.canonical_contract(o["venue"], o["symbol"], o["trading_day"])}
              for o in strategy_orders if window["begin_day"] <= o["trading_day"] <= window["end_day"]]
    fill_summary, fill_rows = reconcile_diff.compare_fills(live_fills, bt_fills, fill_price_tol, orders=orders,
                                                          tick_lookup=reconcile_diff.tick_lookup(replayed["contracts"]))
    now = datetime.datetime.now(BEIJING)
    # An account snapshot during an open session is not its closing balance.
    close_minute = max(
        (
            end
            for symbol in symbols
            for start, end in asterion_engine.trading_sessions(*symbol.split("/")[:2])
            if start < 18 * 60
        ),
        default=15 * 60,
    )
    closed_through = now.date()
    if now.hour * 60 + now.minute < close_minute:
        closed_through -= datetime.timedelta(days=1)
    expected_days = set()
    if not window["warmup_only"]:
        data = replayed["data"]
        for contract in replayed["contracts"]:
            name = contract["symbol"]
            exchange = name.split("/", 1)[0]
            life = data.contract_life(exchange, name)
            expected_days.update(data.contract_days(exchange, life, fill_window_begin, replay_end_day))
    account_summary, account_diffs = reconcile_diff.compare_accounts(
        day_accounts, replayed["settlements"], initial_deposit=config.deposit,
        execution_day=window["execution_day"], fill_begin_day=fill_window_begin, end_day=replay_end_day,
        closed_through=closed_through.isoformat(),
        warmup_only=window["warmup_only"], expected_days=expected_days, account_tol=account_tol,
        closing_positions=replayed["closing_positions"], opening_account=opening_account,
    )
    prior_day = max((d for d in day_accounts if d < window["execution_day"]), default="")
    opening_source = ("warmup" if window["warmup_only"] else "snapshot" if opening_account
                      else "positions" if initial_positions_raw else "prior_close" if prior_day else "unknown")
    if opening_source == "prior_close":
        gap_begin = (datetime.date.fromisoformat(prior_day) + datetime.timedelta(days=1)).isoformat()
        gap_end = (datetime.date.fromisoformat(window["execution_day"]) - datetime.timedelta(days=1)).isoformat()
        if gap_begin <= gap_end and any(
            data.contract_days(name.split("/")[0], data.contract_life(name.split("/")[0], name), gap_begin, gap_end)
            for item in replayed["contracts"] for name in (item["symbol"],)
        ):
            opening_source = "unknown"
        if any(f["strategy_instance"] != instance_id and f["trading_day"] == window["execution_day"]
               and (not f.get("received_ms") or f["received_ms"] <= window["execute_from_ms"]) for f in live_fills_raw):
            opening_source = "unknown"
    closed_days = {day for day in expected_days if day <= closed_through.isoformat()}
    step_days = {bar["trading_day"] for bar in window["step_bars"].values()}
    replay_step_days = {bar["trading_day"] for bar in bt_step_bars.values()}
    account_summary["missing_live_steps"] = sorted(closed_days.intersection(replay_step_days) - step_days)
    account_summary["ok"] &= not account_summary["missing_live_steps"] and opening_source != "unknown"
    statement_summary, statement_diffs = reconcile_statement.compare(
        settlement_statement, account_id, closed_days | {
            d for d in day_accounts if not window["warmup_only"] and fill_window_begin <= d <= min(window["end_day"], closed_through.isoformat())
        }, day_accounts, account_fills, account_tol, fill_window_begin, min(window["end_day"], closed_through.isoformat()),
    )
    overall_ok = (
        bar_summary["ok"]
        and recorded_summary["ok"]
        and decision_summary["ok"]
        and fill_summary["ok"]
        and account_summary["ok"]
        and statement_summary["status"] != "mismatch"
    )
    return {
        "ok": overall_ok,
        "metadata": {
            "instance_id": instance_id,
            "run_id": run_id,
            "package": f"{instance.package_name}/{instance.package_version}",
            "dataset_version": config.dataset_version,
            "reference_dataset_version": reference_version,
            "published_dataset_version": publication.dataset_version if publication else "",
            "published_run_id": publication.run_id if publication else "",
            "warmup_dataset_version": instance.warmup.dataset_version,
            "period": "day" if minutes == 0 else f"{minutes}m",
            "symbols": list(config.symbols),
            "slippage_ticks": config.slippage_ticks,
            "competing_flow_multiple": config.competing_flow_multiple,
            "initial_equity": reconcile_live.format_decimal(config.deposit),
            "initial_positions": len(seeded_positions),
            "opening_source": opening_source,
            "window_begin_day": window["begin_day"],
            "window_end_day": window["end_day"],
            "fill_window_begin": fill_window_begin,
            "warmup_only": window["warmup_only"],
        },
        "summary": {
            "bars": bar_summary,
            "recorded_bars": recorded_summary,
            "decisions": decision_summary,
            "fills": fill_summary,
            "account": account_summary,
            "statement": statement_summary,
        },
        "bar_diffs": bar_diffs,
        "recorded_bar_diffs": recorded_diffs,
        "decision_diffs": decision_diffs,
        "fill_diffs": [row for row in fill_rows if row["kind"] not in ("matched", "unfilled_order")],
        "unfilled_orders": [row for row in fill_rows if row["kind"] == "unfilled_order"],
        "matched_fills": [row for row in fill_rows if row["kind"] == "matched"],
        "other_fills": other_fills,
        "opening_positions": replayed["opening_positions"],
        "account_diffs": account_diffs,
        "statement_diffs": statement_diffs,
        "events": list(events or ()),
    }


def reconcile(
    trading_account: Path,
    lab_directory: Path,
    *,
    instance_id: str = "",
    run_id: str = "",
    dataset_version: str = "",
    strategy_source: Path | None = None,
    fallback_source: Path | None = None,
    dataset=None,
    settlement_statement: bytes | None = None,
    begin_day: str = "",
    end_day: str = "",
    deposit: Decimal | None = None,
    price_tol: Decimal = Decimal(0),
    volume_tol: Decimal = Decimal(0),
    roll_yield_tol: Decimal = Decimal("0.00000001"),
    weight_tol: Decimal = Decimal("0.000001"),
    fill_price_tol: Decimal = Decimal(0),
    account_tol: Decimal = Decimal("0.01"),
) -> dict:
    """Reconcile a Trading strategy instance against a Lab backtest on the same dataset version."""
    instance_id = instance_id or reconcile_live.default_instance_id(trading_account)
    live_run = reconcile_live.read_live_run(trading_account, instance_id)
    instance = live_run["instance"]
    steps = live_run["steps"]
    if not steps:
        raise ValueError(f"strategy instance {instance_id} recorded no steps")
    first_step_day = steps[0][1].bars[0].trading_day
    _, _, native_to_contract = reconcile_live.instance_symbol_maps(instance, first_step_day)
    recorded_raw = reconcile_live.read_recorded_bars(
        trading_account, instance.period, set(native_to_contract),
        *recording_bounds(steps, begin_day, end_day),
    )
    journal = reconcile_live.read_live_fills(trading_account, instance_id)
    day_accounts_raw = reconcile_live.read_live_day_accounts(trading_account)
    manifest = trading_account / "strategies/packages" / instance.package_name / instance.package_version / "strategy.json"
    publication = json_format.Parse(manifest.read_text(), Manifest()).research if manifest.is_file() else None
    return reconcile_records(
        lab_directory,
        instance=instance,
        steps=steps,
        recorded_raw=recorded_raw,
        live_fills_raw=journal["fills"] + journal["other_fills"],
        strategy_orders=journal["orders"],
        publication=publication,
        opening_account=live_run["opening_account"],
        account_id=trading_account.name, settlement_statement=settlement_statement,
        day_accounts_raw=day_accounts_raw,
        events=live_run["events"],
        trading_account=trading_account,
        run_id=run_id,
        dataset_version=dataset_version,
        strategy_source=strategy_source,
        fallback_source=fallback_source,
        dataset=dataset,
        begin_day=begin_day,
        end_day=end_day,
        deposit=deposit,
        price_tol=price_tol,
        volume_tol=volume_tol,
        roll_yield_tol=roll_yield_tol,
        weight_tol=weight_tol,
        fill_price_tol=fill_price_tol,
        account_tol=account_tol,
    )


def _decode_wire_position(pos) -> dict | None:
    side = reconcile_live.SIDE_NAMES.get(pos.side)
    today_lots = reconcile_live.wire_decimal(pos.today_lots) or Decimal(0)
    yesterday_lots = reconcile_live.wire_decimal(pos.yesterday_lots) or Decimal(0)
    if not side or (today_lots <= 0 and yesterday_lots <= 0):
        return None
    return {
        "trading_day": pos.trading_day,
        "venue": pos.instrument.exchange,
        "symbol": pos.instrument.symbol,
        "side": side,
        "today_lots": today_lots,
        "yesterday_lots": yesterday_lots,
        "cost": reconcile_live.wire_decimal(pos.cost) if pos.HasField("cost") else None,
        "price": reconcile_live.wire_decimal(pos.price) if pos.HasField("price") else None,
    }


def reconcile_rpc(lab_directory: Path, request, *, dataset=None, **tolerances) -> dict:
    """Reconcile a `lab.ReconcileLive` RPC request into a report dict."""
    if not request.HasField("instance"):
        raise ValueError("reconciliation requires a strategy instance")
    steps = [
        (
            step.sequence or step.input.sequence,
            step.input,
            step.decision if step.HasField("decision") else None,
        )
        for step in request.steps
    ]
    recorded_raw = [
        (bar.end_ms, f"{bar.instrument.exchange}/{bar.instrument.symbol}", bar)
        for bar in request.recorded_bars
    ]
    live_fills_raw = []
    for fill in request.live_fills:
        side = reconcile_live.SIDE_NAMES.get(fill.side)
        offset = reconcile_live.OFFSET_NAMES.get(fill.offset)
        qty = reconcile_live.wire_decimal(fill.lots)
        price = reconcile_live.wire_decimal(fill.price)
        if not side or not offset or qty is None or qty <= 0 or price is None or not fill.HasField("strategy_instance"):
            raise ValueError(f"incomplete Trading fill {fill.id} on {fill.trading_day}")
        live_fills_raw.append({
            "trade_id": fill.id, "order_id": fill.order_id, "strategy_instance": fill.strategy_instance,
            "target_sequence": fill.target_sequence if fill.HasField("target_sequence") else None,
            "leg": fill.leg if fill.HasField("leg") else None, "external": fill.external, "received_ms": fill.received_ms,
            "trading_day": fill.trading_day,
            "venue": fill.instrument.exchange,
            "symbol": fill.instrument.symbol,
            "side": side,
            "offset": offset,
            "quantity": qty,
            "price": price,
        })
    initial_positions_raw = [
        decoded
        for pos in request.initial_positions
        if (decoded := _decode_wire_position(pos)) is not None
    ]
    day_accounts_raw = []
    for acct in request.day_accounts:
        bal = reconcile_live.wire_decimal(acct.balance) if acct.HasField("balance") else None
        pre = reconcile_live.wire_decimal(acct.pre_balance) if acct.HasField("pre_balance") else None
        if not acct.trading_day or (bal is None and pre is None):
            continue
        day_accounts_raw.append({
            "trading_day": acct.trading_day,
            "pre_balance": pre or Decimal(0),
            "balance": bal or Decimal(0),
            "commission": (
                reconcile_live.wire_decimal(acct.commission) if acct.HasField("commission") else None
            ) or Decimal(0),
            "close_profit": (
                reconcile_live.wire_decimal(acct.close_profit) if acct.HasField("close_profit") else None
            ) or Decimal(0),
            "position_profit": (
                reconcile_live.wire_decimal(acct.position_profit) if acct.HasField("position_profit") else None
            ) or Decimal(0),
            "margin": (
                reconcile_live.wire_decimal(acct.margin) if acct.HasField("margin") else None
            ) or Decimal(0),
            "deposit": (
                reconcile_live.wire_decimal(acct.deposit) if acct.HasField("deposit") else None
            ) or Decimal(0),
            "withdraw": (
                reconcile_live.wire_decimal(acct.withdraw) if acct.HasField("withdraw") else None
            ) or Decimal(0),
            "positions": [
                decoded
                for pos in acct.positions
                if (decoded := _decode_wire_position(pos)) is not None
            ],
        })
    deposit = reconcile_live.wire_decimal(request.deposit) if request.HasField("deposit") else None
    strategy_orders_raw = []
    for o in request.strategy_orders:
        side = reconcile_live.SIDE_NAMES.get(o.side)
        offset = reconcile_live.OFFSET_NAMES.get(o.offset)
        qty = reconcile_live.wire_decimal(o.lots)
        filled = reconcile_live.wire_decimal(o.filled_lots) if o.HasField("filled_lots") else None
        if not side or not offset or qty is None or qty <= 0:
            raise ValueError(f"incomplete Trading order {o.reference.order_id} on {o.trading_day}")
        strategy_orders_raw.append({
            "order_id": o.reference.order_id,
            "trading_day": o.trading_day,
            "venue": o.instrument.exchange,
            "symbol": o.instrument.symbol,
            "side": side,
            "offset": offset,
            "target_sequence": o.target_sequence if o.HasField("target_sequence") else None,
            "leg": o.leg if o.HasField("leg") else None,
            "quantity": qty,
            "reported_filled": filled,
        })
    return reconcile_records(
        lab_directory,
        instance=request.instance,
        steps=steps,
        recorded_raw=recorded_raw,
        live_fills_raw=live_fills_raw,
        publication=request.publication,
        strategy_orders=strategy_orders_raw,
        initial_positions_raw=initial_positions_raw,
        opening_account=reconcile_live.decode_day_close(request.opening_account),
        account_id=request.account_id,
        settlement_statement=request.settlement_statement if request.HasField("settlement_statement") else None,
        day_accounts_raw=day_accounts_raw,
        run_id=request.run_id,
        dataset_version=request.dataset_version,
        fallback_source=Path(request.repository) if request.repository else None,
        dataset=dataset,
        begin_day=request.begin_day,
        end_day=request.end_day,
        deposit=deposit if deposit and deposit > 0 else None,
        **tolerances,
    )


def format_report(report: dict) -> str:
    meta = report["metadata"]
    summary = report["summary"]
    status = "发现差异" if not report["ok"] else "核对通过" if summary["statement"]["status"] == "matched" else "内部核平"
    if report["ok"] and summary["account"]["pending_days"]:
        status = "待结算"
    lines = [
        f"实盘 ↔ 回测对账结果: {status}" + ("（仅预热）" if meta.get("warmup_only") else ""),
        f"  实例: {meta['instance_id']} ({meta['package']})"
        + (f" | 回测: {meta['run_id']}" if meta["run_id"] else ""),
        f"  数据版本: {meta['dataset_version'][:12]} | 周期: {meta['period']} | "
        f"区间: {meta['window_begin_day']} ~ {meta['window_end_day']}",
    ]
    b = summary["bars"]
    lines.append(
        f"  [策略输入 K 线] {'OK' if b['ok'] else 'DIFF'} "
        f"一致={b['matched']} 差异={b['mismatched']} 实盘缺={b['missing_in_live']} "
        f"实盘多={b['extra_in_live']} 最大收盘差={b['max_close_diff']} 最大量差={b['max_volume_diff']}"
    )
    r = summary["recorded_bars"]
    lines.append(
        f"  [bars.sqlite]   {'OK' if r['ok'] else 'DIFF'} "
        f"一致={r['matched']} 差异={r['mismatched']} 实盘缺={r['missing_in_live']} "
        f"实盘多={r['extra_in_live']} 最大收盘差={r['max_close_diff']} 最大量差={r['max_volume_diff']}"
    )
    d = summary["decisions"]
    lines.append(
        f"  [目标仓位决策]   {'OK' if d['ok'] else 'DIFF'} "
        f"一致={d['matched']} 差异={d['mismatched']} 实盘缺={d['missing_in_live']} 实盘多={d['extra_in_live']}"
    )
    f = summary["fills"]
    slip_text = (
        f" 次根开盘滑点均值={f['mean_slippage_ticks']}跳 P90={f['p90_slippage_ticks']}跳"
        + f" 相对回测P90={f['p90_relative_ticks']}跳"
        if f.get("slippage_samples")
        else ""
    )
    lines.append(
        f"  [成交明细]       {'OK' if f['ok'] else 'DIFF'} "
        f"实盘={f['live_fill_count']}笔 回测={f['backtest_fill_count']}笔 "
        f"一致={f['matched']} 差异={f['mismatched']} 仅实盘={f['live_only']} "
        f"仅回测={f['backtest_only']} 最大均价差={f['max_price_diff']}{slip_text}"
    )
    acct = summary.get("account")
    if acct and acct.get("days", 0) > 0:
        lines.append(
            f"  [账户结算与费用] {'OK' if acct['ok'] else 'DIFF'} "
            f"一致={acct['matched']}/{acct['days']}日"
            + (f" 手续费差={acct['commission_diff']} 保证金差={acct['margin_diff']} "
               f"净盈亏差={acct['net_pnl_diff']} 结算权益差={acct['balance_diff']}"
               if acct["commission_diff"] is not None else "")
        )
    if acct:
        for field, label in (("matched_days", "已核交易日"), ("pending_days", "待结算"), ("missing_in_live", "缺柜台结算"),
                             ("missing_in_backtest", "缺回测结算"), ("missing_live_steps", "策略缺日")):
            if acct[field]:
                lines.append(f"  {label}: " + ", ".join(acct[field]))
    lines.append(f"  独立柜台结算单 {summary['statement']['status']}")
    for title, items in (
        ("独立柜台结算单差异", report["statement_diffs"]),
        ("策略输入 K 线差异", report["bar_diffs"]),
        ("bars.sqlite 差异", report["recorded_bar_diffs"]),
        ("目标仓位差异", report["decision_diffs"]),
        ("成交差异", report["fill_diffs"]),
        ("账户结算与费用差异", report.get("account_diffs", ())),
    ):
        if items:
            lines.append(f"\n{title}（共 {len(items)} 条，展示前 10 条）：")
            for item in items[:10]:
                lines.append("  - " + json.dumps(item, ensure_ascii=False))
    return "\n".join(lines)


def isolated(lab_directory: Path, request, *, trading_account=None, terminal_data=None, **tolerances) -> dict:
    """Replay exactly one recorded instance with fresh imports of its frozen strategy and dependencies."""
    from asterion.lab_pb2 import ReconcileResult

    arguments = ["--rpc", str(lab_directory)]
    if trading_account is not None:
        arguments.extend(("--trading-account", str(trading_account)))
    if terminal_data is not None:
        arguments.extend(("--terminal-data", str(terminal_data)))
    for name, value in tolerances.items():
        arguments.extend(("--" + name.replace("_", "-"), str(value)))
    output = asyncio.run(worker.output("asterion_lab.reconcile", *arguments, input=request.SerializeToString(), timeout=None))
    return json.loads(ReconcileResult.FromString(output).report)


def main(argv=None):
    if argv is None and len(sys.argv) >= 3 and sys.argv[1] == "--rpc":
        from asterion.lab_pb2 import ReconcileLive, ReconcileResult

        parser = argparse.ArgumentParser()
        parser.add_argument("lab_directory", type=Path)
        parser.add_argument("--trading-account", type=Path)
        parser.add_argument("--terminal-data", type=Path)
        for name in ("price", "volume", "weight", "fill-price", "account"):
            parser.add_argument(f"--{name}-tol", type=Decimal, default=argparse.SUPPRESS)
        options = vars(parser.parse_args(sys.argv[2:]))
        lab_directory = options.pop("lab_directory")
        account = options.pop("trading_account")
        terminal = options.pop("terminal_data")
        dataset = Dataset(lab_directory, history=Endpoint(terminal)) if terminal else None

        output = os.fdopen(os.dup(1), "wb")
        os.dup2(2, 1)
        request = ReconcileLive.FromString(sys.stdin.buffer.read())
        try:
            if request.trading_connection:
                from asterion_lab.post_close_trading import TradingReader, collect_instance

                reader = TradingReader(terminal, request.trading_connection)
                collect_instance(reader, request, reader.read("get_strategies").packages)
            if account is None:
                report = reconcile_rpc(lab_directory, request, dataset=dataset, **options)
            else:
                report = reconcile(
                    account, lab_directory, instance_id=request.instance.id, run_id=request.run_id,
                    dataset_version=request.dataset_version, begin_day=request.begin_day, end_day=request.end_day,
                    settlement_statement=request.settlement_statement if request.HasField("settlement_statement") else None,
                    fallback_source=Path(request.repository) if request.repository else None,
                    deposit=reconcile_live.wire_decimal(request.deposit), dataset=dataset, **options,
                )
        except Exception as error:
            print(f"Warehouse {request.dataset_version or '—'} · {error}", file=sys.stderr)
            sys.exit(1)
        output.write(ReconcileResult(ok=report["ok"], report=json.dumps(report, ensure_ascii=False)).SerializeToString())
        output.flush()
        return

    parser = argparse.ArgumentParser(
        description="Reconcile Trading recorded bars/decisions/fills vs Lab backtest"
    )
    parser.add_argument("--trading-account", required=True, type=Path, help="Trading data/<account> directory")
    parser.add_argument("--lab-dir", required=True, type=Path, help="Lab data directory (runs/ & warehouse-cache/)")
    parser.add_argument("--instance", default="", help="Strategy instance ID (defaults to instance.pb)")
    parser.add_argument("--run-id", default="", help="Existing Lab backtest run ID to compare against")
    parser.add_argument("--dataset-version", default="", help="Pinned Warehouse dataset version SHA-256")
    parser.add_argument("--strategy-source", type=Path, help="Explicit strategy source override, including for a frozen run")
    parser.add_argument("--begin-day", default="", help="Filter start trading day YYYY-MM-DD")
    parser.add_argument("--end-day", default="", help="Filter end trading day YYYY-MM-DD")
    parser.add_argument("--deposit", default="", help="Explicit starting deposit override")
    parser.add_argument("--price-tol", default="0", help="Allowed OHLC price delta")
    parser.add_argument("--volume-tol", default="0", help="Allowed volume/OI delta")
    parser.add_argument("--weight-tol", default="0.000001", help="Allowed target weight delta")
    parser.add_argument("--fill-price-tol", default="0", help="Allowed fill VWAP slippage delta")
    parser.add_argument("--account-tol", default="0.01", help="Allowed daily fee/margin/balance delta")
    parser.add_argument("--output", type=Path, default=None, help="Write full JSON report to this path")
    args = parser.parse_args(argv)

    report = reconcile(
        args.trading_account,
        args.lab_dir,
        instance_id=args.instance,
        run_id=args.run_id,
        dataset_version=args.dataset_version,
        strategy_source=args.strategy_source,
        begin_day=args.begin_day,
        end_day=args.end_day,
        deposit=Decimal(args.deposit) if args.deposit else None,
        price_tol=Decimal(args.price_tol),
        volume_tol=Decimal(args.volume_tol),
        weight_tol=Decimal(args.weight_tol),
        fill_price_tol=Decimal(args.fill_price_tol),
        account_tol=Decimal(args.account_tol),
    )
    print(format_report(report))
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    sys.exit(0 if report["ok"] else 1)


if __name__ == "__main__":
    main()
