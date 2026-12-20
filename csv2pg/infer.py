"""Column name cleaning, value parsers and type inference.

Inference looks at a sample of rows and picks the narrowest type that every
non-null value in the sample parses as. Order: BOOLEAN, INTEGER, BIGINT,
NUMERIC, DATE, TIMESTAMP, TEXT.
"""
from __future__ import annotations

import keyword
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

NULLS = {"", "na", "n/a", "null", "none", "nan", "-", "--", "#n/a"}
TRUE = {"true", "t", "yes", "y"}
FALSE = {"false", "f", "no", "n"}
INT32 = 2**31 - 1
INT64 = 2**63 - 1

RESERVED = {"select", "from", "where", "table", "order", "group", "user", "limit", "offset",
            "desc", "asc", "primary", "default", "check", "column", "index", "end", "case", "when"}

DATE_FORMATS = {
    True: ["%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d-%b-%Y", "%d %b %Y", "%d-%b-%y"],
    False: ["%Y-%m-%d", "%m/%d/%Y", "%m-%d-%Y", "%b %d, %Y", "%d-%b-%Y", "%d %b %Y"],
}
TS_FORMATS = {
    True: ["%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M",
           "%d-%m-%Y %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%d %H:%M:%S.%f"],
    False: ["%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M",
            "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%d %H:%M:%S.%f"],
}

_NUM_STRIP = re.compile(r"^[\s₹$€£]*|\s*(?:INR|USD|EUR)?\s*$", re.I)
_INDIAN_OR_WESTERN = re.compile(r"^[+-]?\d{1,3}(?:,\d{2})*,\d{3}(?:\.\d+)?$|^[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?$")


class ParseError(ValueError):
    pass


def is_null(raw: str) -> bool:
    return raw.strip().lower() in NULLS


def clean_names(headers: list[str]) -> list[str]:
    """snake_case, ASCII only, no leading digit, no reserved words, unique."""
    out, seen = [], {}
    for i, h in enumerate(headers):
        n = re.sub(r"[^0-9a-zA-Z]+", "_", h.strip()).strip("_").lower()
        n = re.sub(r"_+", "_", n) or f"column_{i + 1}"
        if n[0].isdigit():
            n = "c_" + n
        if n in RESERVED or keyword.iskeyword(n):
            n += "_"
        base = n
        k = seen.get(base, 0)
        while n in out:
            k += 1
            n = f"{base}_{k + 1}"
        seen[base] = k
        out.append(n)
    return out


def _num_text(raw: str) -> str:
    s = _NUM_STRIP.sub("", raw.strip())
    neg = s.startswith("(") and s.endswith(")")       # accounting negatives: (1,200.00)
    if neg:
        s = s[1:-1]
    if "," in s:
        if not _INDIAN_OR_WESTERN.match(s):
            raise ParseError("misplaced thousands separator")
        s = s.replace(",", "")
    return "-" + s if neg else s


def parse_bool(raw: str) -> bool:
    v = raw.strip().lower()
    if v in TRUE:
        return True
    if v in FALSE:
        return False
    raise ParseError("not a boolean")


def parse_int(raw: str) -> int:
    s = _num_text(raw)
    if not re.fullmatch(r"[+-]?\d+", s):
        raise ParseError("not an integer")
    digits = s.lstrip("+-")
    if len(digits) > 1 and digits.startswith("0"):
        raise ParseError("leading zero (kept as text, e.g. PIN or account codes)")
    v = int(s)
    if abs(v) > INT64:
        raise ParseError("integer out of BIGINT range")
    return v


