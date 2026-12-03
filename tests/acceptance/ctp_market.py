"""Verify live Market quotes, minute bars and client isolation during an active session."""
import argparse
from contextlib import ExitStack, contextmanager
from datetime import date
from decimal import Decimal
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time


@contextmanager
def terminal(args):
    with tempfile.TemporaryDirectory(prefix="asterion-market-acceptance-") as root:
        tls = Path(root) / "terminal/data/tls"
        tls.mkdir(parents=True, mode=0o700)
        for name in ("client.crt", "client.key"):
            shutil.copy2(args.client_identity / name, tls / name)
        (tls / "client.key").chmod(0o600)
        bridge = subprocess.Popen(
            [args.build / "asterion_terminal_dev_bridge"],
            env=dict(os.environ, ASTERION_ROOT=root, ASTERION_TEST_NODE_ISOLATED="1"),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )

        def call(method, params=None):
            request = {"id": 1, "request": {"version": 1, "method": method, "params": params or {}}}
            bridge.stdin.write(json.dumps(request) + "\n")
            bridge.stdin.flush()
            response = json.loads(bridge.stdout.readline())["reply"]
            if "error" in response:
                raise RuntimeError(response["error"]["message"])
            return response["result"]

        try:
            call("market.endpoint.save", {"host": args.host, "port": args.port, "fingerprint": args.fingerprint})
            call("market.open")
            yield call
        finally:
            bridge.stdin.close()
            try:
                bridge.wait(timeout=15)
            except subprocess.TimeoutExpired:
                bridge.kill()
                bridge.wait()
                raise RuntimeError("Terminal did not exit")


def rpc(call, method, body=None):
    return call("market.call", {"request": {method: body or {}}})["market"][method]


def quotes(board, wanted, day):
    for row in board.get("rows", []):
        inst = row["instrument"]
        symbol = f"{inst['exchange']}:{inst['symbol']}"
        quote = row.get("quote", {})
        if (symbol in wanted and quote.get("tradingDay") == day and "last" in quote
                and "exchangeMs" in quote and "receivedMs" in quote):
            yield symbol, (int(quote["exchangeMs"]), quote["last"]["text"])


