"""Deterministic Barrier and Red-Team anti-overfitting checks for AI research.

Every check runs against Lab's persisted factor/backtest/sweep records and logs
its structured pass/fail verdict directly into `ResearchLedger`.
"""
import ast
import json
import math

import numpy as np

from asterion.lab_pb2 import Request, RunState

from asterion_lab import statistics as lab_stats
from asterion_lab.client import LabClient
from asterion_lab.ledger import ResearchLedger
from asterion_lab.runs import SLIPPAGE_STRESS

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


def inspect_source_ast(source: str) -> list[dict]:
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
        res = (
            await client.call(Request(get_factor_result={"id": resolved_factor}))
        ).get_factor_result
        if res.horizons:
            best_h = max(res.horizons, key=lambda h: abs(h.ir) if h.HasField("ir") else -1.0)
            best_icir = abs(best_h.ir) if best_h.HasField("ir") else 0.0
            if min_abs_icir is not None:
                ok_icir = best_icir >= float(min_abs_icir)
                if not ok_icir:
                    add_tag("weak_signal")
                checks.append(
                    {
                        "name": "factor_icir",
                        "passed": ok_icir,
                        "value": best_icir,
                        "threshold": float(min_abs_icir),
                        "detail": f"max |ICIR|={best_icir:.3f} at H={best_h.horizon}",
                    }
                )
        # Cross-factor correlation redundancy check when evaluated alongside extra_factors
        n_factors = len(res.factor_names)
        if n_factors >= 2 and len(res.correlations) == n_factors * n_factors:
            max_pair_corr = 0.0
            max_pair_names = ""
            for i in range(n_factors):
                for j in range(i + 1, n_factors):
                    cell = res.correlations[i * n_factors + j]
                    if cell.HasField("value") and math.isfinite(cell.value):
                        val = abs(cell.value)
                        if val > max_pair_corr:
                            max_pair_corr = val
                            max_pair_names = f"{res.factor_names[i]} vs {res.factor_names[j]}"
            ok_corr = max_pair_corr <= float(max_corr)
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
        if max_turnover is not None and res.groups:
            turnovers = [g.turnover for g in res.groups if g.HasField("turnover") and math.isfinite(g.turnover)]
            if turnovers:
                peak_to = max(turnovers)
                ok_to = peak_to <= float(max_turnover)
                if not ok_to:
                    add_tag("cost_killed")
                checks.append(
                    {
                        "name": "factor_turnover",
                        "passed": ok_to,
                        "value": peak_to,
                        "threshold": float(max_turnover),
                        "detail": f"peak group turnover={peak_to:.3f}",
                    }
                )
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

    passed = all(c["passed"] for c in checks) if checks else True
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


def _extract_daily_series(detail, diagnostics: dict) -> tuple[list[str], list[float]]:
    daily = diagnostics.get("daily") if isinstance(diagnostics.get("daily"), dict) else {}
    days = list(daily.get("days") or [])
    returns = [float(r) for r in (daily.get("daily_return") or [])]
    if days and len(days) == len(returns):
        return days, returns
    # Fallback to settlement equity series when diagnostics daily series is absent.
    out_days: list[str] = []
    out_rets: list[float] = []
    prev_eq: float | None = None
    for row in detail.days:
        try:
            eq = float(row.equity.text)
        except ValueError:
            continue
        if prev_eq is not None and prev_eq > 0.0:
            out_days.append(row.trading_day)
            out_rets.append((eq - prev_eq) / prev_eq)
        prev_eq = eq
    return out_days, out_rets


