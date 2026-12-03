"""Deterministic Barrier and Red-Team anti-overfitting checks for AI research.

Every check runs against Lab's persisted factor/backtest/sweep records and logs
its structured pass/fail verdict directly into `ResearchLedger`.
"""
import ast
import asyncio
from decimal import Decimal
import json
import math

import numpy as np

from asterion.lab_pb2 import Request, RunState

from asterion_lab import statistics as lab_stats
from asterion_lab.client import LabClient
from asterion_lab.ledger import ResearchLedger
from asterion_lab.runs import COMPETING_FLOW, DEPOSIT, SLIPPAGE_STRESS

_FORBIDDEN_IMPORTS = frozenset(
    {
        "urllib",
        "requests",
        "httpx",
        "http",
        "socket",
        "subprocess",
        "shutil",
        "ctypes",
        "ftplib",
        "smtplib",
    }
)


def _neg_int_literal(node: ast.AST) -> int | None:
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        if isinstance(node.operand, ast.Constant) and isinstance(node.operand.value, (int, float)):
            val = node.operand.value
            if val > 0:
                return -int(val)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and node.value < 0:
        return int(node.value)
    return None


def inspect_source_ast(source: str | bytes) -> list[dict]:
    """Static checks for syntax errors, negative-shift lookahead, and forbidden I/O imports."""
    issues: list[dict] = []
    try:
        tree = ast.parse(source)
    except SyntaxError as err:
        return [{"tag": "implementation_bug", "message": f"syntax error at line {err.lineno}: {err.msg}"}]

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in _FORBIDDEN_IMPORTS:
                    issues.append(
                        {
                            "tag": "implementation_bug",
                            "message": f"line {node.lineno}: forbidden non-deterministic/IO import '{root}'",
                        }
                    )
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".", 1)[0]
            if root in _FORBIDDEN_IMPORTS:
                issues.append(
                    {
                        "tag": "implementation_bug",
                        "message": f"line {node.lineno}: forbidden non-deterministic/IO import '{root}'",
                    }
                )
        elif isinstance(node, ast.Call):
            fn_name = ""
            if isinstance(node.func, ast.Attribute):
                fn_name = node.func.attr
            elif isinstance(node.func, ast.Name):
                fn_name = node.func.id
            if fn_name in ("shift", "roll"):
                # shift(-k) or np.roll(arr, -k) peeks forward into future bars.
                arg_positions = (0,) if fn_name == "shift" else (0, 1)
                for idx in arg_positions:
                    if idx < len(node.args):
                        neg = _neg_int_literal(node.args[idx])
                        if neg is not None:
                            issues.append(
                                {
                                    "tag": "lookahead",
                                    "message": f"line {node.lineno}: {fn_name}({neg}) peeks into future bars",
                                }
                            )
                for kw in node.keywords:
                    if kw.arg in ("periods", "n", "shift"):
                        neg = _neg_int_literal(kw.value)
                        if neg is not None:
                            issues.append(
                                {
                                    "tag": "lookahead",
                                    "message": f"line {node.lineno}: {fn_name}({kw.arg}={neg}) peeks into future bars",
                                }
                            )
    return issues