def parse_numeric(raw: str) -> Decimal:
    s = _num_text(raw)
    if not re.fullmatch(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?", s):
        raise ParseError("not a number")
    digits = s.lstrip("+-").split(".")[0]
    if len(digits) > 1 and digits.startswith("0"):
        raise ParseError("leading zero (kept as text)")
    try:
        return Decimal(s)
    except InvalidOperation as exc:  # pragma: no cover - regex already guards
        raise ParseError("not a number") from exc


def _parse_fmt(raw: str, formats: list[str], kind: str):
    s = raw.strip()
    for f in formats:
        try:
            return datetime.strptime(s, f)
        except ValueError:
            continue
    raise ParseError(f"not a {kind} in a known format")


def parse_date(raw: str, dayfirst: bool = True) -> date:
    return _parse_fmt(raw, DATE_FORMATS[dayfirst], "date").date()


def parse_timestamp(raw: str, dayfirst: bool = True) -> datetime:
    return _parse_fmt(raw, TS_FORMATS[dayfirst], "timestamp")


def parser_for(sql_type: str, dayfirst: bool = True):
    return {
        "BOOLEAN": parse_bool,
        "INTEGER": parse_int,
        "BIGINT": parse_int,
        "NUMERIC": parse_numeric,
        "DATE": lambda r: parse_date(r, dayfirst),
        "TIMESTAMP": lambda r: parse_timestamp(r, dayfirst),
        "TEXT": lambda r: r,
    }[sql_type]


@dataclass
class ColumnSpec:
    source: str
    name: str
    sql_type: str = "TEXT"
    nullable: bool = True
    max_length: int = 0
    nulls_in_sample: int = 0
    examples: list[str] = field(default_factory=list)


def _share(values: list[str], fn) -> tuple[float, bool]:
    """Share of values that parse, and whether any failed only because of a leading zero."""
    ok, leading_zero = 0, False
    for v in values:
        try:
            fn(v)
            ok += 1
        except ParseError as exc:
            leading_zero |= "leading zero" in str(exc)
    return ok / len(values), leading_zero


def infer_type(values: list[str], dayfirst: bool = True, threshold: float = 0.98) -> str:
    """Narrowest type that at least `threshold` of the non-null sample values parse as.

    A few bad values should not turn a whole amount column into TEXT: they are rejected at load
    time with a reason instead. Codes with leading zeros (0042) always keep the column as TEXT,
    because turning them into numbers silently changes the data.
    """
    vals = [v for v in values if not is_null(v)]
    if not vals:
        return "TEXT"
    int_share, lz = _share(vals, parse_int)
    if lz:
        return "TEXT"
    bool_share, _ = _share(vals, parse_bool)
    if bool_share >= threshold and bool_share > int_share:
        return "BOOLEAN"
    if int_share >= threshold:
        big = False
        for v in vals:
            try:
                big |= abs(parse_int(v)) > INT32
            except ParseError:
                pass
        return "BIGINT" if big else "INTEGER"
    num_share, lz = _share(vals, parse_numeric)
    if lz:
        return "TEXT"
    if num_share >= threshold:
        return "NUMERIC"
    if _share(vals, lambda v: parse_date(v, dayfirst))[0] >= threshold:
        return "DATE"
    if _share(vals, lambda v: parse_timestamp(v, dayfirst))[0] >= threshold:
        return "TIMESTAMP"
    return "TEXT"


def guess_dayfirst(columns: list[list[str]]) -> bool:
    """If any slash/dash date has a first part > 12 it is day-first; a second part > 12 means month-first."""
    pat = re.compile(r"^\s*(\d{1,2})[/-](\d{1,2})[/-]\d{2,4}")
    day, month = 0, 0
    for col in columns:
        for v in col:
            m = pat.match(v)
            if m:
                a, b = int(m.group(1)), int(m.group(2))
                day += a > 12
                month += b > 12
    return not (month > day)


def infer_columns(headers: list[str], rows: list[list[str]], dayfirst: bool | None = None,
                  threshold: float = 0.98) -> list[ColumnSpec]:
    cols = [[r[i] if i < len(r) else "" for r in rows] for i in range(len(headers))]
    if dayfirst is None:
        dayfirst = guess_dayfirst(cols)
    specs = []
    for h, n, values in zip(headers, clean_names(headers), cols):
        nulls = sum(is_null(v) for v in values)
        specs.append(ColumnSpec(
            source=h, name=n, sql_type=infer_type(values, dayfirst, threshold),
            nullable=True, max_length=max((len(v) for v in values), default=0),
            nulls_in_sample=nulls, examples=[v for v in values if not is_null(v)][:3]))
    return specs
