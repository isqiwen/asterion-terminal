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

from asterion_lab.client import LabCallError, LabClient
from asterion_lab.ledger import (
    EVENT_KINDS,
    SEAT_ROLES,
    SEAT_STATES,
    SESSION_STATUSES,
    STAGES,
    ResearchLedger,
)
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
        period=_parse_period(args.get("period", "day")),
        slippage_ticks=int(args.get("slippage_ticks", 1)),
        periods_per_year=float(args.get("periods_per_year", 252)),
        zero_risk_free_rate=bool(args.get("zero_risk_free_rate", True)),
        holdout_day=str(args.get("holdout_day") or ""),
        max_daily_cancels_per_contract=int(args.get("max_daily_cancels_per_contract", 0)),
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
                "hypothesis_id": {"type": "string", "description": "Optional hypothesis ID to link this factor evaluation to."},
                "seat": {"type": "string", "description": "Optional agent seat name (default 'lab-checker')."},
                "allow_holdout": {"type": "boolean", "description": "Set true only for final Red-Team audit past holdout_begin."},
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
                "fee_multiplier": {"type": "string"},
                "margin_multiplier": {"type": "string"},
                "max_gross_weight": {"type": "string"},
                "max_net_weight": {"type": "string"},
                "max_margin_ratio": {"type": "string"},
                "min_rebalance_weight": {"type": "string"},
                "session_id": {"type": "string", "description": "Optional research session ID to enforce guardrails and log checker events."},
                "hypothesis_id": {"type": "string", "description": "Optional hypothesis ID to link this run to."},
                "seat": {"type": "string", "description": "Optional agent seat name (default 'lab-checker')."},
                "allow_holdout": {"type": "boolean", "description": "Set true only for final Red-Team audit past holdout_begin."},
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
                "hypothesis_id": {"type": "string", "description": "Optional hypothesis ID to link this sweep to."},
                "seat": {"type": "string", "description": "Optional agent seat name (default 'lab-checker')."},
                "allow_holdout": {"type": "boolean", "description": "Set true only for final Red-Team audit past holdout_begin."},
                "wait": {"type": "boolean", "description": "Wait for completion (default true)."},
                "timeout_seconds": {"type": "number", "description": "Max wait seconds (default 600)."},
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
        "description": "Create or update a research hypothesis with economic thesis, family, parent lineage, module path, or linked Lab artifact IDs.",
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
                "factor_id": {"type": "string"},
                "run_id": {"type": "string"},
                "sweep_id": {"type": "string"},
                "metrics": {"type": "object"},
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
                "kind": {"type": "string", "enum": list(EVENT_KINDS), "description": "Default 'hub'."},
                "summary": {"type": "string"},
                "hypothesis_id": {"type": "string"},
                "detail": {"type": "object"},
                "run_id": {"type": "string"},
                "factor_id": {"type": "string"},
                "sweep_id": {"type": "string"},
                "accepted": {
                    "type": "boolean",
                    "description": "Omit for ordinary progress notes; set only for explicit gate pass/fail outcomes.",
                },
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
        "description": "Run deterministic Red-Team anti-overfitting audit (session-wide DSR, CSCV PBO, slippage survival, year/symbol concentration, capacity cap, sealed holdout OOS) and record verdict.",
        "inputSchema": {
            "type": "object",
            "required": ["session_id", "hypothesis_id", "run_id"],
            "properties": {
                "session_id": {"type": "string"},
                "hypothesis_id": {"type": "string"},
                "run_id": {"type": "string"},
                "sweep_id": {"type": "string"},
                "min_dsr": {"type": "number", "description": "Minimum Deflated Sharpe Ratio (default 0.95)."},
                "max_pbo": {"type": "number", "description": "Maximum CSCV PBO (default 0.50)."},
                "min_breakeven_slippage_ticks": {"type": "integer", "description": "Minimum slippage ticks that must stay profitable (default 2)."},
                "max_year_share": {"type": "number", "description": "Max single-year share of positive returns (default 0.60)."},
                "max_symbol_share": {"type": "number", "description": "Max single-symbol share of positive PnL (default 0.60)."},
                "max_cap_hit_rate": {"type": "number", "description": "Max 10%-volume participation cap hit rate (default 0.25)."},
                "min_holdout_sharpe": {"type": "number", "description": "Minimum sealed holdout OOS Sharpe (default 0.0)."},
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


def _with_annotations(tool: dict) -> dict:
    if "annotations" in tool:
        return tool
    return {
        **tool,
        "annotations": {
            "readOnlyHint": tool.get("name") in _READ_ONLY_TOOLS,
            "destructiveHint": False,
            "openWorldHint": False,
        },
    }


class LabMCPServer:
    """MCP JSON-RPC 2.0 handler backed by `LabClient` and `ResearchLedger`."""

    def __init__(self, client: LabClient, *, ledger: ResearchLedger | None = None):
        self.client = client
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
        if include_report and out["state"] == "succeeded":
            rep = (await self.client.call(Request(get_run_report={"id": run_id}))).get_run_report
            out["quantstats"] = {
                "version": rep.quantstats_version,
                "figures": dict(rep.figures),
            }
        return out

    async def _get_sweep_detail(self, sweep_id: str) -> dict:
        sweep = (await self.client.call(Request(get_sweep={"id": sweep_id}))).get_sweep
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

    async def call_tool(self, name: str, args: dict) -> dict:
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
            allow_holdout = bool(args.get("allow_holdout", False))
            if session_id:
                self.ledger.check_holdout_boundary(
                    session_id, str(args["last_day"]), allow_holdout=allow_holdout
                )
                self.ledger.consume_trial(session_id, 1, allow_over_budget=allow_holdout)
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
            await self.client.call(Request(start_factor=req))
            if not args.get("wait", True):
                return {"id": factor_id, "state": "running"}
            result = await self._wait_factor(factor_id, float(args.get("timeout_seconds", 300)))
            if session_id:
                ok = result.get("state") == "succeeded"
                best_icir = None
                if ok and result.get("horizons"):
                    best_h = max(
                        result["horizons"],
                        key=lambda h: abs(h["icir"]) if h.get("icir") is not None else -1.0,
                    )
                    best_icir = best_h.get("icir")
                if hypothesis_id and ok:
                    snap = {"icir": round(best_icir, 4)} if best_icir is not None else {}
                    self.ledger.link_artifact(hypothesis_id, factor_id=factor_id, metrics=snap)
                summary = (
                    f"factor {args['factor']} ({factor_id})"
                    + (f" ICIR={best_icir:.2f}" if best_icir is not None else "")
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
            allow_holdout = bool(args.get("allow_holdout", False))
            if session_id:
                self.ledger.check_holdout_boundary(
                    session_id, str(args["last_day"]), allow_holdout=allow_holdout
                )
                self.ledger.consume_trial(session_id, 1, allow_over_budget=allow_holdout)
            bt = _build_backtest(args, self.client.repository, run_id)
            await self.client.call(Request(start_backtest=bt))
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
                    self.ledger.link_artifact(hypothesis_id, run_id=run_id, metrics=snap)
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

        if name == "lab_run_sweep":
            sweep_id = str(args.get("id") or _gen_id("sw"))
            session_id = str(args.get("session_id") or "").strip()
            hypothesis_id = str(args.get("hypothesis_id") or "").strip()
            allow_holdout = bool(args.get("allow_holdout", False))
            if session_id:
                self.ledger.check_holdout_boundary(
                    session_id, str(args["last_day"]), allow_holdout=allow_holdout
                )
                # Slippage stress tests one fixed strategy across costs (1 trial); parameter/strategy searches charge full combos.
                param_values = dict(args.get("values") or {})
                strategies = list(args.get("strategies") or [])
                if param_values or strategies:
                    trials = 1
                    for vals in param_values.values():
                        trials *= max(1, len(vals))
                    mode = str(args.get("search_mode") or "")
                    max_t = int(args.get("max_trials", 0))
                    if mode in ("lhs", "bayes") and max_t > 0:
                        trials = min(trials, max_t)
                    if strategies:
                        trials *= len(strategies)
                else:
                    trials = 1
                self.ledger.consume_trial(session_id, trials, allow_over_budget=allow_holdout)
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
            await self.client.call(Request(start_sweep=sweep))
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
                    self.ledger.link_artifact(hypothesis_id, sweep_id=sweep_id, metrics=snap)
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
            return {
                "running_processes": act.running_processes,
                "max_processes": act.max_processes,
                "queued_runs": act.queued_runs,
                "active": [_task_to_dict(t) for t in act.active],
                "recent": [_task_to_dict(t) for t in act.recent],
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
                factor_id=str(args.get("factor_id") or ""),
                run_id=str(args.get("run_id") or ""),
                sweep_id=str(args.get("sweep_id") or ""),
                metrics=dict(args.get("metrics") or {}) if args.get("metrics") else None,
            )

        if name == "ledger_transition_hypothesis":
            return self.ledger.transition_hypothesis(
                hypothesis_id=str(args["hypothesis_id"]),
                stage=str(args["stage"]),
                verdict_reason=str(args.get("verdict_reason") or ""),
                failure_tags=list(args.get("failure_tags") or []),
                seat=str(args.get("seat") or "thinker-1"),
            )

        if name == "ledger_post_event":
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
                accepted=args.get("accepted"),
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
            return {
                "matches": self.ledger.search_graveyard(
                    query=str(args.get("query") or ""),
                    family=str(args.get("family") or ""),
                    tag=str(args.get("tag") or ""),
                    session_id=str(args.get("session_id") or ""),
                    limit=int(args.get("limit", 30)),
                )
            }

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
                min_dsr=float(args.get("min_dsr", 0.95)),
                max_pbo=float(args.get("max_pbo", 0.50)),
                min_breakeven_slippage_ticks=int(args.get("min_breakeven_slippage_ticks", 2)),
                max_year_share=float(args.get("max_year_share", 0.60)),
                max_symbol_share=float(args.get("max_symbol_share", 0.60)),
                max_cap_hit_rate=float(args.get("max_cap_hit_rate", 0.25)),
                min_holdout_sharpe=float(args.get("min_holdout_sharpe", 0.0)),
                seat=str(args.get("seat") or "red-team"),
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
    args = parser.parse_args()
    client = LabClient(args.root, endpoint=args.endpoint, repository=args.repository)
    server = LabMCPServer(client)

    async def run_server():
        try:
            await serve_stdio(server)
        finally:
            server.close()
            await client.close()

    asyncio.run(run_server())


if __name__ == "__main__":
    main()
