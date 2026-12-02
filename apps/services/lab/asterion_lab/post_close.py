"""Automated post-close Warehouse quality audit and Trading reconciliation runner.

Combines `asterion_lab.audit` (Warehouse fixed-version data checks) and
`asterion_lab.reconcile` (live Trading <-> Lab backtest reconciliation across
one or more accounts) into one CLI suitable for a daily post-close systemd timer,
with deduplicated JSON Webhook alerting compatible with Trading's `alert_webhook`.
"""
import argparse
import datetime
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import urllib.error
import urllib.request

from asterion.lab_pb2 import ReconcileLive
from asterion_lab import audit, post_close_trading, reconcile, reconcile_live
from asterion_lab.warehouse import write_durably
from asterion_lab.warehouse_client import Dataset, Endpoint


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect())


def validate_webhook_url(url: str) -> str:
    """Validate an alert webhook URL using the same rules as Trading's alert_webhook."""
    cleaned = url.strip()
    if not cleaned or len(cleaned) > 1024 or any(c == "\0" or c.isspace() for c in cleaned):
        raise ValueError("invalid alert webhook URL")
    if cleaned.startswith("https://"):
        scheme_end = 8
    elif cleaned.startswith("http://"):
        scheme_end = 7
    else:
        raise ValueError("alert webhook URL must start with https:// or http://")
    slash = cleaned.find("/", scheme_end)
    authority = cleaned[scheme_end:] if slash == -1 else cleaned[scheme_end:slash]
    if not authority or authority.startswith(":") or authority.endswith(":"):
        raise ValueError("alert webhook URL needs a host")
    return cleaned


def resolve_webhook_url(webhook_url: str = "", webhook_file: Path | None = None) -> str:
    """Resolve webhook URL from explicit arg, file, systemd credential, or env var."""
    if webhook_url:
        return validate_webhook_url(webhook_url)
    if webhook_file is not None:
        return validate_webhook_url(webhook_file.read_text(encoding="utf-8"))
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY", "").strip()
    if cred_dir:
        cred_path = Path(cred_dir) / "alert_webhook_url"
        if cred_path.is_file():
            return validate_webhook_url(cred_path.read_text(encoding="utf-8"))
    env_url = os.environ.get("ASTERION_WEBHOOK_URL", "").strip()
    if env_url:
        return validate_webhook_url(env_url)
    return ""


