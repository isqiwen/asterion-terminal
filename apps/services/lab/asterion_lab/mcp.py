"""Model Context Protocol (MCP) stdio server exposing Asterion Lab for AI research.

Run with the bundled Python runtime:
    python3 -I -B -m asterion_lab.mcp [--root <asterion-root>] [--repository <research-dir>]

Strictly research-only: reads fixed Warehouse versions, reads/writes user
modules under `<root>/research/`, and runs factor evaluations, backtests,
parameter sweeps, slippage stress tests, and walk-forward validations through
Lab's deterministic engine. Never touches live trading execution or orders.
"""
import argparse
import asyncio
import json
import math
import os
from pathlib import Path
import sys
import time
import uuid

from asterion.common_pb2 import Period
from asterion.lab_pb2 import (
    Backtest,
    EvaluateFactor,
    ExtraFactor,
    ParameterValues,
    Request,
    RunState,
    Sweep,
    SweepStrategy,
    TaskKind,
    WalkForward,
)

from asterion_lab.client import LabCallError, LabClient, default_root, live_endpoint
from asterion_lab.ledger import (
    SEAT_ROLES,
    SEAT_STATES,
    SESSION_STATUSES,
    STAGES,
    ResearchLedger,
)
from asterion_lab.runs import COMPETING_FLOW, DEPOSIT, SLIPPAGE_STRESS
from asterion_lab.red_team import barrier_check, red_team_audit
from asterion_lab.version import COMMIT, VERSION
from asterion_lab.wire import PERIODS, parameters as write_parameters

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "asterion-lab", "version": f"{VERSION} ({COMMIT})"}

_PERIOD_BY_NAME = {
    "day": Period.PERIOD_DAY,
    "1m": Period.PERIOD_MINUTES_1,
    "5m": Period.PERIOD_MINUTES_5,
    "10m": Period.PERIOD_MINUTES_10,
    "15m": Period.PERIOD_MINUTES_15,
    "30m": Period.PERIOD_MINUTES_30,
    "60m": Period.PERIOD_MINUTES_60,
}

_STATE_NAME = {
    RunState.RUN_STATE_UNSPECIFIED: "pending",
    RunState.RUN_STATE_RUNNING: "running",
    RunState.RUN_STATE_SUCCEEDED: "succeeded",
    RunState.RUN_STATE_FAILED: "failed",
    RunState.RUN_STATE_STOPPED: "stopped",
    RunState.RUN_STATE_INTERRUPTED: "interrupted",
}

_TASK_KIND_NAME = {
    TaskKind.TASK_KIND_BACKTEST: "backtest",
    TaskKind.TASK_KIND_SWEEP: "sweep",
    TaskKind.TASK_KIND_BATCH: "batch",
    TaskKind.TASK_KIND_SLIPPAGE_STRESS: "slippage",
    TaskKind.TASK_KIND_CAPACITY_CURVE: "capacity",
    TaskKind.TASK_KIND_ROLLING: "rolling",
    TaskKind.TASK_KIND_FACTOR: "factor",
    TaskKind.TASK_KIND_FACTOR_BATCH: "factor_batch",
}


def _gen_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _parse_period(value) -> int:
    if value is None or value == "" or value == 0 or value == "day":
        return Period.PERIOD_DAY
    if isinstance(value, int):
        key = f"{value}m"
    else:
        key = str(value).strip().lower()
        if key.isdigit():
            key = f"{key}m"
    if key not in _PERIOD_BY_NAME:
        raise ValueError(f"unsupported period: {value!r}; expected day, 1m, 5m, 10m, 15m, 30m, 60m")
    return _PERIOD_BY_NAME[key]


def _period_name(period: int) -> str:
    raw = PERIODS.get(period, "day")
    return "day" if raw == "day" else f"{raw}m"


def _param_value_to_python(value):
    kind = value.WhichOneof("value")
    if kind == "flag":
        return bool(value.flag)
    if kind == "integer":
        return int(value.integer)
    if kind == "number":
        return float(value.number)
    if kind == "text":
        return value.text
    return None


def _write_param_value(target, value):
    if isinstance(value, bool):
        target.flag = value
    elif isinstance(value, int):
        target.integer = value
    elif isinstance(value, float):
        target.number = value
    elif isinstance(value, str):
        target.text = value
    else:
        raise ValueError(f"unsupported parameter value type: {type(value).__name__}")


def _set_decimal(target, value):
    if value is not None and str(value) != "":
        target.text = str(value)


def _summary_to_dict(summary) -> dict:
    return {
        "id": summary.id,
        "strategy": summary.strategy,
        "state": _STATE_NAME.get(summary.state, "unknown"),
        "error": summary.error or None,
        "dataset_version": summary.pinned.dataset_version,
        "commit": summary.pinned.commit,
        "changes": summary.pinned.changes or None,
        "symbols": list(summary.symbols),
        "first_day": summary.first_day,
        "last_day": summary.last_day,
        "period": _period_name(summary.period),
        "competing_flow_multiple": summary.settings.competing_flow_multiple,
        "params": {k: _param_value_to_python(v) for k, v in summary.params.items()},
        "metrics": dict(summary.metrics),
        "sweep_id": summary.sweep_id or None,
        "label": summary.label or None,
        "started_ms": summary.started_ms,
        "finished_ms": summary.finished_ms if summary.HasField("finished_ms") else None,
    }


def _horizon_to_dict(h) -> dict:
    return {
        "horizon": h.horizon,
        "days": h.days,
        "ic_mean": h.mean if h.HasField("mean") else None,
        "ic_std": h.deviation if h.HasField("deviation") else None,
        "icir": h.ir if h.HasField("ir") else None,
        "t": h.t if h.HasField("t") else None,
        "t_hac": h.t_hac if h.HasField("t_hac") else None,
        "positive_share": h.positive_share if h.HasField("positive_share") else None,
        "linear_ic_mean": h.linear_ic_mean if h.HasField("linear_ic_mean") else None,
        "linear_ic_ir": h.linear_ic_ir if h.HasField("linear_ic_ir") else None,
    }


def _factor_result_to_dict(result, *, include_days: bool = False) -> dict:
    data = {
        "id": result.id,
        "factor": result.evaluation.factor,
        "extra_factors": [e.factor for e in result.evaluation.extra_factors],
        "params": {k: _param_value_to_python(v) for k, v in result.evaluation.params.items()},
        "dataset_version": result.pinned.dataset_version,
        "commit": result.pinned.commit,
        "changes": result.pinned.changes or None,
        "evaluated_ms": result.evaluated_ms,
        "first_day": result.evaluation.first_day,
        "last_day": result.evaluation.last_day,
        "holdout_day": result.evaluation.holdout_day or None,
        "period": _period_name(result.evaluation.period),
        "symbols": list(result.symbols),
        "skipped": [{"symbol": s.symbol, "reason": s.reason} for s in result.skipped],
        "horizons": [_horizon_to_dict(h) for h in result.horizons],
        "development_horizons": [_horizon_to_dict(h) for h in result.development_horizons],
        "holdout_horizons": [_horizon_to_dict(h) for h in result.holdout_horizons],
        "groups": [
            {
                "group": g.group,
                "mean_return": g.mean_return if g.HasField("mean_return") else None,
                "turnover": g.turnover if g.HasField("turnover") else None,
            }
            for g in result.groups
        ],
        "autocorr": result.autocorr if result.HasField("autocorr") else None,
        "half_life": result.half_life if result.HasField("half_life") else None,
    }
    if result.factor_names:
        data["factor_names"] = list(result.factor_names)
        data["correlations"] = [
            {
                "value": c.value if c.HasField("value") else None,
                "days": c.days,
                "samples": c.samples,
            }
            for c in result.correlations
        ]
    if include_days:
        data["days"] = [
            {
                "trading_day": d.trading_day,
                "symbols": d.symbols,
                "ic": d.ic if d.HasField("ic") else None,
                "long_short": d.long_short if d.HasField("long_short") else None,
                "net_long_short": d.net_long_short if d.HasField("net_long_short") else None,
            }
            for d in result.days
        ]
    elif result.days:
        last = result.days[-1]
        data["final_long_short"] = last.long_short if last.HasField("long_short") else None
        data["final_net_long_short"] = (
            last.net_long_short if last.HasField("net_long_short") else None
        )
    return data


