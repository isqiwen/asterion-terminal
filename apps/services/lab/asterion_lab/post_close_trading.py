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
                             "get_strategy_run", "get_recorded_bars", "get_day", "get_order_receipts"):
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
                  deposit=None, statement_dir=None, **tolerances):
    request = lab_pb2.ReconcileLive(dataset_version=dataset_version, begin_day=begin_day, end_day=end_day)
    request.instance.id = instance_id
    if statement_dir:
        request.settlement_statement = (statement_dir / (reader.origin["instance"] + ".json")).read_bytes()
    if deposit is not None:
        request.deposit.text = str(deposit)
    collect_instance(reader, request, packages)
    return reconcile.isolated(lab_dir, request, terminal_data=terminal_data, **tolerances)


def collect_instance(reader, request, packages):
    request.account_id = reader.origin["instance"]
    instance_id = request.instance.id
    sequence = 0
    while True:
        page = reader.read("get_strategy_run", id=instance_id, after_sequence=sequence, limit=500, omit_events=True)
        if not sequence:
            instance = page.configuration
            if not instance.id or (instance_id and instance.id != instance_id):
                raise ValueError(f"missing Trading configuration for {instance_id}")
            instance_id = instance.id
            request.instance.CopyFrom(instance)
            if page.HasField("opening_account"):
                request.opening_account.CopyFrom(page.opening_account)
            through = page.last_sequence
        for step in page.steps:
            if step.input.sequence <= sequence or not step.input.bars:
                raise ValueError(f"invalid Trading strategy step after {sequence}")
            if step.input.sequence > through:
                break
            sequence = step.input.sequence
            request.steps.add(sequence=sequence, input=step.input,
                              decision=step.decision if step.HasField("decision") else None)
        if sequence >= through:
            break
        if not page.steps:
            raise ValueError(f"incomplete Trading strategy run after {sequence}")
    if not request.steps:
        raise ValueError(f"strategy instance {instance_id} recorded no steps")
    published = next((p.research for p in packages if p.name == instance.package_name
                      and p.version == instance.package_version), None)
    if published:
        request.publication.CopyFrom(published)
    if not request.run_id and published:
        request.run_id = published.run_id
    if request.run_id:
        request.ClearField("repository")
    if not request.run_id and not request.repository:
        raise ValueError(f"no frozen research run for {instance.package_name}@{instance.package_version}")

    begin, end = request.begin_day, request.end_day
    bars = [bar for step in request.steps for bar in step.input.bars
            if (not begin or bar.trading_day >= begin) and (not end or bar.trading_day <= end)]
    steps = [(s.sequence, s.input, s.decision) for s in request.steps]
    first_ms, last_ms = reconcile.recording_bounds(steps, begin, end)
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
    first_day = begin or request.steps[0].input.bars[0].trading_day
    last_day = end or request.steps[-1].input.bars[0].trading_day
    offset = 0
    while True:
        page = reader.read("get_order_receipts", account_id=request.account_id, strategy_instance=instance_id,
                           oldest_first=True, offset=offset, limit=200)
        if not offset:
            total = page.total
        for order in page.receipts[:total - offset]:
            if first_day <= order.trading_day <= last_day:
                request.strategy_orders.append(order)
        offset += len(page.receipts)
        if offset >= total:
            break
        if not page.receipts:
            raise ValueError(f"incomplete Trading order page for {instance_id} at {offset}")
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
        read_fills = day >= first_day or (day == first_live and not request.HasField("opening_account"))
        while True:
            page = reader.read("get_day", trading_day=day, oldest_first=True, settled_only=True, offset=offset,
                               limit=200 if read_fills else 1)
            if offset == 0 and (close := _day_close(page, day)):
                request.day_accounts.append(close)
            if not read_fills:
                break
            if offset == 0:
                total = page.total
            for trade in page.trades[:total - offset]:
                if not trade.HasField("strategy_instance"):
                    raise ValueError(f"Trading has no strategy attribution for fill {trade.id}")
                key = (trade.trading_day, trade.instrument.exchange, trade.id, trade.side)
                if key in seen:
                    continue
                seen.add(key)
                request.live_fills.append(trade)
            offset += len(page.trades)
            if offset >= total:
                break
            if not page.trades:
                raise ValueError(f"incomplete Trading fill page for {day} at {offset}")
