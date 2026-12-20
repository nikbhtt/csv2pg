"""Streaming CSV loader: staging table, per-row coercion, reject report, atomic swap."""
from __future__ import annotations

import csv
import io
import time
from collections import Counter
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Iterator

import sqlalchemy as sa

from .infer import ColumnSpec, ParseError, infer_columns, is_null, parser_for, guess_dayfirst

SA_TYPES = {
    "BOOLEAN": sa.Boolean, "INTEGER": sa.Integer, "BIGINT": sa.BigInteger,
    "NUMERIC": sa.Numeric, "DATE": sa.Date, "TIMESTAMP": sa.DateTime, "TEXT": sa.Text,
}


def _from_sa(t) -> str:
    if isinstance(t, sa.Boolean):
        return "BOOLEAN"
    if isinstance(t, sa.BigInteger):
        return "BIGINT"
    if isinstance(t, sa.Integer):
        return "INTEGER"
    if isinstance(t, (sa.Numeric, sa.Float)):
        return "NUMERIC"
    if isinstance(t, sa.DateTime):
        return "TIMESTAMP"
    if isinstance(t, sa.Date):
        return "DATE"
    return "TEXT"


class LoadError(RuntimeError):
    pass


@dataclass
class Reject:
    line: int
    column: str
    value: str
    reason: str


@dataclass
class LoadResult:
    table: str
    mode: str
    method: str
    encoding: str
    delimiter: str
    rows_read: int = 0
    rows_loaded: int = 0
    rows_rejected: int = 0
    committed: bool = False
    seconds: float = 0.0
    columns: list[dict] = field(default_factory=list)
    reject_reasons: dict = field(default_factory=dict)
    rejects: list[Reject] = field(default_factory=list)

    def to_dict(self, max_rejects: int = 50) -> dict:
        d = asdict(self)
        d["rejects"] = d["rejects"][:max_rejects]
        return d


def detect_format(path: Path) -> tuple[str, str]:
    head = path.read_bytes()[:65536]
    for enc in ("utf-8-sig", "cp1252"):
        try:
            text = head.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    first = text.splitlines()[0] if text else ""
    counts = {d: first.count(d) for d in [",", ";", "\t", "|"]}
    delim = max(counts, key=counts.get) if any(counts.values()) else ","
    return enc, delim


def _rows(path: Path, encoding: str, delimiter: str) -> Iterator[tuple[int, list[str]]]:
    with path.open(newline="", encoding=encoding, errors="strict") as fh:
        reader = csv.reader(fh, delimiter=delimiter)
        for row in reader:
            if not any(c.strip() for c in row):
                continue
            yield reader.line_num, row


