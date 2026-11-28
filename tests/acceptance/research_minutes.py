"""Audit a short range of real minutes from one fixed Warehouse version."""
import argparse
import csv
import datetime
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
import sys


def windows(ends, minutes, timezone):
    """Consecutive period-end labels, in Beijing time."""
    ranges = []
    for end in ends:
        if ranges and end == ranges[-1][1] + minutes * 60_000:
            ranges[-1][1] = end
        else:
            ranges.append([end, end])
    return [[datetime.datetime.fromtimestamp(ms / 1000, timezone).isoformat(timespec="minutes")
             for ms in pair] for pair in ranges]


def shfe_exercise(reports, date, product, month, daily, close_interest):
    stamp = date.strftime("%Y%m%d")
    tables = {}
    for kind, table in (("future", "o_curinstrument"), ("option", "o_cursigma")):
        path = reports / kind / "dailydata" / f"kx{stamp}.dat"
        if not path.is_file():
            return None
        report = json.loads(path.read_bytes(), parse_float=Decimal)
        if str(report["report_date"]) != stamp:
            raise ValueError(f"wrong trading day in {path}")
        tables[kind] = report[table]
    code = month[2:4] + month[5:]
    futures = [r for r in tables["future"] if r["PRODUCTID"].strip() == f"{product}_f"
               and str(r["DELIVERYMONTH"]).strip() == code]
    options = [r for r in tables["option"] if r["INSTRUMENTID"].strip() == product + code]
    if len(futures) != 1 or len(options) != 1:
        return None
    future, option = futures[0], options[0]
    if (close_interest is None or not option["EXECVOLUME"]
            or future["VOLUME"] in ("", None) or future["OPENINTEREST"] in ("", None)):
        return None
    settled = Decimal(str(future["OPENINTEREST"]))
    if (Decimal(str(future["VOLUME"])), settled) != (daily["volume"], daily["open_interest"]):
        return None
    exercised = Decimal(str(option["EXECVOLUME"]))
    # Each exercise opens one futures lot. Both sides may offset their new positions at settlement.
    offset = close_interest + exercised - settled
    if not 0 < offset <= 2 * exercised:
        return None
    return dict(exercise_volume=exercised, close_open_interest=close_interest,
                settled_open_interest=settled, offset_volume=offset)


def czce_exercise(reports, date, product, month, daily, close_interest):
    stamp = date.strftime("%Y%m%d")
    code = product.upper() + month[3] + month[5:]
    option = re.compile(re.escape(code) + r"(?:MS)?[CP]\d+(?:\.\d+)?")

    def rows(kind, name, *columns):
        path = reports / kind / stamp[:4] / stamp / f"{name}.txt"
        with path.open(encoding="utf-8-sig", newline="") as stream:
            if not stream.readline().rstrip().endswith(f"({date})"):
                raise ValueError(f"wrong trading day in {path}")
            table = csv.reader(stream, delimiter="|")
            header = [s.strip() for s in next(table)]
            indices = [header.index(c) for c in ("合约代码", *columns)]
            return [tuple(row[i].strip().replace(",", "") for i in indices)
                    for row in table if row and row != ["无交易记录！"]]

    try:
        futures = rows("Future", "FutureDataDaily", "成交量(手)", "持仓量")
        efp = rows("Future", "FutureDataTrdtrades", "合约数量（单边计算）")
        options = rows("Option", "OptionDataDaily", "行权量")
    except FileNotFoundError:
        return None
    if close_interest is None or any(k == code and Decimal(v) for k, v in efp):
        return None
    future = [(Decimal(v), Decimal(oi)) for k, v, oi in futures if k == code]
    if future != [(daily["volume"], daily["open_interest"])]:
        return None
    exercised = sum(Decimal(v) for k, v in options if option.fullmatch(k))
    settled = daily["open_interest"]
    offset = close_interest + exercised - settled
    if not exercised or not 0 <= offset <= 2 * exercised:
        return None
    return dict(exercise_volume=exercised, close_open_interest=close_interest,
                settled_open_interest=settled, offset_volume=offset)