def wait_updates(clients, wanted, day, deadline, observations, check_minutes=False, uninterrupted=None):
    # Read the current board after the client action. Buffered updates may precede that action.
    baselines = [dict(quotes(rpc(client, "getBoard"), wanted, day)) for client in clients]
    latest = [{} for _ in clients]
    minute_bars = {}
    inspected_minute = {}
    while time.monotonic() < deadline:
        for client, baseline, updates in zip(clients, baselines, latest):
            watch = client("market.watch", {"restart": False})["market_watch"]
            if client is uninterrupted and not watch["online"]:
                raise RuntimeError("second client went offline")
            if watch.get("error"):
                raise RuntimeError(watch["error"])
            for frame in watch["frames"]:
                if client is uninterrupted and "full" in frame:
                    raise RuntimeError("second client restarted its stream")
                for symbol, observation in quotes(frame.get("changed", frame.get("full", {})), wanted, day):
                    previous = baseline.setdefault(symbol, observation)
                    if "changed" in frame and observation[0] > previous[0]:
                        updates[symbol] = observation
                        observations[symbol][observation[0]] = observation[1]
        if all(wanted <= updates.keys() for updates in latest):
            progress = [
                {symbol: {"fromMs": baseline[symbol][0], "toMs": updates[symbol][0]}
                 for symbol in sorted(wanted)}
                for baseline, updates in zip(baselines, latest)
            ]
            if not check_minutes:
                return {"clients": progress}
            for symbol in wanted - minute_bars.keys():
                current_minute = latest[0][symbol][0] // 60_000
                if current_minute == inspected_minute.get(symbol):
                    continue
                inspected_minute[symbol] = current_minute
                exchange, instrument = symbol.split(":")
                minutes = rpc(clients[0], "getMinutes", {"exchange": exchange, "symbol": instrument})
                if minutes.get("tradingDay") != day:
                    continue
                bars = minutes.get("bars", [])
                if len(bars) < 2:
                    continue
                # Match a price observed by the stream to a completed, fully observed minute.
                starts = {int(bar["startMs"]): bar for bar in bars[:-1] if not bar.get("partial")}
                for stamp, price in observations[symbol].items():
                    start = stamp - stamp % 60_000
                    if stamp >= int(bars[-1]["startMs"]) or start not in starts:
                        continue
                    bar = starts[start]
                    if not Decimal(bar["low"]["text"]) <= Decimal(price) <= Decimal(bar["high"]["text"]):
                        raise RuntimeError(f"{symbol} quote outside minute range at {start}")
                    minute_bars[symbol] = {"startMs": start, "nextStartMs": int(bars[-1]["startMs"]),
                                           "quoteMs": stamp, "last": price, "bar": bar}
                    break
            if wanted <= minute_bars.keys():
                return {"clients": progress, "minutes": minute_bars}
        time.sleep(.15)
    missing = [sorted(wanted - updates.keys()) for updates in latest]
    initial = [{symbol: captured[0] for symbol, captured in baseline.items()} for baseline in baselines]
    raise RuntimeError(f"no advancing quotes or completed minute for {day}: initial source times {initial}, missing quotes {missing}, "
                       f"missing minutes {sorted(wanted - minute_bars.keys()) if check_minutes else []}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", type=Path, default=Path(__file__).parents[2] / "build/Debug")
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, default=7451)
    parser.add_argument("--fingerprint", required=True)
    parser.add_argument("--client-identity", type=Path, required=True)
    parser.add_argument("--instrument", action="append", required=True, help="Active VENUE:SYMBOL")
    parser.add_argument("--trading-day", type=date.fromisoformat, required=True, help="Expected exchange trading day (YYYY-MM-DD)")
    parser.add_argument("--timeout", type=float, default=180, help="Seconds for all observations")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    day, wanted = args.trading_day.isoformat(), set(args.instrument)
    if any(len(symbol.split(":")) != 2 or not all(symbol.split(":")) for symbol in wanted):
        parser.error("instruments must be VENUE:SYMBOL")
    report = {"instruments": sorted(wanted), "trading_day": day, "passed": False, "steps": []}
    observations = {symbol: {} for symbol in wanted}

    def record(name, detail):
        report["steps"].append({"step": name, "ok": True, "detail": detail})
        print("ok:", name, flush=True)

    try:
        with ExitStack() as stack:
            first = stack.enter_context(terminal(args))
            second = stack.enter_context(terminal(args))
            deadline = time.monotonic() + args.timeout
            status = rpc(first, "getStatus")
            report["market_at_open"] = {
                "feed_state": status["feed"]["state"],
                "catalog_trading_day": status["catalog"].get("tradingDay"),
                "subscribed": status.get("subscribed", 0),
            }
            record("both clients receive advancing quotes", wait_updates([first, second], wanted, day, deadline, observations))
            first("market.close")
            if first("market.watch", {"restart": False})["market_watch"] is not None:
                raise RuntimeError("first client still has a Market stream")
            record("second client receives quotes while first is disconnected", wait_updates([second], wanted, day, deadline, observations, uninterrupted=second))
            first("market.open")
            if rpc(first, "getStatus")["startedMs"] != status["startedMs"]:
                raise RuntimeError("Market service restarted during observation")
            record("both clients receive updates after reconnect and minute bars advance",
                   wait_updates([first, second], wanted, day, deadline, observations, check_minutes=True, uninterrupted=second))
        report["passed"] = True
    except Exception as error:
        report["steps"].append({"step": "live observation", "ok": False, "detail": str(error)})
        print("FAIL:", error)
    if args.report:
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