async def red_team_audit(
    client: LabClient,
    ledger: ResearchLedger,
    *,
    session_id: str,
    hypothesis_id: str,
    run_id: str,
    sweep_id: str = "",
    min_dsr: float = 0.95,
    max_pbo: float = 0.50,
    min_breakeven_slippage_ticks: int = 2,
    max_year_share: float = 0.60,
    max_symbol_share: float = 0.60,
    max_cap_hit_rate: float = 0.25,
    min_holdout_sharpe: float = 0.0,
    seat: str = "red-team",
) -> dict:
    """Adversarial anti-overfitting audit required before marking a hypothesis `candidate`."""
    session = ledger.get_session_summary(session_id)
    hyp = ledger.get_hypothesis(hypothesis_id)
    if hyp["session_id"] != session_id:
        raise ValueError(f"hypothesis {hypothesis_id} does not belong to session {session_id}")

    detail = (await client.call(Request(get_run={"id": run_id}))).get_run
    if detail.summary.state != RunState.RUN_STATE_SUCCEEDED:
        raise ValueError(f"run {run_id} has not succeeded; cannot run Red-Team audit")

    record = json.loads(detail.record) if detail.record else {}
    data = record.get("data") if isinstance(record.get("data"), dict) else {}
    diagnostics = data.get("diagnostics") if isinstance(data.get("diagnostics"), dict) else {}
    metrics = dict(detail.summary.metrics)
    daily_days, daily_returns = _extract_daily_series(detail, diagnostics)

    sweep = None
    if sweep_id:
        sweep = (await client.call(Request(get_sweep={"id": sweep_id}))).get_sweep

    checks: list[dict] = []
    failure_tags: list[str] = []

    def add_tag(tag: str):
        if tag not in failure_tags:
            failure_tags.append(tag)

    # 1. Session-wide Deflated Sharpe Ratio (Bailey & López de Prado 2014)
    diag_trials = int((diagnostics.get("significance") or {}).get("trials") or 1)
    effective_trials = max(1, int(session["trials_used"]), diag_trials)
    sr_variance = None
    if sweep is not None:
        sweep_sharpes = [
            float(r.metrics["sharpe"])
            for r in sweep.runs
            if r.state == RunState.RUN_STATE_SUCCEEDED
            and "sharpe" in r.metrics
            and math.isfinite(r.metrics["sharpe"])
        ]
        if len(sweep_sharpes) >= 2:
            sr_variance = float(np.var(sweep_sharpes, ddof=1))
            effective_trials = max(effective_trials, len(sweep_sharpes))

    dsr_res = lab_stats.deflated_sharpe_ratio(
        daily_returns,
        trials=effective_trials,
        sr_variance=sr_variance,
        annual_periods=252.0,
    )
    dsr_val = dsr_res["dsr"] if dsr_res is not None else None
    ok_dsr = dsr_val is not None and dsr_val >= float(min_dsr)
    if not ok_dsr:
        add_tag("overfit_dsr")
    checks.append(
        {
            "name": "deflated_sharpe_ratio",
            "passed": ok_dsr,
            "value": dsr_val,
            "threshold": float(min_dsr),
            "trials": effective_trials,
            "detail": (
                f"DSR={dsr_val:.3f} (N={effective_trials}, E[max SR]={dsr_res['expected_max_sharpe']:.2f})"
                if dsr_res is not None
                else "insufficient return observations for DSR"
            ),
        }
    )

    # 2. CSCV Probability of Backtest Overfitting (PBO) from sweep
    pbo_val = None
    if sweep is not None and sweep.HasField("pbo") and math.isfinite(sweep.pbo):
        pbo_val = float(sweep.pbo)
        ok_pbo = pbo_val <= float(max_pbo)
        if not ok_pbo:
            add_tag("overfit_pbo")
        checks.append(
            {
                "name": "cscv_pbo",
                "passed": ok_pbo,
                "value": pbo_val,
                "threshold": float(max_pbo),
                "detail": f"PBO={pbo_val:.3f} (limit {max_pbo:.2f})",
            }
        )

    # 3. Net profitability & slippage survival
    costs = diagnostics.get("costs") if isinstance(diagnostics.get("costs"), dict) else {}
    gross_pnl = float(costs.get("gross_pnl") or 0.0)
    net_pnl = float(costs.get("net_pnl") or 0.0)
    total_cost = float(costs.get("fees") or 0.0) + float(costs.get("estimated_slippage") or 0.0)
    cost_drag = (total_cost / gross_pnl) if gross_pnl > 0.0 else None
    ok_net = net_pnl > 0.0 and (cost_drag is None or cost_drag < 0.70)
    if not ok_net:
        add_tag("cost_killed")
    checks.append(
        {
            "name": "net_cost_survival",
            "passed": ok_net,
            "value": cost_drag,
            "detail": (
                f"net_pnl={net_pnl:.2f}, cost_drag={cost_drag:.1%}"
                if cost_drag is not None
                else f"net_pnl={net_pnl:.2f}, gross_pnl={gross_pnl:.2f}"
            ),
        }
    )

    if sweep is not None:
        stress_runs = []
        for r in sweep.runs:
            if SLIPPAGE_STRESS in r.params and r.state == RunState.RUN_STATE_SUCCEEDED:
                ticks = int(r.params[SLIPPAGE_STRESS].integer)
                stress_runs.append((ticks, float(r.metrics.get("total_return", 0.0)), float(r.metrics.get("sharpe", 0.0))))
        if stress_runs:
            eligible = [item for item in stress_runs if item[0] >= int(min_breakeven_slippage_ticks)]
            ok_slip = bool(eligible) and all(ret > 0.0 and sr > 0.0 for _, ret, sr in eligible)
            if not ok_slip:
                add_tag("cost_killed")
            checks.append(
                {
                    "name": "slippage_stress_survival",
                    "passed": ok_slip,
                    "detail": (
                        f"checked slippage >= {min_breakeven_slippage_ticks} ticks: "
                        + ", ".join(f"{t}t: ret={ret:.2%} SR={sr:.2f}" for t, ret, sr in sorted(eligible))
                        if eligible
                        else f"no stress run at >= {min_breakeven_slippage_ticks} slippage ticks"
                    ),
                }
            )

    # 4. Single-year PnL concentration (when spanning >= 2 calendar years)
    year_returns: dict[str, float] = {}
    for day, ret in zip(daily_days, daily_returns):
        yr = day[:4]
        year_returns[yr] = (1.0 + year_returns.get(yr, 0.0)) * (1.0 + ret) - 1.0
    if len(year_returns) >= 2:
        pos_sum = sum(v for v in year_returns.values() if v > 0.0)
        top_yr, top_val = max(year_returns.items(), key=lambda kv: kv[1])
        year_share = (top_val / pos_sum) if pos_sum > 0.0 else 1.0
        ok_yr = year_share <= float(max_year_share)
        if not ok_yr:
            add_tag("single_year_conc")
        checks.append(
            {
                "name": "year_concentration",
                "passed": ok_yr,
                "value": year_share,
                "threshold": float(max_year_share),
                "detail": f"top year {top_yr} accounts for {year_share:.1%} of positive yearly return",
            }
        )

    # 5. Single-symbol PnL concentration (when >= 2 symbols traded)
    by_symbol = diagnostics.get("by_symbol") or []
    active_syms = [s for s in by_symbol if abs(float(s.get("net_pnl") or 0.0)) > 0.0]
    if len(active_syms) >= 2:
        pos_sym_sum = sum(float(s["net_pnl"]) for s in active_syms if float(s["net_pnl"]) > 0.0)
        top_sym = max(active_syms, key=lambda s: float(s["net_pnl"]))
        sym_share = (float(top_sym["net_pnl"]) / pos_sym_sum) if pos_sym_sum > 0.0 else 1.0
        ok_sym = sym_share <= float(max_symbol_share)
        if not ok_sym:
            add_tag("single_symbol_conc")
        checks.append(
            {
                "name": "symbol_concentration",
                "passed": ok_sym,
                "value": sym_share,
                "threshold": float(max_symbol_share),
                "detail": f"top symbol {top_sym.get('symbol')} accounts for {sym_share:.1%} of positive net PnL",
            }
        )

    # 6. Capacity / 10% participation cap hit rate
    capacity = diagnostics.get("capacity") if isinstance(diagnostics.get("capacity"), dict) else {}
    cap_rate = capacity.get("cap_hit_rate")
    if cap_rate is not None and math.isfinite(float(cap_rate)):
        ok_cap = float(cap_rate) <= float(max_cap_hit_rate)
        if not ok_cap:
            add_tag("capacity_hit")
        checks.append(
            {
                "name": "capacity_participation",
                "passed": ok_cap,
                "value": float(cap_rate),
                "threshold": float(max_cap_hit_rate),
                "detail": f"10% bar-volume cap hit on {float(cap_rate):.1%} of active bars",
            }
        )

    # 7. Sealed Holdout OOS check when session defines holdout_begin and run spans it
    oos_sharpe = None
    holdout_begin = session.get("holdout_begin") or ""
    if holdout_begin and daily_days:
        oos_rets = [r for d, r in zip(daily_days, daily_returns) if d >= holdout_begin]
        if len(oos_rets) >= 4:
            oos_arr = np.asarray(oos_rets, dtype=float)
            oos_std = float(np.std(oos_arr, ddof=1))
            oos_ret = float(np.prod(1.0 + oos_arr) - 1.0)
            oos_sharpe = (
                float(np.mean(oos_arr)) / oos_std * math.sqrt(252.0) if oos_std > 0.0 else 0.0
            )
            ok_oos = oos_sharpe >= float(min_holdout_sharpe) and oos_ret > 0.0
            if not ok_oos:
                add_tag("holdout_decay")
            checks.append(
                {
                    "name": "holdout_oos",
                    "passed": ok_oos,
                    "value": oos_sharpe,
                    "oos_return": oos_ret,
                    "oos_days": len(oos_rets),
                    "detail": f"holdout >= {holdout_begin} ({len(oos_rets)}d): SR={oos_sharpe:.2f}, ret={oos_ret:.2%}",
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

    ledger.link_artifact(
        hypothesis_id,
        run_id=run_id,
        sweep_id=sweep_id,
        metrics=headline,
    )
    summary = (
        f"Red-Team {'ACCEPTED' if passed else 'REJECTED'} {hypothesis_id} "
        f"({sum(1 for c in checks if c['passed'])}/{len(checks)} checks)"
        + (f" [{', '.join(failure_tags)}]" if failure_tags else "")
    )
    ledger.post_event(
        session_id=session_id,
        hypothesis_id=hypothesis_id,
        seat=seat,
        kind="verdict",
        summary=summary,
        detail={"checks": checks, "failure_tags": failure_tags, "metrics": headline},
        run_id=run_id,
        sweep_id=sweep_id,
        accepted=passed,
    )
    return {
        "passed": passed,
        "checks": checks,
        "failure_tags": failure_tags,
        "metrics": headline,
        "effective_trials": effective_trials,
        "summary": summary,
    }