def main(argv=None):
    root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", type=Path, default=root / "build/Debug")
    parser.add_argument("--lab-directory", type=Path, required=True)
    parser.add_argument("--terminal-data", type=Path, help="Terminal data directory for uncached versions")
    parser.add_argument("--shfe-reports", type=Path, help="SHFE tradedata directory with futures and options reports")
    parser.add_argument("--czce-reports", type=Path, help="CZCE DFSStaticFiles directory with futures, options and EFP reports")
    parser.add_argument("--version", required=True)
    parser.add_argument("--contract", required=True)
    parser.add_argument("--first-day", type=datetime.date.fromisoformat, required=True)
    parser.add_argument("--last-day", type=datetime.date.fromisoformat, required=True)
    parser.add_argument("--minutes", type=int, default=5)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args(argv)
    if "asterion_lab" not in sys.modules:
        sys.path[:0] = [str(root / "apps/services/lab"), str(root / "apps/services/common/python"),
                        str(args.build / "generated-python"), str(args.build / "engine-python")]
    from asterion_lab import chart, data as lab_data
    from asterion_lab.version import COMMIT
    from asterion_lab.warehouse import write_durably
    from asterion_lab.warehouse_client import Dataset, Endpoint

    parts = args.contract.split("/")
    if args.last_day < args.first_day or args.minutes not in chart.MINUTES or len(parts) != 3 or not all(parts):
        parser.error("select a valid EXCHANGE/product/YYYY-MM contract, ordered date range and supported minute period")
    exchange, product, month = parts
    endpoint = Endpoint(args.terminal_data) if args.terminal_data else None
    report = dict(analysis_commit=COMMIT, dataset_version=args.version, contract=args.contract, period_minutes=args.minutes,
                  first_day=args.first_day.isoformat(), last_day=args.last_day.isoformat(), days=[])
    with Dataset(args.lab_directory, history=endpoint) as dataset:
        data = lab_data.Data(dataset, report["first_day"], report["last_day"], version=args.version)
        calendar = data.calendar(exchange)
        life = data.contract_life(exchange, args.contract)
        report["listed_life"] = [date.isoformat() for date in life] if life else None
        daily = data.product(exchange, product).get(args.contract)
        complete, opened, volumes_match = life is not None, False, True
        for offset in range((args.last_day - args.first_day).days + 1):
            date = args.first_day + datetime.timedelta(days=offset)
            day = date.isoformat()
            row = daily.days.get(day) if daily else None
            key = f"minutes/{exchange}/{day}/{product}/{month}"
            part = data.version.manifest["partitions"].get(key)
            volume = row["volume"] if row else None
            settled = row["settlement"] is not None if row else False
            entry = dict(day=day, calendar_open=calendar.get(day), daily_row=row is not None,
                         daily_settled=settled,
                         daily_volume=str(volume) if volume is not None else None, minute_partition=None)
            report["days"].append(entry)
            in_life = not life or life[0] <= date <= life[1]
            if in_life and calendar.get(day):
                opened = True
            else:
                if (in_life and calendar.get(day) is None) or row or part:
                    complete = False
                if row is None and not part:
                    continue
            rows = list(data.minute_rows(args.contract, day, day))
            if part:
                with (dataset.root / part["file"]).open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                if digest != part["sha256"] or len(rows) != part["rows"]:
                    raise ValueError(f"{key} differs from its pinned manifest")
                entry["minute_partition"] = dict(key=key, sha256=digest, rows=len(rows))
            if volume == 0 and settled and not rows:
                entry["zero_volume_day"] = True
                continue
            listed = life[0] if life else None
            bars, coverage = chart.minute_coverage(day, rows, args.minutes, args.contract, calendar, listed)
            raw = coverage
            if args.minutes != 1:
                _, raw = chart.minute_coverage(day, rows, 1, args.contract, calendar, listed)
            volumes = [r[7] for r in rows]
            observed_volume = sum(volumes) if volumes and None not in volumes else None
            difference = observed_volume - volume if observed_volume is not None and volume is not None else None
            entry.update(complete_priced_bars=sum(not bar["partial"] for bar in bars),
                         recorded_volume=str(observed_volume) if observed_volume is not None else None,
                         volume_difference=str(difference) if difference is not None else None,
                         missing_minute_ends=windows(raw["missing"], 1, chart.BEIJING),
                         source_partial_minutes=sum(bool(r[2]) for r in rows),
                         zero_volume_minutes=coverage["zero_volume_minutes"], unchecked_session=coverage["unchecked"],
                         partial_periods=len(coverage["partial"]), missing_periods=len(coverage["missing"]),
                         partial_ends=windows(coverage["partial"], args.minutes, chart.BEIJING),
                         missing_ends=windows(coverage["missing"], args.minutes, chart.BEIJING))
            covered = bool(rows) and settled and not (coverage["unchecked"] or coverage["partial"] or coverage["missing"])
            unexplained = difference
            if covered and difference is not None and difference < 0:
                exercise = None
                if exchange == "SHFE" and args.shfe_reports:
                    exercise = shfe_exercise(args.shfe_reports, date, product, month, row, rows[-1][8])
                elif exchange == "CZCE" and args.czce_reports:
                    exercise = czce_exercise(args.czce_reports, date, product, month, row, rows[-1][8])
                if exercise:
                    entry[f"{exchange.lower()}_exercise"] = {k: str(v) for k, v in exercise.items()}
                    unexplained += exercise["offset_volume"]
                    if exchange == "CZCE":
                        unexplained += exercise["exercise_volume"]
            entry["unexplained_volume_difference"] = str(unexplained) if unexplained is not None else None
            if unexplained != 0:
                volumes_match = False
            if not covered:
                complete = False
    report["minute_coverage_complete"] = complete and opened
    report["passed"] = report["minute_coverage_complete"] and volumes_match
    write_durably(args.report, (json.dumps(report, indent=2, ensure_ascii=False) + "\n").encode())
    print(f"{args.report}: {'passed' if report['passed'] else 'incomplete'}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