async def barrier_check(
    client: LabClient,
    ledger: ResearchLedger,
    *,
    session_id: str,
    hypothesis_id: str = "",
    module_path: str = "",
    factor_id: str = "",
    max_corr: float = 0.75,
    max_turnover: float | None = None,
    min_abs_icir: float | None = None,
    seat: str = "barrier",
) -> dict:
    """Run Barrier pre-screening: AST hygiene/lookahead, Graveyard overlap, and factor redundancy."""
    checks: list[dict] = []
    failure_tags: list[str] = []
    graveyard_matches: list[dict] = []

    def add_tag(tag: str):
        if tag not in failure_tags:
            failure_tags.append(tag)

    hyp = ledger.get_hypothesis(hypothesis_id) if hypothesis_id else None
    if hyp and hyp["session_id"] != session_id:
        raise ValueError("hypothesis belongs to another session")
    resolved_module = module_path or (hyp["module_ref"] if hyp else "") or ""
    resolved_factor = factor_id or (hyp["factor_id"] if hyp else "") or ""

    # 1. Static AST audit on user strategy/factor source
    if resolved_module:
        src = (
            await client.call(
                Request(read_source={"path": resolved_module, "repository": str(client.repository)})
            )
        ).read_source
        ast_issues = inspect_source_ast(src.content)
        for issue in ast_issues:
            add_tag(issue["tag"])
        checks.append(
            {
                "name": "ast_hygiene",
                "passed": len(ast_issues) == 0,
                "detail": "ok" if not ast_issues else "; ".join(i["message"] for i in ast_issues),
            }
        )

    # 2. Graveyard overlap lookup (advisory unless exact module already rejected)
    if hyp is not None:
        by_family = ledger.search_graveyard(family=hyp["family"], limit=10) if hyp["family"] else []
        by_module = (
            ledger.search_graveyard(query=resolved_module, limit=10) if resolved_module else []
        )
        seen: dict[str, dict] = {}
        for item in (*by_family, *by_module):
            if item["id"] != hyp["id"]:
                seen[item["id"]] = item
        graveyard_matches = list(seen.values())
        exact_module_dead = bool(
            resolved_module
            and any(item.get("module_ref") == resolved_module for item in graveyard_matches)
        )
        if exact_module_dead:
            add_tag("duplicate_graveyard")
        checks.append(
            {
                "name": "graveyard_overlap",
                "passed": not exact_module_dead,
                "matches": len(graveyard_matches),
                "detail": (
                    f"exact module {resolved_module} already rejected in Graveyard"
                    if exact_module_dead
                    else f"{len(graveyard_matches)} related Graveyard entries"
                ),
            }
        )

    # 3. Factor significance, redundancy correlation, turnover, and holdout sign check
    if resolved_factor:
        if not any(t["id"] == resolved_factor and t["kind"] == "factor" and t["state"] == "admitted"
                   and (not hyp or t["hypothesis_id"] == hyp["id"]) for t in ledger.trials(session_id)):
            raise ValueError("factor was not admitted for this research hypothesis")
        res = (
            await client.call(Request(get_factor_result={"id": resolved_factor}))
        ).get_factor_result
        primary = next((h for h in res.horizons if h.horizon == res.evaluation.horizons[0]), None)
        icir = abs(primary.ir) if primary is not None and primary.HasField("ir") else None
        hac = primary.t_hac if primary is not None and primary.HasField("t_hac") else None
        ok_icir = icir is not None and hac is not None and (min_abs_icir is None or icir >= min_abs_icir)
        if not ok_icir:
            add_tag("weak_signal")
        checks.append({"name": "factor_icir", "passed": ok_icir, "value": icir, "t_hac": hac,
                       "horizon": res.evaluation.horizons[0], "threshold": min_abs_icir,
                       "observations": primary.days if primary is not None else 0})
        # Cross-factor correlation redundancy check when evaluated alongside extra_factors
        n_factors = len(res.factor_names)
        if n_factors >= 2:
            max_pair_corr = None
            complete = len(res.correlations) == n_factors * n_factors
            max_pair_names = ""
            for i in range(n_factors):
                for j in range(i + 1, n_factors):
                    if i * n_factors + j >= len(res.correlations):
                        continue
                    cell = res.correlations[i * n_factors + j]
                    if cell.HasField("value") and math.isfinite(cell.value):
                        val = abs(cell.value)
                        if max_pair_corr is None or val > max_pair_corr:
                            max_pair_corr = val
                            max_pair_names = f"{res.factor_names[i]} vs {res.factor_names[j]}"
                    else:
                        complete = False
            ok_corr = complete and max_pair_corr is not None and max_pair_corr <= float(max_corr)
            if not ok_corr:
                add_tag("redundant_factor")
            checks.append(
                {
                    "name": "factor_redundancy",
                    "passed": ok_corr,
                    "value": max_pair_corr,
                    "threshold": float(max_corr),
                    "detail": (
                        f"max |corr|={max_pair_corr:.3f} ({max_pair_names})"
                        if max_pair_names
                        else "no finite pair correlations"
                    ),
                }
            )
        # Turnover check on top/bottom quantile groups
        if max_turnover is not None:
            turnovers = [g.turnover for g in res.groups if g.HasField("turnover") and math.isfinite(g.turnover)]
            peak = max(turnovers, default=None)
            ok = peak is not None and peak <= max_turnover
            if not ok:
                add_tag("cost_killed")
            checks.append({"name": "factor_turnover", "passed": ok, "value": peak, "threshold": max_turnover})
        # Holdout IC sign flip check when holdout_day was evaluated
        if res.development_horizons and res.holdout_horizons:
            dev_ic = res.development_horizons[0].mean if res.development_horizons[0].HasField("mean") else None
            hold_ic = res.holdout_horizons[0].mean if res.holdout_horizons[0].HasField("mean") else None
            if dev_ic is not None and hold_ic is not None and dev_ic != 0:
                same_sign = (dev_ic > 0 and hold_ic > 0) or (dev_ic < 0 and hold_ic < 0)
                if not same_sign:
                    add_tag("holdout_decay")
                checks.append(
                    {
                        "name": "factor_holdout_sign",
                        "passed": same_sign,
                        "detail": f"dev IC={dev_ic:.4f}, holdout IC={hold_ic:.4f}",
                    }
                )

    passed = bool(resolved_module or resolved_factor) and all(c["passed"] for c in checks)
    summary = (
        f"Barrier {'PASS' if passed else 'FAIL'} ({sum(1 for c in checks if c['passed'])}/{len(checks)} checks)"
        + (f" [{', '.join(failure_tags)}]" if failure_tags else "")
    )
    ledger.post_event(
        session_id=session_id,
        hypothesis_id=hypothesis_id,
        seat=seat,
        kind="checker",
        summary=summary,
        detail={"checks": checks, "failure_tags": failure_tags},
        factor_id=resolved_factor,
        accepted=passed,
    )
    return {
        "passed": passed,
        "checks": checks,
        "failure_tags": failure_tags,
        "graveyard_matches": [
            {
                "id": m["id"],
                "title": m["title"],
                "family": m["family"],
                "failure_tags": m["failure_tags"],
                "verdict_reason": m["verdict_reason"],
            }
            for m in graveyard_matches[:5]
        ],
        "summary": summary,
    }