def _task_to_dict(t) -> dict:
    return {
        "id": t.id,
        "kind": _TASK_KIND_NAME.get(t.kind, "backtest"),
        "strategy": t.strategy,
        "symbols": list(t.symbols),
        "done": t.done,
        "total": t.total,
        "succeeded": t.succeeded,
        "failed": t.failed,
        "running": t.running,
        "queued": t.queued,
        "state": _STATE_NAME.get(t.state, "unknown"),
        "error": t.error or None,
        "started_ms": t.started_ms,
        "finished_ms": t.finished_ms or None,
    }


def _build_backtest(args: dict, repository: Path, run_id: str) -> Backtest:
    symbols = list(args.get("symbols") or [])
    if not symbols:
        raise ValueError("symbols must be a non-empty list (e.g. ['SHFE/rb', 'DCE/i'])")
    bt = Backtest(
        id=run_id,
        repository=str(repository),
        strategy=str(args["strategy"]),
        symbols=symbols,
        first_day=str(args["first_day"]),
        last_day=str(args["last_day"]),
        period=_parse_period(args.get("period") or "day"),
        slippage_ticks=int(args["slippage_ticks"]) if args.get("slippage_ticks") is not None else 1,
        competing_flow_multiple=int(args.get("competing_flow_multiple") or 0),
        periods_per_year=float(args["periods_per_year"]) if args.get("periods_per_year") is not None else 252.0,
        zero_risk_free_rate=True if args.get("zero_risk_free_rate") is None else bool(args["zero_risk_free_rate"]),
        holdout_day=str(args.get("holdout_day") or ""),
        max_daily_cancels_per_contract=int(args.get("max_daily_cancels_per_contract") or 0),
    )
    write_parameters(bt.params, dict(args.get("params") or {}))
    _set_decimal(bt.deposit, args.get("deposit", "1000000"))
    _set_decimal(bt.limits.max_order_lots, args.get("max_order_lots", "100"))
    _set_decimal(bt.limits.max_contract_lots, args.get("max_contract_lots", "500"))
    _set_decimal(bt.limits.max_gross_lots, args.get("max_gross_lots", "2000"))
    bt.limits.max_working_orders = int(args.get("max_working_orders", 64))
    _set_decimal(bt.max_gross_weight, args.get("max_gross_weight", "1"))
    _set_decimal(bt.max_net_weight, args.get("max_net_weight", "1"))
    _set_decimal(bt.max_margin_ratio, args.get("max_margin_ratio", ""))
    _set_decimal(bt.min_rebalance_weight, args.get("min_rebalance_weight", ""))
    _set_decimal(bt.fee_multiplier, args.get("fee_multiplier", "1"))
    _set_decimal(bt.margin_multiplier, args.get("margin_multiplier", "1"))
    _set_decimal(bt.max_price_deviation, args.get("max_price_deviation", ""))
    return bt


def _build_extra_factors(items) -> list[ExtraFactor]:
    result = []
    for item in items or []:
        if isinstance(item, str):
            result.append(ExtraFactor(factor=item))
        else:
            extra = ExtraFactor(factor=str(item["factor"]))
            write_parameters(extra.params, dict(item.get("params") or {}))
            result.append(extra)
    return result


_BACKTEST_SETTINGS = {
    "competing_flow_multiple": {"type": "integer", "minimum": 0, "maximum": 4294967295,
                                "description": "Other simultaneous same-signal lots per own lot (default 0). The group shares the bar volume cap. Use at least 1 for Red Team stress evidence."},
    "periods_per_year": {"type": "number"},
    "zero_risk_free_rate": {"type": "boolean"},
    "max_daily_cancels_per_contract": {"type": "integer"},
    "max_working_orders": {"type": "integer"},
    **{name: {"type": "string"} for name in (
        "fee_multiplier", "margin_multiplier", "max_order_lots", "max_contract_lots", "max_gross_lots",
        "max_gross_weight", "max_net_weight", "max_margin_ratio", "min_rebalance_weight", "max_price_deviation",
    )},
}


