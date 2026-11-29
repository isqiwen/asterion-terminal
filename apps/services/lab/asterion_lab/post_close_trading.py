"""Read a paired Trading account's recorded inputs for unattended reconciliation."""
import json
import re

from asterion import lab_pb2, trading_pb2
from asterion_lab import reconcile, tls_read
from asterion_lab.version import TRADING_PROTOCOL


class TradingReader:
    def __init__(self, terminal_data, connection):
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", connection):
            raise ValueError(f"invalid Trading connection id: {connection}")
        path = terminal_data / "trading-connections" / f"{connection}.json"
        self.origin = json.loads(path.read_text())
        if self.origin["id"] != connection:
            raise ValueError(f"Trading connection id differs: {path}")
        self.origin.update(certificate_file=terminal_data / "tls/client.crt",
                           private_key_file=terminal_data / "tls/client.key")
        if self.read("get_health").protocol != TRADING_PROTOCOL:
            raise ValueError("Trading protocol differs from the inspection runtime")
        if self.read("get_account").id != self.origin["instance"]:
            raise ValueError(f"Trading account differs from the paired instance in {path}")

    def read(self, operation, **kwargs):
        if operation not in ("get_health", "get_account", "list_strategy_runs", "get_strategies",
                             "get_strategy_run", "get_recorded_bars", "get_day"):
            raise ValueError("post-close inspection only reads Trading records")
        request = trading_pb2.Request(id=1)
        call = getattr(request, operation)
        call.CopyFrom(type(call)(**kwargs))
        with tls_read.connect(self.origin, "Trading") as stream:
            raw = tls_read.read_frame(stream, request.SerializeToString(), 8 * 1024 * 1024, "Trading")
        response = trading_pb2.Response.FromString(raw)
        if response.id != request.id:
            raise ValueError("Trading response identity mismatch")
        result = response.WhichOneof("result")
        if result == "error":
            raise ValueError(response.error.message)
        if result != operation:
            raise ValueError(f"Trading returned {result} for {operation}")
        return getattr(response, operation)


def _day_close(page, day):
    close = page.close
    if not (close.funds.balance.text or close.funds.pre_balance.text):
        return None
    if close.trading_day != day:
        raise ValueError(f"Trading returned another day's closing record for {day}")
    fields = ("pre_balance", "balance", "commission", "close_profit", "position_profit", "margin", "deposit", "withdraw")
    account = lab_pb2.ReconcileDayAccount(trading_day=day, **{
        name: getattr(close.funds, name) for name in fields if close.funds.HasField(name)
    })
    for pos in close.positions:
        account.positions.add(trading_day=day, instrument=pos.instrument, side=pos.side,
                              today_lots=pos.today_lots, yesterday_lots=pos.yesterday_lots, cost=pos.cost)
    return account


def read_instance(reader, lab_dir, instance_id, packages, *, terminal_data, dataset_version, begin_day, end_day,
                  deposit=None, **tolerances):
    steps = []
    sequence = 0
    while True:
        page = reader.read("get_strategy_run", id=instance_id, after_sequence=sequence, limit=500)
        if not steps:
            instance = page.configuration
            if instance.id != instance_id:
                raise ValueError(f"missing Trading configuration for {instance_id}")
        for step in page.steps:
            if step.input.sequence <= sequence or not step.input.bars:
                raise ValueError(f"invalid Trading strategy step after {sequence}")
            sequence = step.input.sequence
            steps.append((sequence, step.input, step.decision if step.HasField("decision") else None))
        if len(page.steps) < 500:
            break
    published = next((p.research for p in packages if p.name == instance.package_name
                      and p.version == instance.package_version), None)
    if not published or not published.run_id:
        raise ValueError(f"no frozen research run for {instance.package_name}@{instance.package_version}")

    request = lab_pb2.ReconcileLive(instance=instance, run_id=published.run_id, dataset_version=dataset_version,
                                   begin_day=begin_day, end_day=end_day)
    if deposit is not None:
        request.deposit.text = str(deposit)
    for sequence, batch, decision in steps:
        request.steps.add(sequence=sequence, input=batch, decision=decision)
    begin, end = begin_day, end_day
    bars = [bar for _, batch, _ in steps for bar in batch.bars
            if (not begin or bar.trading_day >= begin) and (not end or bar.trading_day <= end)]
    if not bars:
        raise ValueError(f"strategy instance {instance_id} has no recorded bars in the inspection window")
    first_ms, last_ms = min(b.end_ms for b in bars), max(b.end_ms for b in bars)
    instruments = {(i.exchange, i.symbol): i for i in instance.instruments}
    instruments.update(((c.instrument.exchange, c.instrument.symbol), c.instrument)
                       for series in instance.series for c in series.contracts)
    for instrument in instruments.values():
        cursor = first_ms - 1
        while cursor < last_ms:
            page = reader.read("get_recorded_bars", period=instance.period, instrument=instrument,
                               after_end_ms=cursor, limit=500)
            for bar in page.bars:
                if bar.end_ms <= cursor:
                    raise ValueError(f"invalid Trading bar after {cursor}")
                cursor = bar.end_ms
                if cursor <= last_ms:
                    request.recorded_bars.append(bar)
            if len(page.bars) < 500:
                break

    days = {b.trading_day for b in bars}
    journal_days = sorted(reader.read("get_day", limit=1, settled_only=True).trading_days)
    first_day, last_day = begin or min(days), end or max(days)
    days.update(d for d in journal_days if first_day <= d <= last_day)
    warmup = reconcile._warmup_steps(instance, steps)
    first_live = next((batch.bars[0].trading_day for seq, batch, _ in steps if seq > warmup), None)
    seen = set()
    if first_live and first_live <= last_day:
        days.add(first_live)
        days.update(d for d in journal_days if first_live <= d < first_day)
        for day in reversed(journal_days):
            if day >= first_live:
                continue
            prior = reader.read("get_day", trading_day=day, limit=1, settled_only=True)
            if close := _day_close(prior, day):
                request.day_accounts.append(close)
                break
    for day in sorted(days):
        offset = 0
        read_fills = day >= first_day
        while True:
            page = reader.read("get_day", trading_day=day, oldest_first=True, settled_only=True, offset=offset,
                               limit=200 if read_fills else 1)
            if offset == 0 and (close := _day_close(page, day)):
                request.day_accounts.append(close)
            if not read_fills:
                break
            for trade in page.trades:
                if (trade.instrument.exchange, trade.instrument.symbol) not in instruments:
                    continue
                if not trade.HasField("strategy_instance"):
                    raise ValueError(f"Trading has no strategy attribution for fill {trade.id}")
                key = (trade.trading_day, trade.instrument.exchange, trade.id, trade.side)
                if trade.strategy_instance != instance_id or key in seen:
                    continue
                seen.add(key)
                request.live_fills.add(trading_day=trade.trading_day, instrument=trade.instrument,
                                       side=trade.side, offset=trade.offset, lots=trade.lots, price=trade.price)
            offset += len(page.trades)
            if offset >= page.total:
                break
            if not page.trades:
                raise ValueError(f"incomplete Trading fill page for {day} at {offset}")
    return reconcile.isolated(lab_dir, request, terminal_data=terminal_data, **tolerances)
