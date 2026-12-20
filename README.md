# csv2pg

[![CI](https://github.com/nikbhtt/csv2pg/actions/workflows/ci.yml/badge.svg)](https://github.com/nikbhtt/csv2pg/actions/workflows/ci.yml)

Load messy CSV exports into PostgreSQL with sensible column types, fast `COPY`, a report of every row that was rejected and why, and an all-or-nothing swap so a bad file never half-replaces a table. It also works with SQLite or any other SQLAlchemy database through batched inserts.

Demo / open-source project. The sample data is synthetic.

## The problem

Finance and operations teams send CSV exports from ERPs, banks and spreadsheets. Loading them by hand usually goes like this. Everything lands as text, or the import fails on row 40,312 because one amount says `12,34,5`. PIN and branch codes lose their leading zeros. `05/04/2026` turns into the 4th of May. And when the load dies halfway, the table is left half replaced.

## What it does

- **Infers types from a sample:** BOOLEAN, INTEGER, BIGINT, NUMERIC, DATE, TIMESTAMP or TEXT. It understands Indian digit grouping (`1,23,456.50`), currency symbols, accounting negatives `(1,200.00)`, Yes/No flags and common null markers (`NA`, `-`, `NULL`, empty).
- **Keeps codes as codes.** A column with leading zeros (`0042`) stays TEXT.
- **Is tolerant but honest.** One bad value doesn't turn a whole amount column into TEXT. The column keeps its type, and the bad row is rejected with its line number, column, value and reason.
- **Detects date order** (day-first or month-first) from the data, or you can set it.
- **Cleans column names** to snake_case. It handles symbols, reserved words, leading digits and duplicates.
- **Loads fast.** It uses `COPY ... FROM STDIN` on PostgreSQL and batched inserts elsewhere, in chunks, so memory stays flat.
- **Is all or nothing.** Rows go to a staging table first. If more than `--max-reject-rate` of the rows are rejected, the target table is left exactly as it was.
- **Supports three modes.** `create` fails if the table exists. `replace` swaps in the new data. `append` coerces to the existing table's types and refuses unknown columns.
- **Reports everything:** a JSON load report and a rejects CSV.

## Quick start

```bash
pip install -e ".[dev]"
python examples/make_sample.py               # 1,000 synthetic vendor payments, 6 bad rows
csv2pg infer examples/vendor_payments.csv     # inferred types + CREATE TABLE
csv2pg load examples/vendor_payments.csv \
  --url postgresql+psycopg://user@localhost/db --table vendor_payments \
  --mode replace --report report.json --rejects rejects.csv
```

Output on the sample file:

```
vendor_payments: read 1000, loaded 994, rejected 6 via copy in 0.38s
       2  wrong field count
       1  amount: misplaced thousands separator
       1  invoice_date: not a date in a known format
       1  gst_registered: not a boolean
       1  days_late: not an integer
```

Inferred columns: `payment_id TEXT`, `vendor_name TEXT`, `branch_code TEXT` (leading zeros), `invoice_date DATE` (day-first), `amount NUMERIC` (Indian grouping), `gst_registered BOOLEAN`, `days_late INTEGER`, `paid_at TIMESTAMP`, `bank_ref_no BIGINT`.

From Python:

```python
from csv2pg import load_csv
res = load_csv("payments.csv", "postgresql+psycopg://user@host/db", "payments", mode="append")
print(res.rows_loaded, res.reject_reasons)
```

## Exit codes

`0` loaded, `1` load ran but too many rows were rejected (nothing changed), `2` could not start (bad arguments, table exists, missing file, connection error).

## Design choices

- **Staging table, then swap.** The swap (drop, create, insert-select) runs in one transaction. On PostgreSQL that makes `replace` atomic. SQLite's driver commits DDL on its own, so there it is best effort.
- **A threshold, not "every value must parse".** A type is chosen when at least 98% of the non-null sample values parse as it. If more fail than that, the column is genuinely mixed and stays TEXT.
- **Leading zeros veto numeric types.** Turning `0042` into `42` silently changes the data, which is worse than storing a code as text.
- **Validators are strict.** `12,34,5` is rejected rather than read as 12345, and `31/02/2026` is rejected rather than rolled over to March.
- **COPY through psycopg 3.** It is the fastest way to load PostgreSQL, and it streams row tuples without building a temporary CSV.

## Tests

14 test functions (22 cases on SQLite, 28 with PostgreSQL): name cleaning, type inference including Indian number formats, leading zeros and the tolerance threshold, date-order detection, encoding and delimiter detection, typed values after loading, reject reasons and line numbers, the reject-rate abort leaving the target table unchanged, all three modes, appends using existing types, chunked loads and CLI exit codes. CI runs them on Python 3.10 and 3.12 against a real PostgreSQL 16 service. It then loads the 1,000-row sample with COPY and checks the counts and types.

## License

MIT