async def _run_record(client, identity):
    return (await client.call(Request(get_run={"id": identity, "settlements_only": True}))).get_run


def _daily_record(detail):
    record = json.loads(detail.record)
    previous = Decimal(record["costs"]["deposit"])
    returns = {}
    for day in detail.days:
        equity = Decimal(day.equity.text)
        if previous <= 0:
            raise ValueError("settlement return is undefined after non-positive equity")
        returns[day.trading_day] = float(equity / previous - 1)
        previous = equity
    return record, returns


async def _development_evidence(client, trials, candidate, session):
    curves, raw, missing = [], 0, 0
    base = candidate.summary
    for trial in trials:
        if trial["kind"] in ("stress", "factor"):
            continue
        raw += trial["cost"]
        if trial["state"] == "deleted":
            missing += trial["cost"]
            continue
        if trial["state"] != "admitted":
            raise ValueError("development submission is unresolved")
        if trial["kind"] == "run":
            ids = [trial["id"]]
        else:
            sweep = (await client.call(Request(get_sweep={"id": trial["id"]}))).get_sweep
            if sweep.active:
                raise ValueError("development sweep is still running")
            ids = [r.id for r in sweep.runs if r.state == RunState.RUN_STATE_SUCCEEDED]
            missing += trial["cost"] - len(ids)
        for rid in ids:
            item = candidate if rid == candidate.summary.id else await _run_record(client, rid)
            if item.summary.state == RunState.RUN_STATE_RUNNING:
                raise ValueError("development run is still running")
            if item.summary.state != RunState.RUN_STATE_SUCCEEDED:
                missing += 1
                continue
            try:
                _, curve = _daily_record(item)
            except ValueError:
                missing += 1
                continue
            if item.summary.pinned.dataset_version != session["dataset_version"] or (
                session["holdout_begin"] and any(d >= session["holdout_begin"] for d in curve)
            ):
                raise ValueError("development evidence is outside the registered dataset or dates")
            comparable = (item.summary.first_day, item.summary.last_day, item.summary.period) == (
                base.first_day,
                base.last_day,
                base.period,
            )
            if not comparable or len(curve) < 4 or not all(math.isfinite(r) for r in curve.values()):
                missing += 1
            else:
                curves.append(curve)
    distinct, effective, variance, pbo = lab_stats.selection_evidence(curves)
    return raw, distinct, effective + missing, variance if not missing else None, pbo, missing


