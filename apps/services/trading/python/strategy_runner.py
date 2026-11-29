"""Trading-owned strategy child. Loads one immutable package and instance.

The private socket is its lifetime: Trading's exit closes it, including SIGKILL.
There is deliberately no historical loader or order interface. Only complete
bars observed by this Trading instance enter its initially empty context.
"""
import importlib
import json
import math
import os
from pathlib import Path
import socket
import struct
import sys
import traceback
import datetime

# Bind lifetime before importing strategy code, including a hung constructor.
if sys.platform == 'linux':
    import ctypes
    import resource
    import signal
    if ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
        raise OSError('cannot bind strategy lifetime to Trading')
    if os.getppid() != int(sys.argv[3]):
        sys.exit(1)
    # Hard limits apply before NumPy or any package code is imported. No
    # lifetime CPU limit: a healthy strategy may run for months; Trading owns
    # the 10 s load and 2 s per-input deadlines instead.
    memory_limit_mb = int(sys.argv[4]) if len(sys.argv) > 4 else 2048
    if not 512 <= memory_limit_mb <= 65536:
        raise ValueError(f'strategy memory limit out of range (512-65536 MiB): {memory_limit_mb}')
    for kind, limit in ((resource.RLIMIT_AS, memory_limit_mb * 1024 ** 2),
                        (resource.RLIMIT_NOFILE, 64),
                        (resource.RLIMIT_FSIZE, 16 * 1024 ** 2),
                        (resource.RLIMIT_CORE, 0), (resource.RLIMIT_NPROC, 0)):
        _, inherited = resource.getrlimit(kind)
        if inherited != resource.RLIM_INFINITY:
            limit = min(limit, inherited)
        resource.setrlimit(kind, (limit, limit))
    try:
        # Prefer terminating the strategy child before the Trading parent if cgroup MemoryMax triggers OOM.
        current_oom = int(Path('/proc/self/oom_score_adj').read_text().strip())
        if current_oom < 500:
            Path('/proc/self/oom_score_adj').write_text('500')
    except OSError:
        pass
    os.nice(10)
os.environ.pop('CREDENTIALS_DIRECTORY', None)
# Numeric kernels must not create a CPU-sized thread pool in an account child.
for name in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS',
             'VECLIB_MAXIMUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ[name] = '1'

import numpy
import scipy
from asterion.common_pb2 import ErrorCode, Period
from asterion.strategy_pb2 import Decision, Request, Response
from asterion_strategy import (
    FUNDAMENTAL_FIELDS,
    TERM_STRUCTURE_FIELDS,
    Bar,
    Context,
    Strategy,
    normalize_required_fields,
    quantize_weight,
    step,
)


def receive(channel):
    def exact(size):
        value = bytearray()
        while len(value) < size:
            part = channel.recv(size - len(value))
            if not part:
                raise EOFError
            value.extend(part)
        return bytes(value)
    size, = struct.unpack('!I', exact(4))
    if not 0 < size <= 262144:
        raise ValueError('invalid strategy frame size')
    return Request.FromString(exact(size))


def reply(channel, value):
    value = value.SerializeToString()
    channel.sendall(struct.pack('!I', len(value)) + value)