def load_csv(path: str | Path, url: str, table: str, *, mode: str = "create", chunk_size: int = 5000,
             sample_rows: int = 2000, max_reject_rate: float = 0.05, dayfirst: bool | None = None,
             use_copy: bool = True, schema: str | None = None) -> LoadResult:
    """Load a CSV into `table`.

    mode: create (fail if the table exists), replace (swap in the new data), append (coerce
    to the existing table's types). Rows that fail coercion are rejected with a reason; if more
    than max_reject_rate of rows are rejected nothing is changed in the target table.
    """
    if mode not in {"create", "replace", "append"}:
        raise ValueError("mode must be create, replace or append")
    path = Path(path)
    t0 = time.perf_counter()
    enc, delim = detect_format(path)
    engine = sa.create_engine(url)
    rows = _rows(path, enc, delim)
    try:
        _, headers = next(rows)
    except StopIteration:
        raise LoadError("file is empty") from None

    sample = []
    for item in rows:
        sample.append(item)
        if len(sample) >= sample_rows:
            break
    specs = infer_columns(headers, [r for _, r in sample], dayfirst)
    if dayfirst is None:
        dayfirst = guess_dayfirst([[r[i] if i < len(r) else "" for _, r in sample] for i in range(len(headers))])

    insp = sa.inspect(engine)
    exists = insp.has_table(table, schema=schema)
    if mode == "create" and exists:
        raise LoadError(f"table {table} already exists (use --mode replace or append)")
    if mode == "append":
        if not exists:
            raise LoadError(f"table {table} does not exist")
        existing = {c["name"]: _from_sa(c["type"]) for c in insp.get_columns(table, schema=schema)}
        missing = [s.name for s in specs if s.name not in existing]
        if missing:
            raise LoadError(f"columns not in {table}: {missing}")
        for s in specs:
            s.sql_type = existing[s.name]

    is_pg = engine.dialect.name == "postgresql"
    method = "copy" if (is_pg and use_copy) else "insert"
    result = LoadResult(table=table, mode=mode, method=method, encoding=enc, delimiter=delim)
    parsers = [parser_for(s.sql_type, dayfirst) for s in specs]
    null_counts = Counter()
    reasons = Counter()

    meta = sa.MetaData(schema=schema)
    staging_name = f"{table}__csv2pg_staging"
    staging = sa.Table(staging_name, meta, *[sa.Column(s.name, SA_TYPES[s.sql_type]()) for s in specs])

    def coerce(line: int, row: list[str]):
        if len(row) != len(specs):
            reasons["wrong field count"] += 1
            result.rejects.append(Reject(line, "*", delim.join(row)[:80], f"expected {len(specs)} fields, got {len(row)}"))
            return None
        out = []
        for s, fn, raw in zip(specs, parsers, row):
            if is_null(raw):
                null_counts[s.name] += 1
                out.append(None)
                continue
            try:
                out.append(fn(raw))
            except ParseError as exc:
                reasons[f"{s.name}: {exc}"] += 1
                result.rejects.append(Reject(line, s.name, raw[:80], str(exc)))
                return None
        return out

    def chunks():
        buf = []
        for line, row in _chain(sample, rows):
            result.rows_read += 1
            vals = coerce(line, row)
            if vals is None:
                result.rows_rejected += 1
                continue
            buf.append(vals)
            if len(buf) >= chunk_size:
                yield buf
                buf = []
        if buf:
            yield buf

    with engine.begin() as conn:
        staging.drop(conn, checkfirst=True)
        staging.create(conn)
    try:
        with engine.begin() as conn:
            for buf in chunks():
                if method == "copy":
                    _copy(conn, staging, [s.name for s in specs], buf)
                else:
                    conn.execute(staging.insert(), [dict(zip([s.name for s in specs], v)) for v in buf])
                result.rows_loaded += len(buf)
        rate = result.rows_rejected / result.rows_read if result.rows_read else 0.0
        if rate > max_reject_rate:
            raise LoadError(f"{result.rows_rejected} of {result.rows_read} rows rejected "
                            f"({rate:.1%} > {max_reject_rate:.1%}); target table left unchanged")
        _swap(engine, meta, staging, table, specs, mode, schema)
        result.committed = True
    except Exception as exc:
        result.rows_loaded = 0
        exc.result = result          # lets callers write the reject report even on failure
        raise
    finally:
        with engine.begin() as conn:
            staging.drop(conn, checkfirst=True)
        result.seconds = round(time.perf_counter() - t0, 3)
        result.reject_reasons = dict(reasons.most_common())
        result.columns = [{**asdict(s), "nulls": null_counts[s.name]} for s in specs]
        engine.dispose()
    return result


def _chain(first, rest):
    yield from first
    yield from rest


def _copy(conn, table: sa.Table, cols: list[str], rows: list[list]) -> None:
    q = conn.dialect.identifier_preparer
    target = q.format_table(table)
    collist = ", ".join(q.quote(c) for c in cols)
    cur = conn.connection.driver_connection.cursor()
    with cur.copy(f"COPY {target} ({collist}) FROM STDIN") as cp:
        for r in rows:
            cp.write_row(r)


def _swap(engine, meta, staging: sa.Table, table: str, specs: list[ColumnSpec], mode: str, schema):
    q = engine.dialect.identifier_preparer
    cols = ", ".join(q.quote(s.name) for s in specs)
    tgt = (q.quote_schema(schema) + "." if schema else "") + q.quote(table)
    stg = q.format_table(staging)
    with engine.begin() as conn:
        if mode == "replace":
            conn.execute(sa.text(f"DROP TABLE IF EXISTS {tgt}"))
        if mode in {"create", "replace"}:
            target = sa.Table(table, sa.MetaData(schema=schema),
                              *[sa.Column(s.name, SA_TYPES[s.sql_type]()) for s in specs])
            target.create(conn)
        conn.execute(sa.text(f"INSERT INTO {tgt} ({cols}) SELECT {cols} FROM {stg}"))


def rejects_csv(result: LoadResult) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["line", "column", "value", "reason"])
    for r in result.rejects:
        w.writerow([r.line, r.column, r.value, r.reason])
    return buf.getvalue()