async def _frozen_files(client, run_id):
    frozen = (await client.call(Request(build_package={"run_id": run_id}))).build_package
    return {f.path: f.content for f in frozen.files}


async def _stress_matches(client, run, base, candidate_files):
    def settings(s):
        return {f.name: v for f, v in s.settings.ListFields()
                if f.name not in ("slippage_ticks", "competing_flow_multiple")}

    same = (
        run.strategy == base.strategy
        and run.pinned.dataset_version == base.pinned.dataset_version
        and run.first_day == base.first_day
        and run.last_day == base.last_day
        and run.period == base.period
        and run.symbols == base.symbols
        and run.params == base.params
        and settings(run) == settings(base)
    )
    return same and await _frozen_files(client, run.id) == candidate_files


async def red_team_audit(
    client: LabClient,
    ledger: ResearchLedger,
    *,
    session_id: str,
    hypothesis_id: str,
    run_id: str,
    sweep_id: str = "",
    seat: str = "redteam",
) -> dict:
    """Adversarial anti-overfitting audit required before marking a hypothesis `candidate`."""
    session = ledger.get_session_summary(session_id)
    hyp = ledger.get_hypothesis(hypothesis_id)
    if hyp["session_id"] != session_id:
        raise ValueError(f"hypothesis {hypothesis_id} does not belong to session {session_id}")

    if hyp["stage"] == "rejected":
        raise ValueError("a rejected hypothesis must be revised as a new hypothesis")
    trials = ledger.trials(session_id)
    own = {
        t["id"]: t["kind"] for t in trials if t["hypothesis_id"] == hypothesis_id and t["state"] == "admitted"
    }
    detail = await _run_record(client, run_id)
    base = detail.summary
    if own.get(run_id) != "run" and own.get(base.sweep_id) != "sweep":
        raise ValueError("candidate is not a development run of this hypothesis")
    if base.pinned.dataset_version != session["dataset_version"]:
        raise ValueError("candidate dataset differs from its registered version")
    if base.state != RunState.RUN_STATE_SUCCEEDED:
        raise ValueError(f"run {run_id} has not succeeded")
    if sweep_id and own.get(sweep_id) != "stress":
        raise ValueError("slippage evidence must be an admitted stress sweep of this hypothesis")
    record, curve = _daily_record(detail)
    diagnostics = record["data"].get("diagnostics", {})
    daily_days, daily_returns = list(curve), list(curve.values())
    used = ledger.holdout_use(session_id)
    if used:
        used = ledger.open_holdout(session, hyp, run_id, record["started_ns"], sweep_id, trials)
        if used["result"]:
            return json.loads(used["result"])
    metrics = dict(base.metrics)
    raw, choices, effective_trials, sr_variance, pbo, missing = await _development_evidence(
        client, trials, detail, session
    )
    checks: list[dict] = []
    failure_tags: list[str] = []

    def add_tag(tag: str):
        if tag not in failure_tags:
            failure_tags.append(tag)

    candidate_files = await _frozen_files(client, run_id)
    issues = [
        {"path": path, **issue}
        for path, source in candidate_files.items()
        for issue in inspect_source_ast(source)
    ]
    for issue in issues:
        add_tag(issue["tag"])
    checks.append({"name": "frozen_source", "passed": not issues, "issues": issues})

    # 1. Session-wide Deflated Sharpe Ratio (Bailey & López de Prado 2014)
    dsr_res = lab_stats.deflated_sharpe_ratio(
        daily_returns,
        trials=effective_trials,
        sr_variance=sr_variance,
        annual_periods=252.0,
    )
    dsr_val = dsr_res["dsr"] if dsr_res is not None else None
    ok_dsr = dsr_val is not None and dsr_val >= 0.95
    if not ok_dsr:
        add_tag("overfit_dsr")
    checks.append(
        {
            "name": "deflated_sharpe_ratio",
            "passed": ok_dsr,
            "value": dsr_val,
            "threshold": 0.95,
            "trials": effective_trials, "attempts": raw, "distinct_curves": choices, "missing": missing,
            "detail": (
                f"DSR={dsr_val:.3f} (N={effective_trials}, E[max SR]={dsr_res['expected_max_sharpe']:.2f})"
                if dsr_res is not None
                else "insufficient return observations for DSR"
            ),
        }
    )

    # 2. CSCV Probability of Backtest Overfitting (PBO) from sweep
    pbo_val = pbo["pbo"] if pbo else None
    if pbo is not None or effective_trials > 1:
        ok_pbo = pbo_val is not None and not missing and pbo_val <= 0.50
        if not ok_pbo:
            add_tag("overfit_pbo")
        checks.append({"name": "cscv_pbo", "passed": ok_pbo, "value": pbo_val, "threshold": 0.50,
                       "detail": "CSCV on common development days" if pbo else "insufficient comparable samples"})

    # 3. Net profitability & slippage survival
    costs = diagnostics.get("costs", {})
    base_capacity = diagnostics.get("capacity", {})
    gross_pnl = base_capacity.get("gross_pnl_at_open", (costs.get("gross_pnl") or 0) + (costs.get("estimated_slippage") or 0))
    net_pnl = float(Decimal(detail.days[-1].equity.text) - Decimal(record["costs"]["deposit"])) if detail.days else 0.0
    cost_drag = 1 - net_pnl / gross_pnl if gross_pnl and gross_pnl > 0 else None
    ok_net = net_pnl > 0 and cost_drag is not None and cost_drag < 0.70
    if not ok_net:
        add_tag("cost_killed")
    checks.append(
        {
            "name": "net_cost_survival",
            "passed": ok_net,
            "value": cost_drag,
            "benchmark": "contract_bar_open" if "gross_pnl_at_open" in base_capacity else "estimated_slippage",
            "detail": (
                f"net_pnl={net_pnl:.2f}, cost_drag={cost_drag:.1%}"
                if cost_drag is not None
                else f"net_pnl={net_pnl:.2f}, gross_pnl_at_open={gross_pnl}"
            ),
        }
    )

    controls = {}
    crowded_runs = []
    required_flow = hyp["plan"]["competing_flow_multiple"]
    required_ticks = max(2, base.settings.slippage_ticks)
    if sweep_id:
        stress = (await client.call(Request(get_sweep={"id": sweep_id}))).get_sweep
        if stress.active:
            raise ValueError("slippage stress is still running")
        is_capacity = stress.HasField("capacity_curve")
        if is_capacity and (not stress.capacity_curve.source_available or stress.capacity_curve.run_id != run_id):
            raise ValueError("capacity evidence must use this candidate as its frozen source")
        for member in stress.runs:
            ticks = member.params[SLIPPAGE_STRESS].integer
            if ticks < required_ticks:
                continue
            flow = member.params[COMPETING_FLOW].integer if COMPETING_FLOW in member.params else 0
            if is_capacity and (
                flow not in (0, required_flow) or Decimal(member.params[DEPOSIT].text) != Decimal(base.settings.deposit.text)
            ):
                continue
            survives = False
            capacity = {}
            if member.state == RunState.RUN_STATE_SUCCEEDED:
                run_detail = await _run_record(client, member.id)
                run = run_detail.summary
                matched = (run.settings.slippage_ticks == ticks and run.settings.competing_flow_multiple == flow
                           and await _stress_matches(client, run, base, candidate_files))
                survives = matched and run.metrics.get("total_return", 0) > 0 and run.metrics.get("sharpe", 0) > 0
                capacity = json.loads(run_detail.record)["data"].get("diagnostics", {}).get("capacity", {})
            if flow == 0:
                controls[ticks] = survives
            else:
                rate = capacity.get("cap_hit_rate")
                crowded_runs.append({
                    "run_id": member.id, "multiple": flow, "slippage_ticks": ticks, "cap_hit_rate": rate,
                    "unfilled_close_orders": capacity.get("unfilled_close_orders"),
                    "passed": survives and flow == required_flow and rate is not None and rate <= 0.25,
                })
    ok_slip = bool(controls) and all(controls.values())
    if not ok_slip:
        add_tag("cost_killed")
    checks.append({"name": "slippage_stress_survival", "passed": ok_slip,
                   "threshold": required_ticks})
    ok_crowding = (base.settings.competing_flow_multiple in (0, required_flow) and bool(crowded_runs)
                   and {row["slippage_ticks"] for row in crowded_runs} == controls.keys()
                   and all(row["passed"] for row in crowded_runs))
    if not ok_crowding:
        add_tag("crowding_stress")
    checks.append({"name": "competing_flow_stress", "passed": ok_crowding, "threshold": required_flow,
                   "candidate_multiple": base.settings.competing_flow_multiple, "runs": crowded_runs})

    # 4. Single-year PnL concentration (when spanning >= 2 calendar years)
    year_returns: dict[str, float] = {}
    for day, ret in zip(daily_days, daily_returns):
        yr = day[:4]
        year_returns[yr] = (1.0 + year_returns.get(yr, 0.0)) * (1.0 + ret) - 1.0
    if len(year_returns) >= 2:
        pos_sum = sum(v for v in year_returns.values() if v > 0.0)
        top_yr, top_val = max(year_returns.items(), key=lambda kv: kv[1])
        year_share = (top_val / pos_sum) if pos_sum > 0.0 else 1.0
        ok_yr = year_share <= 0.60
        if not ok_yr:
            add_tag("single_year_conc")
        checks.append(
            {
                "name": "year_concentration",
                "passed": ok_yr,
                "value": year_share,
                "threshold": 0.60,
                "detail": f"top year {top_yr} accounts for {year_share:.1%} of positive yearly return",
            }
        )

    # 5. Single-symbol PnL concentration (when >= 2 symbols traded)
    by_symbol = diagnostics.get("by_symbol") or []
    active_syms = [s for s in by_symbol if abs(float(s.get("net_pnl") or 0.0)) > 0.0]
    if len(base.symbols) >= 2 and active_syms:
        pos_sym_sum = sum(float(s["net_pnl"]) for s in active_syms if float(s["net_pnl"]) > 0.0)
        top_sym = max(active_syms, key=lambda s: float(s["net_pnl"]))
        sym_share = (float(top_sym["net_pnl"]) / pos_sym_sum) if pos_sym_sum > 0.0 else 1.0
        ok_sym = sym_share <= 0.60
        if not ok_sym:
            add_tag("single_symbol_conc")
        checks.append(
            {
                "name": "symbol_concentration",
                "passed": ok_sym,
                "value": sym_share,
                "threshold": 0.60,
                "detail": f"top symbol {top_sym.get('symbol')} accounts for {sym_share:.1%} of positive net PnL",
            }
        )

    # 6. Capacity / 10% participation cap hit rate
    cap_rate = base_capacity.get("cap_hit_rate")
    ok_cap = cap_rate is not None and math.isfinite(cap_rate) and cap_rate <= 0.25
    if not ok_cap:
        add_tag("capacity_hit")
    checks.append({"name": "capacity_participation", "passed": ok_cap, "value": cap_rate, "threshold": 0.25})

    oos_sharpe = None
    begin = session["holdout_begin"]
    if not begin or not hyp["plan"] or not hyp["plan"]["final_day"]:
        add_tag("holdout_missing")
        checks.append({"name": "holdout_oos", "passed": False, "detail": "no preregistered holdout"})
    elif all(c["passed"] for c in checks):
        used = ledger.open_holdout(session, hyp, run_id, record["started_ns"], sweep_id, trials)
        await client.call(Request(start_research_replay={"id": used["replay_id"]}))
        while True:
            replay = await _run_record(client, used["replay_id"])
            if replay.summary.state != RunState.RUN_STATE_RUNNING:
                break
            await asyncio.sleep(0.25)
        oos = []
        covers_end = False
        replay_error = replay.summary.error
        if replay.summary.state == RunState.RUN_STATE_SUCCEEDED:
            try:
                _, replay_curve = _daily_record(replay)
            except ValueError as err:
                replay_error = str(err)
            else:
                if any(replay_curve.get(d) != r for d, r in curve.items()):
                    replay_error = "frozen replay differs from the development returns"
                    add_tag("implementation_bug")
                else:
                    covers_end = used["last_day"] in replay_curve
                    oos = [r for d, r in replay_curve.items() if begin <= d <= used["last_day"]]
        oos_ret = None
        if len(oos) >= 4 and np.isfinite(oos).all() and np.std(oos, ddof=1) > 0:
            oos_ret = float(np.prod(1.0 + np.asarray(oos)) - 1.0)
            oos_sharpe = float(np.mean(oos) / np.std(oos, ddof=1) * math.sqrt(252))
        ok = covers_end and oos_sharpe is not None and oos_sharpe >= 0 and oos_ret > 0
        if not ok:
            add_tag("holdout_decay")
        checks.append(
            {
                "name": "holdout_oos",
                "passed": ok,
                "value": oos_sharpe,
                "oos_return": oos_ret,
                "oos_days": len(oos),
                "run_id": used["replay_id"],
                "detail": replay_error or f"{begin} to {used['last_day']}",
            }
        )

    passed = all(c["passed"] for c in checks)
    headline = {
        k: float(metrics[k])
        for k in ("sharpe", "total_return", "max_drawdown", "calmar")
        if k in metrics and math.isfinite(metrics[k])
    }
    if dsr_val is not None:
        headline["dsr"] = round(dsr_val, 4)
    if pbo_val is not None:
        headline["pbo"] = round(pbo_val, 4)
    if oos_sharpe is not None:
        headline["oos_sharpe"] = round(oos_sharpe, 4)

    summary = (
        f"Red-Team {'ACCEPTED' if passed else 'REJECTED'} {hypothesis_id} "
        f"({sum(1 for c in checks if c['passed'])}/{len(checks)} checks)"
        + (f" [{', '.join(failure_tags)}]" if failure_tags else "")
    )
    result = {
        "passed": passed,
        "checks": checks,
        "failure_tags": failure_tags,
        "metrics": headline,
        "effective_trials": effective_trials,
        "candidate": {
            "run_id": run_id,
            "started_ns": str(record["started_ns"]),
            "strategy": base.strategy,
            "params": record["params"],
            "symbols": list(base.symbols),
            "dataset_version": base.pinned.dataset_version,
            "commit": base.pinned.commit,
            "changes": base.pinned.changes,
            "stress_sweep_id": sweep_id,
        },
        "summary": summary,
    }
    if used:
        return ledger.finish_holdout(used, result, seat)
    ledger.post_event(
        session_id=session_id,
        hypothesis_id=hypothesis_id,
        seat=seat,
        kind="verdict",
        summary=summary,
        detail=result,
        run_id=run_id,
        sweep_id=sweep_id,
        accepted=False,
    )
    return result
