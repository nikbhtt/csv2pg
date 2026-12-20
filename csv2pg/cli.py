"""csv2pg command line: `infer` prints the table definition, `load` loads and reports."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.schema import CreateTable

from .infer import infer_columns
from .loader import SA_TYPES, LoadError, _rows, detect_format, load_csv, rejects_csv


def cmd_infer(args) -> int:
    path = Path(args.csv)
    enc, delim = detect_format(path)
    it = _rows(path, enc, delim)
    _, headers = next(it)
    sample = [r for _, r in zip(range(args.sample), it)]
    specs = infer_columns(headers, [r for _, r in sample])
    table = sa.Table(args.table or path.stem, sa.MetaData(),
                     *[sa.Column(s.name, SA_TYPES[s.sql_type]()) for s in specs])
    from sqlalchemy.dialects import postgresql
    print(f"-- {path.name}: encoding {enc}, delimiter {delim!r}, {len(sample)} sample rows")
    for s in specs:
        renamed = f" (from {s.source!r})" if s.source != s.name else ""
        print(f"-- {s.name}: {s.sql_type}{renamed}, e.g. {', '.join(s.examples) or 'all null'}")
    print(str(CreateTable(table).compile(dialect=postgresql.dialect())).strip() + ";")
    return 0


def cmd_load(args) -> int:
    code = 0
    try:
        res = load_csv(args.csv, args.url, args.table, mode=args.mode, chunk_size=args.chunk_size,
                       max_reject_rate=args.max_reject_rate, use_copy=not args.no_copy,
                       dayfirst={"day": True, "month": False, "auto": None}[args.date_order])
    except LoadError as exc:
        res = getattr(exc, "result", None)
        print(f"error: {exc}", file=sys.stderr)
        code = 1
        if res is None:
            return 2
    print(f"{res.table}: read {res.rows_read}, loaded {res.rows_loaded}, rejected {res.rows_rejected} "
          f"via {res.method} in {res.seconds}s" + ("" if res.committed else " (not committed)"))
    for reason, n in res.reject_reasons.items():
        print(f"  {n:>6}  {reason}")
    if args.report:
        Path(args.report).write_text(json.dumps(res.to_dict(), indent=2, default=str))
    if args.rejects:
        Path(args.rejects).write_text(rejects_csv(res))
    return code


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="csv2pg", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("infer", help="print inferred column types and CREATE TABLE")
    p.add_argument("csv")
    p.add_argument("--table")
    p.add_argument("--sample", type=int, default=2000)
    p.set_defaults(fn=cmd_infer)
    p = sub.add_parser("load", help="load a CSV into a table")
    p.add_argument("csv")
    p.add_argument("--url", required=True, help="SQLAlchemy URL, e.g. postgresql+psycopg://user@host/db")
    p.add_argument("--table", required=True)
    p.add_argument("--mode", choices=["create", "replace", "append"], default="create")
    p.add_argument("--chunk-size", type=int, default=5000)
    p.add_argument("--max-reject-rate", type=float, default=0.05)
    p.add_argument("--date-order", choices=["auto", "day", "month"], default="auto")
    p.add_argument("--no-copy", action="store_true", help="use INSERT even on PostgreSQL")
    p.add_argument("--report", help="write a JSON load report here")
    p.add_argument("--rejects", help="write rejected rows as CSV here")
    p.set_defaults(fn=cmd_load)
    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except (OSError, ValueError, StopIteration, sa.exc.SQLAlchemyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