def send_webhook(
    url: str,
    payload: dict,
    *,
    timeout: float = 5.0,
    retry_delays: tuple[float, ...] = (0.5, 1.5, 3.5),
) -> int:
    """POST JSON payload to `url` with bounded retries on 429/5xx/network errors.

    Never embeds `url` in returned errors so secret webhook tokens stay out of logs.
    """
    target = validate_webhook_url(url)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    max_attempts = 1 + len(retry_delays)
    last_error = "unknown error"
    for attempt in range(max_attempts):
        req = urllib.request.Request(
            target,
            data=body,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        retryable = False
        try:
            with _OPENER.open(req, timeout=timeout) as resp:
                status = int(resp.status)
                if 200 <= status < 300:
                    return status
                last_error = f"HTTP {status}"
                retryable = status == 429 or status >= 500
        except urllib.error.HTTPError as err:
            status = int(err.code)
            last_error = f"HTTP {status}"
            retryable = status == 429 or status >= 500
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            last_error = f"connection error ({type(err).__name__})"
            retryable = True
        if not retryable or attempt + 1 >= max_attempts:
            break
        time.sleep(retry_delays[attempt])
    raise RuntimeError(f"alert webhook delivery failed: {last_error}")


def parse_account_spec(spec: str) -> tuple[Path, str, str]:
    """Parse `<account_dir>[::<instance_id>[::<run_id>]]`."""
    parts = spec.split("::")
    if len(parts) > 3 or not parts[0].strip():
        raise ValueError(f"invalid --trading-account spec: {spec!r}")
    path = Path(parts[0].strip())
    instance_id = parts[1].strip() if len(parts) >= 2 else ""
    run_id = parts[2].strip() if len(parts) == 3 else ""
    return path, instance_id, run_id


def _normalize_lab_root(lab_dir: Path) -> Path:
    if lab_dir.name == Dataset.provider and lab_dir.parent.name == "warehouse-cache":
        return lab_dir.parents[1]
    return lab_dir


def _alert_digest(audit_report: dict | None, account_results: list[dict]) -> str:
    audit_issue = None
    if audit_report and not audit_report["ok"]:
        audit_issue = {key: audit_report[key] for key in (
            "error", "missing_daily_days", "missing_settlement_days", "missing_minute_days",
            "volume_mismatches", "price_anomalies", "open_interest_anomalies",
        ) if audit_report.get(key)}
    issues = []
    for item in account_results:
        if item["ok"]:
            continue
        issue = {key: item[key] for key in ("account", "instance_id", "error") if key in item}
        if report := item.get("report"):
            for key in ("bar_diffs", "recorded_bar_diffs", "decision_diffs", "fill_diffs", "account_diffs", "statement_diffs"):
                if report[key]:
                    issue[key] = report[key]
            for key in ("missing_in_live", "missing_in_backtest", "missing_live_steps"):
                if missing := report["summary"]["account"][key]:
                    issue[key] = missing
        issues.append(issue)
    fingerprint = {"audit": audit_issue, "accounts": issues}
    raw = json.dumps(fingerprint, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _read_state_digest(state_file: Path | None) -> str:
    if state_file is None or not state_file.is_file():
        return ""
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        return str(data.get("last_alert_digest", ""))
    except (OSError, ValueError):
        return ""


def _write_state_digest(state_file: Path | None, digest: str):
    if state_file is None:
        return
    write_durably(state_file, json.dumps({"last_alert_digest": digest}).encode())


def _build_headline_and_details(audit_report: dict | None, account_results: list[dict]) -> tuple[str, dict]:
    issues = []
    details: dict = {}
    if audit_report is not None:
        if audit_report.get("error"):
            issues.append(f"数据自检失败({audit_report['error']})")
            details["audit"] = {"ok": False, "error": audit_report["error"]}
        else:
            s = audit_report["summary"]
            details["audit"] = {
                "ok": audit_report["ok"],
                "dataset_version": audit_report["dataset_version"][:12],
                "summary": s,
            }
            if not audit_report["ok"]:
                parts = []
                if s["missing_daily_days"] or s["missing_settlement_days"] or s["missing_minute_days"]:
                    parts.append(
                        f"缺日线{s['missing_daily_days']}/结算{s['missing_settlement_days']}/分钟{s['missing_minute_days']}"
                    )
                if s["volume_mismatches"]:
                    parts.append(f"量差{s['volume_mismatches']}")
                if s["price_anomalies"] or s["open_interest_anomalies"]:
                    parts.append(f"价格异常{s['price_anomalies']}/持仓异常{s['open_interest_anomalies']}")
                issues.append("数据质量异常: " + ", ".join(parts))

    acct_details = []
    for item in account_results:
        entry = {"account": item["account"], "ok": item["ok"]}
        if item.get("instance_id"):
            entry["instance_id"] = item["instance_id"]
        if item.get("skipped"):
            entry["skipped"] = True
            entry["reason"] = item.get("reason", "")
        elif item.get("error"):
            entry["error"] = item["error"]
            issues.append(f"账户 {item['account']} 对账失败({item['error']})")
        else:
            s = item["summary"]
            entry["statement"] = s["statement"]["status"]
            entry["bars_ok"] = s["bars"]["ok"]
            entry["decisions_ok"] = s["decisions"]["ok"]
            entry["fills_ok"] = s["fills"]["ok"]
            coverage = s["account"]
            entry["settlement"] = {key: coverage[key] for key in
                                   ("matched_days", "pending_days", "missing_in_live", "missing_in_backtest")}
            if coverage["pending_days"]:
                issues.append(f"账户 {item['account']} 待结算 " + ", ".join(coverage["pending_days"]))
            if s["fills"].get("mean_slippage_ticks") is not None:
                entry["mean_slippage_ticks"] = s["fills"]["mean_slippage_ticks"]
                entry["p90_slippage_ticks"] = s["fills"]["p90_slippage_ticks"]
            if not item["ok"]:
                diffs = []
                if not s["bars"]["ok"] or not s["recorded_bars"]["ok"]:
                    diffs.append("K线差异")
                if not s["decisions"]["ok"]:
                    diffs.append("决策差异")
                if not coverage["ok"]:
                    diffs.append("资金结算差异")
                    for key, label in (("missing_in_live", "柜台缺日"), ("missing_in_backtest", "回放缺日"), ("missing_live_steps", "策略缺日")):
                        if coverage[key]:
                            diffs.append(label + " " + ", ".join(coverage[key]))
                if s["statement"]["status"] == "mismatch":
                    diffs.append("独立结算单差异")
                if not s["fills"]["ok"]:
                    diffs.append("成交/滑点差异")
                issues.append(f"账户 {item['account']}({item['instance_id']}) 对账异常: " + ", ".join(diffs))
        acct_details.append(entry)
    if acct_details:
        details["accounts"] = acct_details

    if issues:
        headline = "；".join(issues)
    elif account_results and all(item.get("skipped") for item in account_results):
        headline = "账户对账已跳过：" + "，".join(item["reason"] for item in account_results)
    else:
        headline = "巡检通过"
    return headline, details


def _report_entry(report):
    return {"instance_id": report["metadata"]["instance_id"], "ok": report["ok"],
            "metadata": report["metadata"], "summary": report["summary"], "report": report}


def _open_on(dataset, version, day):
    observed = []
    for key in version.keys("calendar", begin=day, end=day):
        rows = dataset.read(version, key)
        observed.extend(is_open for date, is_open in rows.select("day", "open").iter_rows()
                        if str(date) == day)
    if not observed:
        raise ValueError(f"Warehouse has no exchange calendar for {day}")
    return any(observed)


def run_inspection(
    *,
    warehouse_dir: Path | None = None,
    lab_dir: Path | None = None,
    terminal_data: Path | None = None,
    statement_dir: Path | None = None,
    provider: str = "research",
    version_id: str = "",
    exchanges: set[str] | None = None,
    begin_day: str = "",
    end_day: str = "",
    recent_days: int = 0,
    skip_audit: bool = False,
    volume_tol: Decimal = Decimal(0),
    volume_rel_tol: Decimal = Decimal(0),
    max_price_jump: Decimal = Decimal("0.25"),
    max_minute_jump: Decimal = Decimal("0.15"),
    oi_jump_ratio: Decimal = Decimal("5"),
    min_oi: Decimal = Decimal("100"),
    accounts: list[tuple[Path, str, str]] | None = None,
    connections: list[str] | None = None,
    previous_day: bool = False,
    strategy_source: Path | None = None,
    allow_no_instance: bool = False,
    deposit: Decimal | None = None,
    price_tol: Decimal = Decimal(0),
    reconcile_volume_tol: Decimal = Decimal(0),
    weight_tol: Decimal = Decimal("0.000001"),
    fill_price_tol: Decimal = Decimal(0),
    webhook_url: str = "",
    always_notify: bool = False,
    state_file: Path | None = None,
    today: datetime.date | None = None,
    webhook_retry_delays: tuple[float, ...] = (0.5, 1.5, 3.5),
) -> dict:
    """Execute post-close Warehouse audit, Trading reconciliation, and optional alert push."""
    account_list = list(accounts or ())
    if skip_audit and not (account_list or connections):
        raise ValueError("nothing to inspect: enable audit or specify at least one --trading-account")
    if not skip_audit and warehouse_dir is None and lab_dir is None:
        raise ValueError("audit requires --warehouse-dir or --lab-dir")
    if connections and (terminal_data is None or lab_dir is None):
        raise ValueError("remote inspection requires --terminal-data and --lab-dir")
    if account_list and lab_dir is None:
        raise ValueError("--lab-dir is required when --trading-account is specified")
    if recent_days < 0:
        raise ValueError("--recent-days must be nonnegative")

    if previous_day:
        if begin_day or end_day or recent_days:
            raise ValueError("--previous-day supplies both date bounds")
        beijing = datetime.timezone(datetime.timedelta(hours=8))
        day = (today or datetime.datetime.now(beijing).date()) - datetime.timedelta(days=1)
        begin_day = end_day = day.isoformat()
    eff_begin = begin_day
    if not eff_begin and recent_days > 0:
        ref_day = today or datetime.date.today()
        eff_begin = (ref_day - datetime.timedelta(days=recent_days - 1)).isoformat()

    endpoint = Endpoint(terminal_data) if terminal_data is not None else None
    lab_root = _normalize_lab_root(lab_dir) if lab_dir is not None else None

    audit_report = None
    if not skip_audit:
        try:
            if warehouse_dir is not None:
                store = audit.LocalWarehouse(warehouse_dir, provider=provider)
            else:
                store = Dataset(lab_root, history=endpoint)
            audit_report = audit.audit(
                store,
                version_id=version_id,
                exchanges=exchanges,
                begin_day=eff_begin,
                end_day=end_day,
                volume_tol=volume_tol,
                volume_rel_tol=volume_rel_tol,
                max_price_jump=max_price_jump,
                max_minute_jump=max_minute_jump,
                oi_jump_ratio=oi_jump_ratio,
                min_oi=min_oi,
            )
        except Exception as err:
            audit_report = {"ok": False, "error": str(err)}

    pinned = version_id or (audit_report or {}).get("dataset_version", "")
    account_results = []
    for account_path, instance_id, run_id in account_list:
        account_name = account_path.name or str(account_path)
        try:
            if not pinned and endpoint:
                pinned = Dataset(lab_root, history=endpoint).current().identity
            request = ReconcileLive(run_id=run_id, dataset_version=pinned, begin_day=eff_begin, end_day=end_day,
                                    repository=str(strategy_source) if strategy_source else "")
            request.instance.id = instance_id or reconcile_live.default_instance_id(account_path)
            if statement_dir:
                request.settlement_statement = (statement_dir / (account_name + ".json")).read_bytes()
            if deposit is not None:
                request.deposit.text = str(deposit)
            rec = reconcile.isolated(
                lab_root, request, trading_account=account_path, terminal_data=terminal_data,
                price_tol=price_tol, volume_tol=reconcile_volume_tol, weight_tol=weight_tol, fill_price_tol=fill_price_tol,
            )
            account_results.append({
                "account": account_name,
                "path": str(account_path),
                **_report_entry(rec),
            })
        except FileNotFoundError as err:
            if allow_no_instance and not instance_id and "instance.pb" in str(err):
                account_results.append({
                    "account": account_name,
                    "path": str(account_path),
                    "ok": True,
                    "skipped": True,
                    "reason": "no_instance",
                })
            else:
                account_results.append({
                    "account": account_name,
                    "path": str(account_path),
                    "ok": False,
                    "error": str(err),
                })
        except Exception as err:
            account_results.append({
                "account": account_name,
                "path": str(account_path),
                "ok": False,
                "error": str(err),
            })

    for connection in connections or ():
        try:
            dataset = Dataset(lab_root, history=endpoint)
            version = dataset.version(pinned) if pinned else dataset.current()
            pinned = version.identity
            if previous_day and not _open_on(dataset, version, eff_begin):
                account_results.append({"account": connection, "ok": True, "skipped": True,
                                        "reason": f"{eff_begin} 休市", "dataset_version": pinned})
                continue
            reader = post_close_trading.TradingReader(terminal_data, connection)
            runs = [run for run in reader.read("list_strategy_runs").runs
                    if (not eff_begin or run.last_day >= eff_begin or run.active)
                    and (not end_day or not run.first_day or run.first_day <= end_day)]
            if not runs:
                raise ValueError("指定日期没有策略运行记录")
            packages = reader.read("get_strategies").packages
            for run in runs:
                try:
                    report = post_close_trading.read_instance(
                        reader, lab_root, run.id, packages, terminal_data=terminal_data,
                        dataset_version=pinned, deposit=deposit, statement_dir=statement_dir,
                        begin_day=eff_begin, end_day=end_day, price_tol=price_tol,
                        volume_tol=reconcile_volume_tol, weight_tol=weight_tol, fill_price_tol=fill_price_tol,
                    )
                    entry = _report_entry(report)
                    if previous_day and not report["summary"]["account"]["days"]:
                        entry.update(ok=False, error="没有已核对的可执行交易日")
                    account_results.append({"account": connection, **entry})
                except Exception as err:
                    account_results.append({"account": connection, "instance_id": run.id,
                                            "dataset_version": pinned, "ok": False, "error": str(err)})
        except Exception as err:
            account_results.append({"account": connection, "dataset_version": pinned,
                                    "ok": False, "error": str(err)})

    overall_ok = (audit_report is None or bool(audit_report["ok"])) and all(
        item["ok"] for item in account_results
    )
    digest = _alert_digest(audit_report, account_results)
    headline, details = _build_headline_and_details(audit_report, account_results)

    webhook_info = {"status": "disabled"}
    if webhook_url:
        validated_url = validate_webhook_url(webhook_url)
        should_send = always_notify or not overall_ok
        if overall_ok:
            _write_state_digest(state_file, "")
        if should_send:
            prev_digest = _read_state_digest(state_file)
            if not overall_ok and not always_notify and prev_digest == digest:
                webhook_info = {"status": "deduplicated", "digest": digest}
            else:
                kind = "post_close_ok" if overall_ok else "post_close_alert"
                account_label = (
                    ",".join(item["account"] for item in account_results)
                    if account_results else "warehouse"
                )
                payload = {
                    "service": "asterion-post-close",
                    "account": account_label,
                    "kind": kind,
                    "time_ms": int(time.time() * 1000),
                    "text": f"[Asterion {account_label}] {kind}: {headline}",
                    "details": details,
                }
                try:
                    http_status = send_webhook(
                        validated_url, payload, retry_delays=webhook_retry_delays
                    )
                    webhook_info = {"status": "sent", "http_status": http_status, "kind": kind}
                    if not overall_ok:
                        _write_state_digest(state_file, digest)
                except Exception as err:
                    webhook_info = {"status": "failed", "error": str(err), "kind": kind}
        else:
            webhook_info = {"status": "skipped_ok"}
    elif overall_ok:
        _write_state_digest(state_file, "")

    return {
        "ok": overall_ok,
        "time_ms": int(time.time() * 1000),
        "begin_day": eff_begin,
        "end_day": end_day,
        "dataset_version": pinned,
        "headline": headline,
        "alert_digest": digest,
        "audit": audit_report,
        "accounts": account_results,
        "webhook": webhook_info,
    }


def format_report(report: dict) -> str:
    lines = [
        f"盘后自动巡检: {'通过' if report['ok'] else '发现异常'}",
        f"  摘要: {report['headline']}",
    ]
    if report["begin_day"] or report["end_day"]:
        lines.append(f"  区间: {report['begin_day'] or '最早'} ~ {report['end_day'] or '最新'}")
    if report["audit"] is not None:
        lines.append("")
        if report["audit"].get("error"):
            lines.append(f"Warehouse 数据质量自检失败: {report['audit']['error']}")
        else:
            lines.append(audit.format_report(report["audit"]))
    for item in report["accounts"]:
        lines.append("")
        if item.get("skipped"):
            lines.append(f"账户 {item['account']}: 跳过 ({item.get('reason', '')})")
        elif item.get("error"):
            lines.append(f"账户 {item['account']} 对账失败: {item['error']}")
        else:
            lines.append(f"账户 {item['account']}:")
            lines.append(reconcile.format_report(item["report"]))
    wh = report["webhook"]
    if wh["status"] != "disabled":
        lines.append("")
        lines.append(f"Webhook 通知: {wh['status']}" + (f" ({wh['error']})" if wh.get("error") else ""))
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Automated post-close Warehouse audit + Trading reconciliation + Webhook alert"
    )
    parser.add_argument("--warehouse-dir", type=Path, default=None, help="Local Warehouse data directory")
    parser.add_argument("--lab-dir", type=Path, default=None, help="Lab data directory (runs/ & warehouse-cache/)")
    parser.add_argument("--statement-dir", type=Path, help="Directory of independent settlement statements by account id")
    parser.add_argument("--terminal-data", type=Path, default=None, help="Terminal data dir for remote fetch")
    parser.add_argument("--provider", default="research", help="Warehouse provider store (default: research)")
    parser.add_argument("--version", default="", help="Fixed Warehouse dataset version SHA-256")
    parser.add_argument("--exchange", action="append", default=[], help="Filter audit to exchange(s), repeatable")
    parser.add_argument("--begin-day", default="", help="Start day YYYY-MM-DD")
    parser.add_argument("--end-day", default="", help="End day YYYY-MM-DD")
    parser.add_argument("--recent-days", type=int, default=0, help="Inspect the last N calendar days if --begin-day omitted")
    parser.add_argument("--previous-day", action="store_true", help="Inspect the previous Beijing calendar day")
    parser.add_argument("--trading-connection", action="append", help="Saved Terminal Trading connection id, repeatable")
    parser.add_argument("--report-dir", type=Path, help="Keep dated inspection reports under this directory")
    parser.add_argument("--skip-audit", action="store_true", help="Skip Warehouse data quality audit")
    parser.add_argument("--volume-tol", default="0", help="Allowed absolute minute-vs-daily volume diff")
    parser.add_argument("--volume-rel-tol", default="0", help="Allowed relative minute-vs-daily volume diff")
    parser.add_argument("--max-price-jump", default="0.25", help="Daily close jump threshold")
    parser.add_argument("--max-minute-jump", default="0.15", help="Intraday minute jump threshold")
    parser.add_argument("--oi-jump-ratio", default="5", help="Daily open-interest jump ratio threshold")
    parser.add_argument("--min-oi", default="100", help="Minimum previous OI for jump checks")
    parser.add_argument(
        "--trading-account",
        action="append",
        default=[],
        help="Trading account spec <dir>[::<instance_id>[::<run_id>]], repeatable",
    )
    parser.add_argument("--strategy-source", type=Path, help="Local account strategy source when a frozen run snapshot is unavailable")
    parser.add_argument("--allow-no-instance", action="store_true", help="Skip accounts without instance.pb")
    parser.add_argument("--deposit", type=Decimal, help="Override starting equity for reconciliation")
    parser.add_argument("--price-tol", default="0", help="Allowed reconcile OHLC price delta")
    parser.add_argument("--reconcile-volume-tol", default="0", help="Allowed reconcile volume/OI delta")
    parser.add_argument("--weight-tol", default="0.000001", help="Allowed reconcile target weight delta")
    parser.add_argument("--fill-price-tol", default="0", help="Allowed reconcile fill VWAP slippage delta")
    parser.add_argument("--webhook-url", default="", help="Alert webhook URL (prefer --webhook-file or systemd credential)")
    parser.add_argument("--webhook-file", type=Path, default=None, help="File containing the alert webhook URL")
    parser.add_argument("--always-notify", action="store_true", help="Send webhook summary even when all checks pass")
    parser.add_argument("--state-file", type=Path, default=None, help="State file for deduplicating identical alerts")
    parser.add_argument("--output", type=Path, default=None, help="Write full JSON report to this path")
    args = parser.parse_args(argv)

    webhook_url = resolve_webhook_url(args.webhook_url, args.webhook_file)
    accounts = [parse_account_spec(spec) for spec in args.trading_account]
    report = run_inspection(
        warehouse_dir=args.warehouse_dir,
        lab_dir=args.lab_dir,
        terminal_data=args.terminal_data, statement_dir=args.statement_dir,
        provider=args.provider,
        version_id=args.version,
        exchanges=set(args.exchange) if args.exchange else None,
        begin_day=args.begin_day,
        end_day=args.end_day,
        recent_days=args.recent_days,
        skip_audit=args.skip_audit,
        volume_tol=Decimal(args.volume_tol),
        volume_rel_tol=Decimal(args.volume_rel_tol),
        max_price_jump=Decimal(args.max_price_jump),
        max_minute_jump=Decimal(args.max_minute_jump),
        oi_jump_ratio=Decimal(args.oi_jump_ratio),
        min_oi=Decimal(args.min_oi),
        accounts=accounts,
        connections=args.trading_connection,
        previous_day=args.previous_day,
        strategy_source=args.strategy_source,
        allow_no_instance=args.allow_no_instance,
        deposit=args.deposit,
        price_tol=Decimal(args.price_tol),
        reconcile_volume_tol=Decimal(args.reconcile_volume_tol),
        weight_tol=Decimal(args.weight_tol),
        fill_price_tol=Decimal(args.fill_price_tol),
        webhook_url=webhook_url,
        always_notify=args.always_notify,
        state_file=args.state_file,
    )
    print(format_report(report))
    outputs = [args.output] if args.output else []
    if args.report_dir:
        outputs.append(args.report_dir / f"{report['time_ms']}.json")
    for path in outputs:
        write_durably(path, (json.dumps(report, indent=2, ensure_ascii=False) + "\n").encode())
    delivery_failed = report["webhook"]["status"] == "failed"
    sys.exit(0 if (report["ok"] and not delivery_failed) else 1)


if __name__ == "__main__":
    main()
