"""Protobuf wire-conversion helpers shared by Lab RPC handlers."""
from decimal import Decimal

from asterion.common_pb2 import ErrorCode, Period
from asterion.lab_pb2 import RunState, TaskKind

# Chart periods as chart.py names them.
PERIODS = {
    Period.PERIOD_MINUTES_1: 1,
    Period.PERIOD_MINUTES_5: 5,
    Period.PERIOD_MINUTES_10: 10,
    Period.PERIOD_MINUTES_15: 15,
    Period.PERIOD_MINUTES_30: 30,
    Period.PERIOD_MINUTES_60: 60,
    Period.PERIOD_DAY: "day",
    Period.PERIOD_WEEK: "week",
    Period.PERIOD_MONTH: "month",
    Period.PERIOD_QUARTER: "quarter",
    Period.PERIOD_YEAR: "year",
}
STATES = {
    "running": RunState.RUN_STATE_RUNNING,
    "succeeded": RunState.RUN_STATE_SUCCEEDED,
    "failed": RunState.RUN_STATE_FAILED,
    "stopped": RunState.RUN_STATE_STOPPED,
    "interrupted": RunState.RUN_STATE_INTERRUPTED,
}
TASK_KINDS = {
    "backtest": TaskKind.TASK_KIND_BACKTEST,
    "sweep": TaskKind.TASK_KIND_SWEEP,
    "batch": TaskKind.TASK_KIND_BATCH,
    "slippage": TaskKind.TASK_KIND_SLIPPAGE_STRESS,
    "capacity": TaskKind.TASK_KIND_CAPACITY_CURVE,
    "rolling": TaskKind.TASK_KIND_ROLLING,
    "factor": TaskKind.TASK_KIND_FACTOR,
    "factor_batch": TaskKind.TASK_KIND_FACTOR_BATCH,
}


def text(value) -> str:
    """An exact decimal without trailing zeros."""
    return format(Decimal(value).normalize(), "f")


def decimal(value):
    """A common.Decimal, or None to leave the field absent."""
    return None if value is None else {"text": text(value)}


def factor_label(request) -> str:
    return " + ".join([request.factor, *(extra.factor for extra in request.extra_factors)])


def error_code(name: str) -> int:
    return (
        ErrorCode.Value(f"ERROR_CODE_{name.upper()}")
        if f"ERROR_CODE_{name.upper()}" in ErrorCode.keys()
        else ErrorCode.ERROR_CODE_OPERATION_FAILED
    )


def parameters(target, values: dict):
    """Parameter values into a ParameterValue map; a rolling run's candidate
    lists are not values of one run."""
    fields = {bool: "flag", int: "integer", float: "number", str: "text"}
    for name, value in values.items():
        if type(value) in fields:
            setattr(target[name], fields[type(value)], value)


def run_settings(item, settings: dict):
    costs, risk, statistics = settings["costs"], settings["risk"], settings["statistics"]
    item.deposit.text = costs["deposit"]
    item.slippage_ticks = costs["slippage_ticks"]
    item.competing_flow_multiple = costs.get("competing_flow_multiple", 0)
    item.fee_multiplier.text = str(costs.get("fee_multiplier", "1"))
    item.margin_multiplier.text = str(costs.get("margin_multiplier", "1"))
    for name in ("max_order_lots", "max_gross_lots", "max_contract_lots"):
        getattr(item.limits, name).text = risk[name]
    item.limits.max_working_orders = risk["max_working_orders"]
    for name in (
        "max_gross_weight",
        "max_net_weight",
        "max_margin_ratio",
        "min_rebalance_weight",
        "max_price_deviation",
    ):
        getattr(item, name).text = risk.get(name, "0")
    item.max_daily_cancels_per_contract = int(risk.get("max_daily_cancels_per_contract", 0))
    item.periods_per_year = statistics["annual_periods"] or 0
    item.zero_risk_free_rate = statistics["zero_risk_free"]
    item.holdout_day = statistics["holdout_day"]


def summary(item, row):
    """A run's state and metrics as a RunSummary."""
    item.id = row["id"]
    if row["state"]:
        item.strategy = row["strategy"]
        item.pinned.dataset_version = row["dataset_version"]
        item.pinned.commit, item.pinned.changes = row["commit"], row["changes"]
        item.state, item.error = STATES[row["state"]], row["error"]
        item.started_ms = row["started_ns"] // 1_000_000
        if row["finished_ns"]:
            item.finished_ms = row["finished_ns"] // 1_000_000
    for name, value in row["metrics"].items():
        if value is not None:
            item.metrics[name] = value
    item.sweep_id = row.get("sweep", "")
    item.sweep_size = row.get("sweep_size", 0)
    item.sweep_succeeded = row.get("sweep_succeeded", 0)
    item.sweep_running = row.get("sweep_running", False)
    item.sweep_strategies = row.get("sweep_strategies", 0)
    item.capacity_sweep = bool(row.get("capacity_source"))
    if row.get("net_pnl") is not None:
        item.capacity_outcome.net_pnl.text = text(row["net_pnl"])
        item.capacity_outcome.unfilled_close_orders = row["unfilled_closes"]
    # A sweep's run that has not started has no record yet.
    if "symbols" in row:
        item.label = row["label"]
        item.symbols.extend(row["symbols"])
        item.first_day, item.last_day = row["begin_day"], row["end_day"]
        item.period = next(
            key
            for key, value in PERIODS.items()
            if value == ("day" if row["period"] == "day" else int(row["period"][:-1]))
        )
        parameters(item.params, row["params"])
        run_settings(item.settings, row["settings"])
        if rolling_info := row["settings"]["statistics"].get("rolling"):
            item.sweep_id = rolling_info["sweep"]
    return item


def write_task(target, info: dict):
    target.id = info["id"]
    target.kind = TASK_KINDS[info["kind"]]
    target.strategy = info["strategy"]
    target.symbols.extend(info["symbols"])
    target.total = info["total"]
    target.done = info["done"]
    target.succeeded = info["succeeded"]
    target.failed = info["failed"]
    target.running = info["running"]
    target.queued = info["queued"]
    target.started_ms = info["started_ms"]
    target.finished_ms = info["finished_ms"]
    target.state = STATES[info["state"]]
    target.error = info["error"]