TOOLS = [
    {
        "name": "lab_dataset_info",
        "description": "Read the current fixed Warehouse dataset version and stored futures contracts with daily/minute date coverage.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "contract": {"type": "string", "description": "Optional contract/product filter (e.g. SHFE/rb)."},
                "dataset_version": {"type": "string", "description": "Optional pinned dataset version; empty reads current."},
                "limit": {"type": "integer", "description": "Max contracts to return (default 100)."},
            },
        },
    },
    {
        "name": "lab_list_modules",
        "description": "List all available strategies and factors in the local research directory with their parameters, inputs, and load errors.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "lab_read_source",
        "description": "Read a strategy or factor Python source file under the local research directory.",
        "inputSchema": {
            "type": "object",
            "required": ["path"],
            "properties": {
                "path": {"type": "string", "description": "Relative path like strategies/my_strat.py or factors/my_factor.py."},
            },
        },
    },
    {
        "name": "lab_save_source",
        "description": "Create or overwrite a user strategy or factor Python file under the local research directory (built-in modules are read-only).",
        "inputSchema": {
            "type": "object",
            "required": ["path", "content"],
            "properties": {
                "path": {"type": "string", "description": "Relative path like strategies/my_strat.py or factors/my_factor.py."},
                "content": {"type": "string", "description": "Complete Python source code."},
                "create": {"type": "boolean", "description": "Fail if the file already exists (default false)."},
            },
        },
    },
    {
        "name": "lab_evaluate_factor",
        "description": "Evaluate a single or composite factor on a fixed Warehouse version and return IC, ICIR, HAC-t, holdout split, group returns, turnover, and autocorrelation.",
        "inputSchema": {
            "type": "object",
            "required": ["factor", "symbols", "first_day", "last_day"],
            "properties": {
                "id": {"type": "string"},
                "factor": {"type": "string", "description": "Factor identifier as module.function."},
                "params": {"type": "object"},
                "extra_factors": {"type": "array", "description": "Additional factors to combine."},
                "combination": {"type": "string", "description": "Combination rule when using extra_factors."},
                "orthogonalize_against": {"type": "array", "description": "Control factors removed by cross-sectional OLS."},
                "symbols": {"type": "array", "items": {"type": "string"}},
                "first_day": {"type": "string", "description": "YYYY-MM-DD"},
                "last_day": {"type": "string", "description": "YYYY-MM-DD"},
                "holdout_day": {"type": "string", "description": "Optional YYYY-MM-DD holdout split date."},
                "horizons": {"type": "array", "items": {"type": "integer"}, "description": "Forward bar horizons (default [1, 5, 10, 20])."},
                "groups": {"type": "integer", "description": "Quantile groups (default 5)."},
                "period": {"type": "string", "description": "day, 1m, 5m, 10m, 15m, 30m, or 60m (default day)."},
                "return_mode": {"type": "string", "description": "close or open (default open)."},
                "standardize": {"type": "string", "description": "Cross-sectional standardization (e.g. rank, zscore)."},
                "neutralize": {"type": "string", "description": "Empty or sector."},
                "winsorize": {"type": "boolean"},
                "vol_adjust": {"type": "boolean"},
                "cost_bps": {"type": "number"},
                "min_volume": {"type": "number"},
                "min_open_interest": {"type": "number"},
                "session_id": {"type": "string", "description": "Optional research session ID to enforce guardrails and log checker events."},
                "hypothesis_id": {"type": "string", "description": "Registered hypothesis ID to link this factor evaluation to."},
                "seat": {"type": "string", "description": "Optional agent seat name (default 'lab-checker')."},
                "wait": {"type": "boolean", "description": "Wait for completion (default true)."},
                "timeout_seconds": {"type": "number", "description": "Max wait seconds (default 300)."},
            },
        },
    },
    {
        "name": "lab_run_backtest",
        "description": "Run a deterministic C++ event-driven backtest on a fixed Warehouse version and return metrics and structured attribution diagnostics.",
        "inputSchema": {
            "type": "object",
            "required": ["strategy", "symbols", "first_day", "last_day"],
            "properties": {
                "id": {"type": "string"},
                "strategy": {"type": "string", "description": "Strategy identifier as module.Class."},
                "params": {"type": "object"},
                "symbols": {"type": "array", "items": {"type": "string"}},
                "first_day": {"type": "string"},
                "last_day": {"type": "string"},
                "period": {"type": "string", "description": "day, 1m, 5m, 10m, 15m, 30m, 60m."},
                "deposit": {"type": "string", "description": "Initial capital (default '1000000')."},
                "slippage_ticks": {"type": "integer", "description": "Slippage in ticks (default 1)."},
                "holdout_day": {"type": "string"},
                **_BACKTEST_SETTINGS,
                "session_id": {"type": "string", "description": "Optional research session ID to enforce guardrails and log checker events."},
                "hypothesis_id": {"type": "string", "description": "Registered hypothesis ID to link this run to."},
                "seat": {"type": "string", "description": "Optional agent seat name (default 'lab-checker')."},
                "wait": {"type": "boolean", "description": "Wait for completion (default true)."},
                "timeout_seconds": {"type": "number", "description": "Max wait seconds (default 300)."},
            },
        },
    },
    {
        "name": "lab_run_sweep",
        "description": "Run a parameter sweep (grid/lhs/bayes), slippage stress test, strategy batch, or walk-forward rolling validation.",
        "inputSchema": {
            "type": "object",
            "required": ["strategy", "symbols", "first_day", "last_day"],
            "properties": {
                "id": {"type": "string"},
                "strategy": {"type": "string"},
                "params": {"type": "object"},
                "symbols": {"type": "array", "items": {"type": "string"}},
                "first_day": {"type": "string"},
                "last_day": {"type": "string"},
                "period": {"type": "string"},
                "deposit": {"type": "string"},
                "slippage_ticks": {"type": "integer"},
                **_BACKTEST_SETTINGS,
                "holdout_day": {"type": "string"},
                "values": {
                    "type": "object",
                    "description": "Map of parameter name to list of candidate values to sweep.",
                },
                "stress_slippage_ticks": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Slippage tick levels for slippage stress testing (e.g. [0, 1, 2, 3, 5]).",
                },
                "strategies": {
                    "type": "array",
                    "description": "List of {strategy, params} entries for a multi-strategy batch.",
                },
                "separate_symbols": {
                    "type": "boolean",
                    "description": "Run each symbol in symbols separately instead of as one portfolio.",
                },
                "search_mode": {"type": "string", "description": "grid, lhs, or bayes."},
                "max_trials": {"type": "integer"},
                "seed": {"type": "integer"},
                "processes": {"type": "integer"},
                "walk_forward": {
                    "type": "object",
                    "properties": {
                        "training_days": {"type": "integer"},
                        "validation_days": {"type": "integer"},
                        "embargo_days": {"type": "integer"},
                        "objective": {"type": "string"},
                        "anchored": {"type": "boolean"},
                    },
                },
                "session_id": {"type": "string", "description": "Optional research session ID to enforce guardrails and log checker events."},
                "hypothesis_id": {"type": "string", "description": "Registered hypothesis ID to link this sweep to."},
                "seat": {"type": "string", "description": "Optional agent seat name (default 'lab-checker')."},
                "wait": {"type": "boolean", "description": "Wait for completion (default true)."},
                "timeout_seconds": {"type": "number", "description": "Max wait seconds (default 600)."},
            },
        },
    },
    {
        "name": "lab_capacity_curve",
        "description": "Replay a frozen development run at personal CNY deposits with zero competing flow, and at competing same-signal lots per own lot with the source deposit. Each slippage level shares one control. Returns settled net CNY, return, fills and unfilled close orders per scenario.",
        "inputSchema": {
            "type": "object", "required": ["run_id"],
            "properties": {
                "run_id": {"type": "string"},
                "deposits": {"type": "array", "items": {"type": "string"}},
                "competing_flow_multiples": {"type": "array", "items": {"type": "integer", "minimum": 0}},
                "slippage_ticks": {"type": "array", "items": {"type": "integer", "minimum": 0}},
                "id": {"type": "string"}, "processes": {"type": "integer", "minimum": 0},
                "session_id": {"type": "string"}, "hypothesis_id": {"type": "string"},
                "seat": {"type": "string"}, "wait": {"type": "boolean"}, "timeout_seconds": {"type": "number"},
            },
        },
    },
    {
        "name": "lab_get_run",
        "description": "Inspect a completed or running backtest run, sweep, or factor evaluation by id.",
        "inputSchema": {
            "type": "object",
            "required": ["id"],
            "properties": {
                "id": {"type": "string"},
                "kind": {"type": "string", "enum": ["run", "sweep", "factor"], "description": "Default 'run'."},
                "include_report": {"type": "boolean", "description": "Also compute QuantStats figures for kind='run'."},
                "include_days": {"type": "boolean", "description": "Include per-day series for kind='factor'."},
            },
        },
    },
    {
        "name": "lab_list_runs",
        "description": "List recent backtest runs or factor evaluations stored by Lab.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["runs", "factors"], "description": "Default 'runs'."},
                "strategy": {"type": "string"},
                "search": {"type": "string"},
                "order_by": {"type": "string"},
                "ascending": {"type": "boolean"},
                "limit": {"type": "integer"},
                "offset": {"type": "integer"},
            },
        },
    },
    {
        "name": "lab_get_activity",
        "description": "Read active and recently completed Lab tasks and worker pool concurrency.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "lab_cancel",
        "description": "Cancel an active backtest run, sweep, or factor evaluation.",
        "inputSchema": {
            "type": "object",
            "required": ["id"],
            "properties": {
                "id": {"type": "string"},
                "kind": {"type": "string", "enum": ["run", "sweep", "factor"], "description": "Default 'run'."},
            },
        },
    },
    {
        "name": "ledger_create_session",
        "description": "Create a new AI research session pinned to a Warehouse dataset version with a sealed holdout boundary and trial budget.",
        "inputSchema": {
            "type": "object",
            "required": ["title", "dataset_version"],
            "properties": {
                "session_id": {"type": "string"},
                "title": {"type": "string"},
                "goal": {"type": "string"},
                "dataset_version": {"type": "string"},
                "holdout_begin": {"type": "string", "description": "YYYY-MM-DD; sealed from exploration runs until Red-Team audit."},
                "trial_budget": {"type": "integer", "description": "Max cumulative trials for this session (default 50)."},
            },
        },
    },
    {
        "name": "ledger_list_sessions",
        "description": "List research sessions with stage counts, trial budget progress, and active seat counts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer"},
            },
        },
    },
    {
        "name": "ledger_update_session_status",
        "description": "Update a research session's lifecycle status (active, paused, or completed).",
        "inputSchema": {
            "type": "object",
            "required": ["session_id", "status"],
            "properties": {
                "session_id": {"type": "string"},
                "status": {"type": "string", "enum": list(SESSION_STATUSES)},
            },
        },
    },
    {
        "name": "ledger_get_session",
        "description": "Fetch full details of a research session: summary, active seats, all hypotheses/Graveyard entries, and recent Hub/Checker events.",
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "session_id": {"type": "string"},
                "event_limit": {"type": "integer"},
            },
        },
    },
    {
        "name": "ledger_upsert_hypothesis",
        "description": "Create or update a research hypothesis with economic thesis, family, parent lineage, module path, and immutable evaluation plan.",
        "inputSchema": {
            "type": "object",
            "required": ["session_id", "title"],
            "properties": {
                "session_id": {"type": "string"},
                "hypothesis_id": {"type": "string"},
                "parent_id": {"type": "string"},
                "title": {"type": "string"},
                "thesis": {"type": "string"},
                "family": {"type": "string"},
                "module_ref": {"type": "string"},
                "plan": {
                    "type": "object",
                    "description": "Register before evaluation. Dates are inclusive. final_day is required for a sealed topic.",
                    "required": ["first_day", "development_end", "period", "primary_horizon"],
                    "properties": {
                        "first_day": {"type": "string"}, "development_end": {"type": "string"},
                        "final_day": {"type": "string"}, "period": {"type": "string"},
                        "primary_horizon": {"type": "integer", "minimum": 1},
                        "competing_flow_multiple": {"type": "integer", "minimum": 1, "maximum": 4294967295,
                                                    "description": "Immutable external same-signal lots per own lot for the paired Red Team scenario (default 1)."},
                    },
                },
            },
        },
    },
    {
        "name": "ledger_transition_hypothesis",
        "description": "Advance a hypothesis through the funnel (proposed/screening/building/red_team/candidate/rejected). Rejecting requires verdict_reason + failure_tags; promoting to candidate requires a passing lab_red_team_audit verdict.",
        "inputSchema": {
            "type": "object",
            "required": ["hypothesis_id", "stage"],
            "properties": {
                "hypothesis_id": {"type": "string"},
                "stage": {"type": "string", "enum": list(STAGES)},
                "verdict_reason": {"type": "string"},
                "failure_tags": {"type": "array", "items": {"type": "string"}},
                "seat": {"type": "string"},
            },
        },
    },
    {
        "name": "ledger_post_event",
        "description": "Post a Hub coordination message or research note into the session timeline (visible live in Terminal).",
        "inputSchema": {
            "type": "object",
            "required": ["session_id", "seat", "summary"],
            "properties": {
                "session_id": {"type": "string"},
                "seat": {"type": "string"},
                "kind": {"type": "string", "enum": ["hub", "note"], "description": "Default 'hub'."},
                "summary": {"type": "string"},
                "hypothesis_id": {"type": "string"},
                "detail": {"type": "object"},
                "run_id": {"type": "string"},
                "factor_id": {"type": "string"},
                "sweep_id": {"type": "string"},
            },
        },
    },
    {
        "name": "ledger_update_seat",
        "description": "Report live agent seat role, state (idle/working/waiting/blocked), and current task to the research ledger.",
        "inputSchema": {
            "type": "object",
            "required": ["session_id", "seat", "role", "state"],
            "properties": {
                "session_id": {"type": "string"},
                "seat": {"type": "string"},
                "role": {"type": "string", "enum": list(SEAT_ROLES)},
                "state": {"type": "string", "enum": list(SEAT_STATES)},
                "hypothesis_id": {"type": "string"},
                "task": {"type": "string"},
            },
        },
    },
    {
        "name": "ledger_search_graveyard",
        "description": "Search previously rejected hypotheses (Graveyard) by keyword, family, or failure tag before proposing or building new ideas.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "family": {"type": "string"},
                "tag": {"type": "string"},
                "session_id": {"type": "string"},
                "limit": {"type": "integer"},
            },
        },
    },
    {
        "name": "lab_barrier_check",
        "description": "Run deterministic Barrier screening: static AST lookahead/IO checks, Graveyard overlap, factor redundancy correlation, turnover, and holdout IC sign.",
        "inputSchema": {
            "type": "object",
            "required": ["session_id"],
            "properties": {
                "session_id": {"type": "string"},
                "hypothesis_id": {"type": "string"},
                "module_path": {"type": "string"},
                "factor_id": {"type": "string"},
                "max_corr": {"type": "number", "description": "Max allowed |correlation| against extra factors (default 0.75)."},
                "max_turnover": {"type": "number"},
                "min_abs_icir": {"type": "number"},
                "seat": {"type": "string"},
            },
        },
    },
    {
        "name": "lab_red_team_audit",
        "description": "Audit session-wide DSR, CSCV PBO, slippage with competing same-signal flow, concentration, capacity and sealed holdout performance. Record the verdict.",
        "inputSchema": {
            "type": "object",
            "required": ["session_id", "hypothesis_id", "run_id"],
            "properties": {
                "session_id": {"type": "string"},
                "hypothesis_id": {"type": "string"},
                "run_id": {"type": "string"},
                "sweep_id": {"type": "string", "description": "Matched development sweep at the registered competing_flow_multiple and a tick level >= max(2, candidate slippage). Run the candidate at zero or the registered multiple."},
                "seat": {"type": "string"},
            },
        },
    },
]