def main():
    endpoint, package = sys.argv[1:3]
    os.umask(0o077)
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(endpoint)
        listener.listen(1)
        with listener.accept()[0] as channel:
            try:
                request = receive(channel)
                if request.WhichOneof('call') != 'load':
                    raise ValueError('first strategy request must load an instance')
                if (sys.version_info[:2] != (3, 12) or numpy.__version__ != '2.3.5'
                        or scipy.__version__ != '1.17.1'):
                    raise ValueError('strategy requires Python 3.12, NumPy 2.3.5 and SciPy 1.17.1')
                manifest = json.loads((Path(package) / 'strategy.json').read_text())
                module, name = manifest['entry'].split(':')
                sys.path.insert(0, package)
                cls = getattr(importlib.import_module(module), name)
                if not isinstance(cls, type) or not issubclass(cls, Strategy) or cls is Strategy:
                    raise ValueError('package entry must be a Strategy subclass')
                if cls.ready is Strategy.ready:
                    raise ValueError('a live strategy must explicitly report readiness')
                params = {}
                load = request.load
                for key, value in load.instance.params.items():
                    field = value.WhichOneof('value')
                    if field is None:
                        raise ValueError(f'missing parameter value: {key}')
                    params[key] = getattr(value, field)
                strategy = cls(**params)
                required = normalize_required_fields(strategy.required_inputs())
                has_daily_pit_warmup = (
                    load.instance.period == Period.PERIOD_DAY and load.instance.HasField('warmup')
                )
                missing_fundamentals = (
                    [] if has_daily_pit_warmup else [f for f in required if f in FUNDAMENTAL_FIELDS]
                )
                if missing_fundamentals:
                    raise ValueError(
                        'strategy requires live fundamental fields not provided by Trading: '
                        + ', '.join(missing_fundamentals)
                    )
                if load.instance.instruments:
                    missing_term = [f for f in required if f in TERM_STRUCTURE_FIELDS]
                    if missing_term:
                        raise ValueError(
                            'strategy requires dominant-series fields not available on fixed contracts: '
                            + ', '.join(missing_term)
                        )
                # The strategy names contracts as a backtest does; the counter's instruments stay here.
                fixed_count = len(load.instance.instruments)
                active_instruments = dict(zip(load.symbols[:fixed_count], load.instance.instruments))
                instrument_map = {
                    f'{i.exchange}/{i.symbol}': (s, s, i)
                    for s, i in active_instruments.items()
                }
                for idx, series in enumerate(load.instance.series):
                    sym = load.symbols[fixed_count + idx]
                    active_instruments[sym] = series.contracts[0].instrument
                    for entry in series.contracts:
                        inst = entry.instrument
                        instrument_map[f'{inst.exchange}/{inst.symbol}'] = (
                            sym, f'{sym}/{entry.delivery_month}', inst)
                context = Context(
                    list(load.symbols),
                    max_history=getattr(strategy, 'history_limit', None),
                )
                reply(channel, Response(load={}))
                sequence = 0
                while True:
                    request = receive(channel)
                    operation = request.WhichOneof('call')
                    if operation == 'stop':
                        break
                    if operation != 'bars' or request.bars.sequence != sequence + 1:
                        raise ValueError('strategy inputs must arrive once in sequence')
                    bars = []
                    for row in request.bars.bars:
                        symbol, contract, inst = instrument_map[
                            f'{row.instrument.exchange}/{row.instrument.symbol}']
                        active_instruments[symbol] = inst
                        if row.HasField('roll_ratio') and row.roll_ratio.text:
                            context.rolls[contract] = float(row.roll_ratio.text)
                        def opt_float(field):
                            if not row.HasField(field):
                                return math.nan
                            text = getattr(row, field).text
                            return float(text) if text else math.nan
                        bars.append(Bar(
                            symbol, contract,
                            datetime.datetime.fromtimestamp(
                                row.end_ms / 1000, datetime.timezone(datetime.timedelta(hours=8))),
                            float(row.open.text), float(row.high.text),
                            float(row.low.text), float(row.close.text),
                            row.volume,
                            opt_float('open_interest'),
                            opt_float('roll_yield'),
                            opt_float('far_close'),
                            opt_float('near_return'),
                            opt_float('far_return'),
                            opt_float('receipt_volume'),
                            opt_float('member_long'),
                            opt_float('member_short'),
                            opt_float('inventory_total')))
                    wanted = step(strategy, context, bars)
                    sequence = request.bars.sequence
                    decision = Decision(sequence=sequence, ready=context.ready)
                    for symbol, value in wanted.items():
                        target = decision.targets.add(instrument=active_instruments[symbol])
                        if context.mode == 'target':
                            target.lots = value
                        else:
                            quantized = quantize_weight(value)
                            text = format(quantized, 'f').rstrip('0').rstrip('.')
                            target.weight.text = '0' if text in ('', '-0') else text
                    reply(channel, Response(bars=decision))
                del strategy, context
            except EOFError:
                return
            except Exception as error:
                traceback.print_exc()
                reply(channel, Response(error=dict(code=ErrorCode.ERROR_CODE_OPERATION_FAILED,
                    message=f'{type(error).__name__}: {error}'[:4096])))


if __name__ == '__main__':
    main()