_READ_ONLY_TOOLS = frozenset(
    {
        "lab_dataset_info",
        "lab_list_modules",
        "lab_read_source",
        "lab_get_run",
        "lab_list_runs",
        "lab_get_activity",
        "ledger_list_sessions",
        "ledger_get_session",
        "ledger_search_graveyard",
    }
)


_DESTRUCTIVE_TOOLS = frozenset({"lab_save_source", "lab_red_team_audit"})


def _with_annotations(tool: dict) -> dict:
    if "annotations" in tool:
        return tool
    return {
        **tool,
        "annotations": {
            "readOnlyHint": tool.get("name") in _READ_ONLY_TOOLS,
            "destructiveHint": tool.get("name") in _DESTRUCTIVE_TOOLS,
            "openWorldHint": False,
        },
    }


class LabMCPServer:
    """MCP JSON-RPC 2.0 handler backed by `LabClient` and `ResearchLedger`."""

    def __init__(self, client: LabClient, *, ledger: ResearchLedger | None = None, session_id: str = ""):
        self.client = client
        self.session_id = session_id
        self.ledger = ledger or ResearchLedger(client.lab_directory)
        self._owns_ledger = ledger is None
        self._extra_tools: list[dict] = []
        self._extra_handlers: dict = {}

    def close(self):
        if self._owns_ledger:
            self.ledger.close()

    def register_tool(self, schema: dict, handler):
        self._extra_tools.append(schema)
        self._extra_handlers[schema["name"]] = handler

    def all_tools(self) -> list[dict]:
        return [_with_annotations(t) for t in (*TOOLS, *self._extra_tools)]

    async def _get_run_detail(self, run_id: str, include_report: bool = False) -> dict:
        reply = await self.client.call(Request(get_run={"id": run_id}))
        detail = reply.get_run
        out = _summary_to_dict(detail.summary)
        if detail.record:
            try:
                record = json.loads(detail.record)
                data = record.get("data") if isinstance(record.get("data"), dict) else {}
                if "diagnostics" in data:
                    out["diagnostics"] = data["diagnostics"]
                if "rejections" in data and data["rejections"]:
                    out["rejections"] = data["rejections"]
                if "lineage" in data:
                    out["lineage"] = data["lineage"]
                notes = {k: v for k, v in data.items() if k in ("missing", "excluded", "rolls")}
                if notes:
                    out["data_notes"] = notes
            except ValueError:
                pass
        out["days_count"] = len(detail.days)
        out["fills_count"] = len(detail.fills)
        if detail.capacity_sweep_ids:
            ids = list(detail.capacity_sweep_ids)
            if self.session_id:
                admitted = {t["id"] for t in self.ledger.trials(self.session_id) if t["kind"] == "stress" and t["state"] == "admitted"}
                ids = [s for s in ids if s in admitted]
            out["capacity_sweep_ids"] = ids
        if include_report and out["state"] == "succeeded":
            rep = (await self.client.call(Request(get_run_report={"id": run_id}))).get_run_report
            out["quantstats"] = {
                "version": rep.quantstats_version,
                "figures": dict(rep.figures),
            }
        return out

    async def _get_sweep_detail(self, sweep_id: str) -> dict:
        sweep = (await self.client.call(Request(get_sweep={"id": sweep_id}))).get_sweep
        if sweep.HasField("capacity_curve"):
            reference = {"run_id": sweep.capacity_curve.run_id, "deposit": sweep.capacity_curve.deposit.text,
                         "source_available": sweep.capacity_curve.source_available}
            started = next((r for r in sweep.runs if r.pinned.dataset_version), None)
            if started is not None:
                reference.update(dataset_version=started.pinned.dataset_version, first_day=started.first_day,
                                 last_day=started.last_day, period=_period_name(started.period))
            points = []
            for r in sweep.runs:
                settled = r.HasField("capacity_outcome")
                points.append({
                    "id": r.id, "state": _STATE_NAME[r.state], "error": r.error or None,
                    "deposit": r.params[DEPOSIT].text, "competing_flow_multiple": r.params[COMPETING_FLOW].integer,
                    "slippage_ticks": r.params[SLIPPAGE_STRESS].integer,
                    "net_pnl": r.capacity_outcome.net_pnl.text if settled else None,
                    "net_return": r.metrics.get("total_return") if settled else None,
                    "fills": int(r.metrics["fills"]) if settled else None,
                    "unfilled_close_orders": r.capacity_outcome.unfilled_close_orders if settled else None,
                })
            return {"id": sweep_id, "active": sweep.active, "capacity_curve": reference, "runs": points}
        out = {
            "id": sweep_id,
            "active": sweep.active,
            "selected_id": sweep.selected_id or None,
            "pbo": sweep.pbo if sweep.HasField("pbo") else None,
            "pbo_rank_corr": sweep.pbo_rank_corr if sweep.HasField("pbo_rank_corr") else None,
            "runs": [_summary_to_dict(r) for r in sweep.runs],
        }
        if sweep.HasField("rolling") and sweep.rolling.id:
            out["rolling"] = _summary_to_dict(sweep.rolling)
        if sweep.correlation_labels:
            out["correlation_labels"] = list(sweep.correlation_labels)
            out["correlations"] = list(sweep.correlations)
            out["correlation_days"] = sweep.correlation_days
        return out

    async def _wait_run(self, run_id: str, timeout: float) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            detail = await self._get_run_detail(run_id)
            if detail["state"] not in ("running", "pending"):
                return detail
            if time.monotonic() >= deadline:
                return {**detail, "timed_out": True}
            await asyncio.sleep(0.25)

    async def _wait_sweep(self, sweep_id: str, timeout: float) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            detail = await self._get_sweep_detail(sweep_id)
            if not detail["active"]:
                return detail
            if time.monotonic() >= deadline:
                return {**detail, "timed_out": True}
            await asyncio.sleep(0.25)

    async def _wait_factor(self, factor_id: str, timeout: float) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            activity = (await self.client.call(Request(get_activity={}))).get_activity
            for task in activity.recent:
                if task.id == factor_id:
                    if task.state != RunState.RUN_STATE_SUCCEEDED:
                        return {
                            "id": factor_id,
                            "state": _STATE_NAME.get(task.state, "failed"),
                            "error": task.error,
                        }
                    res = (
                        await self.client.call(Request(get_factor_result={"id": factor_id}))
                    ).get_factor_result
                    return {"state": "succeeded", **_factor_result_to_dict(res)}
            active_ids = {t.id for t in activity.active}
            if factor_id not in active_ids:
                try:
                    res = (
                        await self.client.call(Request(get_factor_result={"id": factor_id}))
                    ).get_factor_result
                    return {"state": "succeeded", **_factor_result_to_dict(res)}
                except LabCallError:
                    pass
            if time.monotonic() >= deadline:
                return {"id": factor_id, "state": "running", "timed_out": True}
            await asyncio.sleep(0.25)

    def build_sweep(self, args, sweep_id):
        base = _build_backtest(args, self.client.repository, sweep_id)
        sweep = Sweep(
            id=sweep_id,
            base=base,
            processes=int(args.get("processes", 0)),
            search_mode=str(args.get("search_mode") or ""),
            max_trials=int(args.get("max_trials", 0)),
            seed=int(args.get("seed", 0)),
        )
        if args.get("separate_symbols"):
            sweep.symbols.extend(base.symbols)
        for pname, vals in dict(args.get("values") or {}).items():
            entry = ParameterValues(name=str(pname))
            for v in vals:
                _write_param_value(entry.values.add(), v)
            sweep.values.append(entry)
        for ticks in args.get("stress_slippage_ticks") or []:
            sweep.slippage_ticks.append(int(ticks))
        for item in args.get("strategies") or []:
            st = SweepStrategy(strategy=str(item["strategy"]))
            write_parameters(st.params, dict(item.get("params") or {}))
            sweep.strategies.append(st)
        if wf := args.get("walk_forward"):
            sweep.walk_forward.CopyFrom(
                WalkForward(
                    training_days=int(wf["training_days"]),
                    validation_days=int(wf["validation_days"]),
                    embargo_days=int(wf.get("embargo_days", 0)),
                    objective=str(wf.get("objective") or "sharpe"),
                    anchored=bool(wf.get("anchored", False)),
                )
            )
        return sweep

    async def submit_trial(self, args, request):
        job = getattr(request, request.WhichOneof("call"))
        base = job.base if request.HasField("start_sweep") else job
        if request.HasField("start_sweep") and job.HasField("capacity_curve"):
            base = job.capacity_curve
        if args.get("session_id") or args.get("hypothesis_id"):
            if not args.get("session_id") or not args.get("hypothesis_id"):
                raise ValueError("a research trial requires session_id and hypothesis_id")
            base.research.session_id = args["session_id"]
            base.research.hypothesis_id = args["hypothesis_id"]
        await self.client.call(request)

    async def scoped_args(self, name, args):
        sid = self.session_id
        if name == "ledger_search_graveyard":
            if args.get("session_id") not in (None, "", sid):
                raise ValueError("this runner is bound to its research session")
            return args
        if args.get("session_id", sid) != sid or name == "ledger_create_session":
            raise ValueError("this runner is bound to its research session")
        if (
            name == "ledger_transition_hypothesis"
            and self.ledger.get_hypothesis(args["hypothesis_id"])["session_id"] != sid
        ):
            raise ValueError("hypothesis belongs to another session")
        if name in ("lab_get_run", "lab_cancel"):
            kind, identity = args.get("kind", "run"), args["id"]
            ids = {(t["kind"], t["id"]) for t in self.ledger.trials(sid) if t["state"] == "admitted"}
            if (kind, identity) not in ids and not (kind == "sweep" and ("stress", identity) in ids):
                if kind != "run":
                    raise ValueError("artifact is outside this research session")
                summary = (await self.client.call(Request(get_run_summary={"id": identity}))).get_run_summary
                if not any((k, summary.sweep_id) in ids for k in ("sweep", "stress")):
                    raise ValueError("run is outside this research session")
        if name == "lab_dataset_info":
            args = {**args, "dataset_version": self.ledger.get_session_summary(sid)["dataset_version"]}
        return {**args, "session_id": sid}

    async def call_tool(self, name: str, args: dict) -> dict:
        if self.session_id:
            args = await self.scoped_args(name, args)
            if name == "ledger_list_sessions":
                return {"sessions": [self.ledger.get_session_summary(self.session_id)]}
            if name == "lab_list_runs":
                return {"trials": self.ledger.trials(self.session_id)}
        schema = next((t["inputSchema"] for t in TOOLS if t["name"] == name), None)
        if schema and (
            unknown := args.keys()
            - schema["properties"].keys()
            - ({"session_id"} if self.session_id else set())
        ):
            raise ValueError(f"unsupported arguments for {name}: {', '.join(sorted(unknown))}")
        if name in self._extra_handlers:
            return await self._extra_handlers[name](args)

        if name == "lab_dataset_info":
            stored = (
                await self.client.call(
                    Request(
                        list_stored_contracts={
                            "contract": str(args.get("contract") or ""),
                            "dataset_version": str(args.get("dataset_version") or ""),
                        }
                    )
                )
            ).list_stored_contracts
            limit = max(1, int(args.get("limit", 100)))
            contracts = [
                {
                    "contract": c.contract,
                    "name": c.name,
                    "daily": (
                        {
                            "first_day": c.daily.first_day,
                            "last_day": c.daily.last_day,
                            "days": c.daily.days,
                        }
                        if c.daily.days
                        else None
                    ),
                    "minutes": (
                        {
                            "first_day": c.minutes.first_day,
                            "last_day": c.minutes.last_day,
                            "days": c.minutes.days,
                        }
                        if c.minutes.days
                        else None
                    ),
                }
                for c in stored.contracts[:limit]
            ]
            return {
                "dataset_version": stored.dataset_version,
                "total_contracts": len(stored.contracts),
                "contracts": contracts,
            }

        if name == "lab_list_modules":
            listed = (
                await self.client.call(
                    Request(list_strategies={"path": str(self.client.repository)})
                )
            ).list_strategies
            return {
                "repository": listed.repository,
                "commit": listed.commit,
                "changes": listed.changes or None,
                "strategies": [
                    {
                        "id": s.id,
                        "description": s.description,
                        "portfolio": s.portfolio,
                        "factor_modules": list(s.factor_modules),
                        "required_fields": list(s.required_fields),
                        "parameters": {
                            p.name: _param_value_to_python(p.default) for p in s.parameters
                        },
                    }
                    for s in listed.strategies
                ],
                "factors": [
                    {
                        "id": f.id,
                        "description": f.description,
                        "inputs": list(f.inputs),
                        "parameters": {
                            p.name: _param_value_to_python(p.default) for p in f.parameters
                        },
                    }
                    for f in listed.factors
                ],
                "errors": [
                    {"module": e.module, "traceback": e.traceback} for e in listed.errors
                ],
            }

        if name == "lab_read_source":
            source = (
                await self.client.call(
                    Request(
                        read_source={
                            "repository": str(self.client.repository),
                            "path": str(args["path"]),
                        }
                    )
                )
            ).read_source
            return {
                "path": source.path,
                "read_only": source.read_only,
                "content": source.content,
            }

        if name == "lab_save_source":
            await self.client.call(
                Request(
                    save_source={
                        "source": {
                            "repository": str(self.client.repository),
                            "path": str(args["path"]),
                        },
                        "content": str(args["content"]),
                        "create": bool(args.get("create", False)),
                    }
                )
            )
            return {"saved": True, "path": str(args["path"])}

        if name == "lab_evaluate_factor":
            factor_id = str(args.get("id") or _gen_id("fac"))
            symbols = list(args.get("symbols") or [])
            if not symbols:
                raise ValueError("symbols must be a non-empty list")
            session_id = str(args.get("session_id") or "").strip()
            hypothesis_id = str(args.get("hypothesis_id") or "").strip()
            horizons = [int(h) for h in (args.get("horizons") or [1, 5, 10, 20])]
            req = EvaluateFactor(
                id=factor_id,
                repository=str(self.client.repository),
                factor=str(args["factor"]),
                symbols=symbols,
                first_day=str(args["first_day"]),
                last_day=str(args["last_day"]),
                horizons=horizons,
                groups=int(args.get("groups", 5)),
                standardize=str(args.get("standardize") or ""),
                combination=str(args.get("combination") or ""),
                holdout_day=str(args.get("holdout_day") or ""),
                return_mode=str(args.get("return_mode") or "open"),
                winsorize=bool(args.get("winsorize", True)),
                neutralize=str(args.get("neutralize") or ""),
                min_volume=float(args.get("min_volume", 0)),
                min_open_interest=float(args.get("min_open_interest", 0)),
                vol_adjust=bool(args.get("vol_adjust", False)),
                cost_bps=float(args.get("cost_bps", 0)),
                period=_parse_period(args.get("period", "day")),
                extra_factors=_build_extra_factors(args.get("extra_factors")),
                orthogonalize_against=_build_extra_factors(args.get("orthogonalize_against")),
            )
            write_parameters(req.params, dict(args.get("params") or {}))
            await self.submit_trial(args, Request(start_factor=req))
            if not args.get("wait", True):
                return {"id": factor_id, "state": "running"}
            result = await self._wait_factor(factor_id, float(args.get("timeout_seconds", 300)))
            if session_id:
                ok = result.get("state") == "succeeded"
                primary_icir = None
                if ok and result.get("horizons"):
                    primary_icir = result["horizons"][0].get("icir")
                if hypothesis_id and ok:
                    snap = {"icir": round(primary_icir, 4)} if primary_icir is not None else {}
                    self.ledger.record_metrics(hypothesis_id, "factor_id", factor_id, snap)
                summary = (
                    f"factor {args['factor']} ({factor_id})"
                    + (f" ICIR={primary_icir:.2f}" if primary_icir is not None else "")
                    if ok
                    else f"factor {args['factor']} ({factor_id}) {result.get('state')}: {result.get('error') or ''}"
                )
                self.ledger.post_event(
                    session_id=session_id,
                    hypothesis_id=hypothesis_id,
                    seat=str(args.get("seat") or "lab-checker"),
                    kind="checker",
                    summary=summary,
                    factor_id=factor_id,
                    accepted=None if ok else False,
                )
            return result

        if name == "lab_run_backtest":
            run_id = str(args.get("id") or _gen_id("bt"))
            session_id = str(args.get("session_id") or "").strip()
            hypothesis_id = str(args.get("hypothesis_id") or "").strip()
            bt = _build_backtest(args, self.client.repository, run_id)
            await self.submit_trial(args, Request(start_backtest=bt))
            if not args.get("wait", True):
                return {"id": run_id, "state": "running"}
            result = await self._wait_run(run_id, float(args.get("timeout_seconds", 300)))
            if session_id:
                ok = result.get("state") == "succeeded"
                m = result.get("metrics") or {}
                if hypothesis_id and ok:
                    snap = {
                        k: round(float(m[k]), 4)
                        for k in ("sharpe", "total_return", "max_drawdown")
                        if k in m and math.isfinite(float(m[k]))
                    }
                    self.ledger.record_metrics(hypothesis_id, "run_id", run_id, snap)
                sr = m.get("sharpe")
                ret = m.get("total_return")
                summary = (
                    f"backtest {args['strategy']} ({run_id})"
                    + (f" SR={sr:.2f} ret={ret:.1%}" if sr is not None and ret is not None else "")
                    if ok
                    else f"backtest {args['strategy']} ({run_id}) {result.get('state')}: {result.get('error') or ''}"
                )
                self.ledger.post_event(
                    session_id=session_id,
                    hypothesis_id=hypothesis_id,
                    seat=str(args.get("seat") or "lab-checker"),
                    kind="checker",
                    summary=summary,
                    run_id=run_id,
                    accepted=None if ok else False,
                )
            return result

        if name in ("lab_run_sweep", "lab_capacity_curve"):
            sweep_id = str(args.get("id") or _gen_id("sw"))
            session_id = str(args.get("session_id") or "").strip()
            hypothesis_id = str(args.get("hypothesis_id") or "").strip()
            if name == "lab_capacity_curve":
                sweep = Sweep(
                    id=sweep_id,
                    processes=int(args.get("processes") or 0),
                    slippage_ticks=[int(t) for t in (args.get("slippage_ticks") or [])],
                )
                sweep.capacity_curve.run_id = str(args["run_id"])
                sweep.capacity_curve.competing_flow_multiples.extend(
                    int(m) for m in (args.get("competing_flow_multiples") or [])
                )
                for deposit in args.get("deposits") or []:
                    sweep.capacity_curve.deposits.add(text=str(deposit))
            else:
                sweep = self.build_sweep(args, sweep_id)
            await self.submit_trial(args, Request(start_sweep=sweep))
            if not args.get("wait", True):
                return {"id": sweep_id, "active": True}
            result = await self._wait_sweep(sweep_id, float(args.get("timeout_seconds", 600)))
            if session_id:
                runs = result.get("runs") or []
                succeeded = sum(1 for r in runs if r.get("state") == "succeeded")
                ok = succeeded > 0 and succeeded == len(runs)
                if hypothesis_id and succeeded > 0:
                    snap = {}
                    if result.get("pbo") is not None:
                        snap["pbo"] = round(float(result["pbo"]), 4)
                    self.ledger.record_metrics(hypothesis_id, "sweep_id", sweep_id, snap)
                pbo_str = f" PBO={result['pbo']:.2f}" if result.get("pbo") is not None else ""
                self.ledger.post_event(
                    session_id=session_id,
                    hypothesis_id=hypothesis_id,
                    seat=str(args.get("seat") or "lab-checker"),
                    kind="checker",
                    summary=f"sweep {sweep_id}: {succeeded}/{len(runs)} succeeded{pbo_str}",
                    sweep_id=sweep_id,
                    accepted=None if ok else False,
                )
            return result

        if name == "lab_get_run":
            kind = str(args.get("kind") or "run")
            target_id = str(args["id"])
            if kind == "run":
                return await self._get_run_detail(
                    target_id, include_report=bool(args.get("include_report", False))
                )
            if kind == "sweep":
                return await self._get_sweep_detail(target_id)
            if kind == "factor":
                res = (
                    await self.client.call(Request(get_factor_result={"id": target_id}))
                ).get_factor_result
                return _factor_result_to_dict(
                    res, include_days=bool(args.get("include_days", False))
                )
            raise ValueError(f"unsupported kind: {kind!r}")

        if name == "lab_list_runs":
            kind = str(args.get("kind") or "runs")
            if kind == "factors":
                listed = (
                    await self.client.call(Request(list_factor_results={}))
                ).list_factor_results
                limit = max(1, int(args.get("limit", 50)))
                return {
                    "factors": [_factor_result_to_dict(r) for r in listed.results[:limit]],
                }
            listed = (
                await self.client.call(
                    Request(
                        list_runs={
                            "offset": int(args.get("offset", 0)),
                            "limit": int(args.get("limit", 50)),
                            "strategy": str(args.get("strategy") or ""),
                            "search": str(args.get("search") or ""),
                            "order_by": str(args.get("order_by") or "started"),
                            "ascending": bool(args.get("ascending", False)),
                        }
                    )
                )
            ).list_runs
            return {
                "runs": [_summary_to_dict(r) for r in listed.runs],
                "has_more": listed.has_more,
                "strategies": list(listed.strategies),
            }

        if name == "lab_get_activity":
            act = (await self.client.call(Request(get_activity={}))).get_activity
            own = {t["id"] for t in self.ledger.trials(self.session_id)} if self.session_id else None
            return {
                "running_processes": act.running_processes,
                "max_processes": act.max_processes,
                "queued_runs": act.queued_runs,
                "active": [_task_to_dict(t) for t in act.active if own is None or t.id in own],
                "recent": [_task_to_dict(t) for t in act.recent if own is None or t.id in own],
            }

        if name == "lab_cancel":
            kind = str(args.get("kind") or "run")
            target_id = str(args["id"])
            if kind == "run":
                await self.client.call(Request(cancel_run={"id": target_id}))
            elif kind == "sweep":
                await self.client.call(Request(cancel_sweep={"id": target_id}))
            elif kind == "factor":
                await self.client.call(Request(cancel_factor={"id": target_id}))
            else:
                raise ValueError(f"unsupported kind: {kind!r}")
            return {"cancelled": True, "id": target_id, "kind": kind}

        if name == "ledger_create_session":
            return self.ledger.create_session(
                title=str(args["title"]),
                dataset_version=str(args["dataset_version"]),
                goal=str(args.get("goal") or ""),
                holdout_begin=str(args.get("holdout_begin") or ""),
                trial_budget=int(args.get("trial_budget", 50)),
                session_id=args.get("session_id"),
            )

        if name == "ledger_list_sessions":
            return {"sessions": self.ledger.list_sessions(limit=int(args.get("limit", 50)))}

        if name == "ledger_update_session_status":
            return self.ledger.update_session_status(
                str(args["session_id"]), str(args["status"])
            )

        if name == "ledger_get_session":
            return self.ledger.get_session(
                str(args["session_id"]), event_limit=int(args.get("event_limit", 100))
            )

        if name == "ledger_upsert_hypothesis":
            return self.ledger.upsert_hypothesis(
                session_id=str(args["session_id"]),
                title=str(args["title"]),
                hypothesis_id=args.get("hypothesis_id"),
                parent_id=str(args.get("parent_id") or ""),
                thesis=str(args.get("thesis") or ""),
                family=str(args.get("family") or ""),
                module_ref=str(args.get("module_ref") or ""),
                plan=args.get("plan"),
            )

        if name == "ledger_transition_hypothesis":
            if args["stage"] == "candidate":
                hyp = self.ledger.get_hypothesis(args["hypothesis_id"])
                used = self.ledger.holdout_use(hyp["session_id"])
                if used and used["hypothesis_id"] == hyp["id"]:
                    evidence = (await self.client.call(Request(get_run={"id": used["run_id"], "settlements_only": True}))).get_run
                    if json.loads(evidence.record)["started_ns"] != used["started_ns"]:
                        raise ValueError("the audited development record has been replaced")
            return self.ledger.transition_hypothesis(
                hypothesis_id=str(args["hypothesis_id"]),
                stage=str(args["stage"]),
                verdict_reason=str(args.get("verdict_reason") or ""),
                failure_tags=list(args.get("failure_tags") or []),
                seat=str(args.get("seat") or "thinker"),
            )

        if name == "ledger_post_event":
            if args.get("kind", "hub") not in ("hub", "note"):
                raise ValueError("only Lab checks can publish an audit decision")
            return self.ledger.post_event(
                session_id=str(args["session_id"]),
                seat=str(args["seat"]),
                kind=str(args.get("kind") or "hub"),
                summary=str(args["summary"]),
                hypothesis_id=str(args.get("hypothesis_id") or ""),
                detail=dict(args.get("detail") or {}) if args.get("detail") else None,
                run_id=str(args.get("run_id") or ""),
                factor_id=str(args.get("factor_id") or ""),
                sweep_id=str(args.get("sweep_id") or ""),
            )

        if name == "ledger_update_seat":
            return self.ledger.update_seat(
                session_id=str(args["session_id"]),
                seat=str(args["seat"]),
                role=str(args["role"]),
                state=str(args["state"]),
                hypothesis_id=str(args.get("hypothesis_id") or ""),
                task=str(args.get("task") or ""),
            )

        if name == "ledger_search_graveyard":
            matches = self.ledger.search_graveyard(
                query=str(args.get("query") or ""), family=str(args.get("family") or ""),
                tag=str(args.get("tag") or ""), session_id=str(args.get("session_id") or ""),
                limit=int(args.get("limit", 30)),
            )
            if self.session_id:
                matches = [{k: row[k] for k in ("id", "title", "family", "failure_tags", "verdict_reason")}
                           for row in matches]
            return {"matches": matches}

        if name == "lab_barrier_check":
            return await barrier_check(
                self.client,
                self.ledger,
                session_id=str(args["session_id"]),
                hypothesis_id=str(args.get("hypothesis_id") or ""),
                module_path=str(args.get("module_path") or ""),
                factor_id=str(args.get("factor_id") or ""),
                max_corr=float(args.get("max_corr", 0.75)),
                max_turnover=(
                    float(args["max_turnover"]) if args.get("max_turnover") is not None else None
                ),
                min_abs_icir=(
                    float(args["min_abs_icir"]) if args.get("min_abs_icir") is not None else None
                ),
                seat=str(args.get("seat") or "barrier"),
            )

        if name == "lab_red_team_audit":
            return await red_team_audit(
                self.client,
                self.ledger,
                session_id=str(args["session_id"]),
                hypothesis_id=str(args["hypothesis_id"]),
                run_id=str(args["run_id"]),
                sweep_id=str(args.get("sweep_id") or ""),
                seat=str(args.get("seat") or "redteam"),
            )

        raise ValueError(f"unknown tool: {name}")

    async def handle_message(self, message: dict) -> dict | None:
        method = message.get("method")
        msg_id = message.get("id")
        params = message.get("params") or {}

        # Notifications have no id and expect no reply.
        if msg_id is None:
            return None

        try:
            if method == "initialize":
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {"tools": {}},
                        "serverInfo": SERVER_INFO,
                    },
                }
            if method == "ping":
                return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": self.all_tools()}}
            if method == "tools/call":
                tool_name = str(params.get("name") or "")
                arguments = params.get("arguments") or {}
                if not isinstance(arguments, dict):
                    raise ValueError("tool arguments must be an object")
                try:
                    payload = await self.call_tool(tool_name, arguments)
                    return {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "result": {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(payload, ensure_ascii=False, indent=2),
                                }
                            ],
                            "isError": False,
                        },
                    }
                except (LabCallError, ValueError, KeyError, TypeError) as err:
                    return {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "result": {
                            "content": [{"type": "text", "text": str(err)}],
                            "isError": True,
                        },
                    }
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        except Exception as err:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32603, "message": str(err)},
            }


async def serve_stdio(server: LabMCPServer):
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    while True:
        line = await reader.readline()
        if not line:
            break
        text = line.decode("utf-8", errors="replace").strip()
        if not text:
            continue
        try:
            message = json.loads(text)
        except ValueError as err:
            reply = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {err}"},
            }
        else:
            reply = await server.handle_message(message)
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()


def main():
    parser = argparse.ArgumentParser(prog="asterion_lab.mcp", description=__doc__)
    parser.add_argument("--root", type=Path, default=None, help="Asterion root directory.")
    parser.add_argument("--repository", type=Path, default=None, help="Strategy/factor directory.")
    parser.add_argument("--endpoint", default=None, help="Explicit Lab Unix socket path.")
    parser.add_argument("--session", default=os.environ.get("ASTERION_RESEARCH_SESSION", ""))
    args = parser.parse_args()
    endpoint = args.endpoint
    if args.session and not endpoint:
        endpoint = live_endpoint(args.root or default_root())
        if not endpoint:
            parser.error("the Terminal research runner requires its live Lab socket")
    client = LabClient(args.root, endpoint=endpoint, repository=args.repository)
    server = LabMCPServer(client, session_id=args.session)

    async def run_server():
        try:
            await serve_stdio(server)
        finally:
            server.close()
            await client.close()

    asyncio.run(run_server())


if __name__ == "__main__":
    main()
