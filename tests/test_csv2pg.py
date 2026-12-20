import json
import uuid
from datetime import date, datetime
from decimal import Decimal

import pytest
import sqlalchemy as sa

from csv2pg import clean_names, infer_columns, load_csv
from csv2pg.cli import main
from csv2pg.infer import ParseError, guess_dayfirst, infer_type, parse_numeric
from csv2pg.loader import LoadError, detect_format


def table_name():
    return "t_" + uuid.uuid4().hex[:8]


def fetch(url, sql):
    eng = sa.create_engine(url)
    with eng.connect() as c:
        rows = c.execute(sa.text(sql)).fetchall()
    eng.dispose()
    return rows


def drop(url, table):
    eng = sa.create_engine(url)
    with eng.begin() as c:
        c.execute(sa.text(f'DROP TABLE IF EXISTS "{table}"'))
    eng.dispose()


def test_clean_names():
    assert clean_names(["Payment ID", "Amount (₹)", "2024 Sales", "order", "Amount", "", "amount"]) == \
        ["payment_id", "amount", "c_2024_sales", "order_", "amount_2", "column_6", "amount_3"]


@pytest.mark.parametrize("values,expected", [
    (["1", "2", "", "NA"], "INTEGER"),
    (["1", "3000000000"], "BIGINT"),
    (["1,23,456.50", "₹ 2,000", "(1,200.00)", "7"], "NUMERIC"),
    (["Yes", "no", "Y"], "BOOLEAN"),
    (["31/12/2026", "01/01/2026"], "DATE"),
    (["2026-12-01 10:00:00", "2026-12-02T11:30:00"], "TIMESTAMP"),
    (["0042", "0099", "1200"], "TEXT"),        # leading zeros stay text
    (["abc", "def"], "TEXT"),
    (["", "NULL", "-"], "TEXT"),
])
def test_infer_type(values, expected):
    assert infer_type(values) == expected


def test_one_bad_value_does_not_demote_column():
    vals = [str(i) for i in range(200)] + ["ten"]
    assert infer_type(vals) == "INTEGER"
    assert infer_type(vals, threshold=1.0) == "TEXT"


def test_numeric_parsing_rules():
    assert parse_numeric("1,23,45,678.90") == Decimal("12345678.90")
    assert parse_numeric("1,234,567") == Decimal("1234567")
    assert parse_numeric("(500)") == Decimal("-500")
    with pytest.raises(ParseError):
        parse_numeric("12,34,5")


def test_date_order_detection():
    assert guess_dayfirst([["13/01/2026", "02/03/2026"]]) is True
    assert guess_dayfirst([["01/13/2026", "02/03/2026"]]) is False
    specs = infer_columns(["d"], [["01/13/2026"], ["12/31/2026"]])
    assert specs[0].sql_type == "DATE"


def test_detect_format_semicolon_and_cp1252(write_csv):
    p = write_csv("name;city\nJosé;Pune\n", encoding="cp1252")
    assert detect_format(__import__("pathlib").Path(p)) == ("cp1252", ";")


CSV = """Invoice No,Invoice Date,Amount,Paid?,Branch
INV-1,05/04/2026,"1,20,000.50",Yes,0042
INV-2,06/04/2026,980,No,0101
INV-3,07/04/2026,NA,Yes,0007
"""


def test_create_load_types_and_values(write_csv, db_url):
    t = table_name()
    try:
        res = load_csv(write_csv(CSV), db_url, t)
        assert (res.rows_read, res.rows_loaded, res.rows_rejected, res.committed) == (3, 3, 0, True)
        types = {c["name"]: c["sql_type"] for c in res.columns}
        assert types == {"invoice_no": "TEXT", "invoice_date": "DATE", "amount": "NUMERIC",
                         "paid": "BOOLEAN", "branch": "TEXT"}
        rows = fetch(db_url, f'SELECT invoice_no, invoice_date, amount, paid, branch FROM "{t}" ORDER BY invoice_no')
        first = rows[0]
        assert first[0] == "INV-1" and str(first[1]) == "2026-04-05"
        assert Decimal(str(first[2])) == Decimal("120000.50") and bool(first[3]) is True and first[4] == "0042"
        assert rows[2][2] is None
        assert {c["name"]: c["nulls"] for c in res.columns}["amount"] == 1
    finally:
        drop(db_url, t)


def test_bad_rows_are_rejected_with_reasons(write_csv, db_url):
    t = table_name()
    body = "id,amount,when\n" + "".join(f"{i},{i * 10},2026-01-{i % 28 + 1:02d}\n" for i in range(1, 101))
    body += "101,12,34,5,2026-01-01\n102,abc,2026-01-01\n103,5,2026-02-30\n"
    try:
        res = load_csv(write_csv(body), db_url, t)
        assert res.rows_read == 103 and res.rows_loaded == 100 and res.rows_rejected == 3
        assert res.reject_reasons == {"wrong field count": 1, "amount: not an integer": 1,
                                      "when_: not a date in a known format": 1}
        assert [r.line for r in res.rejects] == [102, 103, 104]
        assert fetch(db_url, f'SELECT COUNT(*) FROM "{t}"')[0][0] == 100
    finally:
        drop(db_url, t)


def test_too_many_rejects_leaves_target_untouched(write_csv, db_url):
    t = table_name()
    try:
        load_csv(write_csv("id,v\n1,10\n2,20\n"), db_url, t)
        bad = "id,v\n" + "".join(f"{i},{i}\n" for i in range(60)) + "x,1\ny,2\nz,3\nq,4\n"
        with pytest.raises(LoadError) as ei:
            load_csv(write_csv(bad, "bad.csv"), db_url, t, mode="append", max_reject_rate=0.05)
        assert ei.value.result.rows_rejected == 4 and not ei.value.result.committed
        assert fetch(db_url, f'SELECT COUNT(*) FROM "{t}"')[0][0] == 2
        insp = sa.inspect(sa.create_engine(db_url))
        assert not insp.has_table(f"{t}__csv2pg_staging")
    finally:
        drop(db_url, t)


def test_modes(write_csv, db_url):
    t = table_name()
    try:
        p = write_csv("id,v\n1,10\n2,20\n")
        load_csv(p, db_url, t)
        with pytest.raises(LoadError, match="already exists"):
            load_csv(p, db_url, t)
        load_csv(p, db_url, t, mode="append")
        assert fetch(db_url, f'SELECT COUNT(*), SUM(v) FROM "{t}"')[0] == (4, 60)
        load_csv(write_csv("id,v\n9,1\n", "r.csv"), db_url, t, mode="replace")
        assert fetch(db_url, f'SELECT COUNT(*), SUM(v) FROM "{t}"')[0] == (1, 1)
        with pytest.raises(LoadError, match="columns not in"):
            load_csv(write_csv("id,other\n1,2\n", "o.csv"), db_url, t, mode="append")
    finally:
        drop(db_url, t)


def test_append_uses_existing_column_types(write_csv, db_url):
    t = table_name()
    try:
        load_csv(write_csv("code,amount\nA,1.5\n"), db_url, t)
        res = load_csv(write_csv("code,amount\n7,2\n", "b.csv"), db_url, t, mode="append")
        assert {c["name"]: c["sql_type"] for c in res.columns} == {"code": "TEXT", "amount": "NUMERIC"}
        assert sorted(r[0] for r in fetch(db_url, f'SELECT code FROM "{t}"')) == ["7", "A"]
    finally:
        drop(db_url, t)


def test_chunking_and_timestamps(write_csv, db_url):
    t = table_name()
    body = "id,at\n" + "".join(f"{i},2026-12-{i % 28 + 1:02d} 10:{i % 60:02d}:00\n" for i in range(1, 1001))
    try:
        res = load_csv(write_csv(body), db_url, t, chunk_size=128)
        assert res.rows_loaded == 1000
        mx = fetch(db_url, f'SELECT MAX(at) FROM "{t}"')[0][0]
        assert str(mx).startswith("2026-12-28")
    finally:
        drop(db_url, t)


def test_empty_file_and_bad_mode(write_csv, tmp_path):
    url = f"sqlite:///{tmp_path / 'x.db'}"
    with pytest.raises(LoadError, match="empty"):
        load_csv(write_csv(""), url, "t")
    with pytest.raises(ValueError):
        load_csv(write_csv("a\n1\n"), url, "t", mode="upsert")


def test_cli_infer_and_load(write_csv, tmp_path, capsys):
    p = write_csv(CSV)
    assert main(["infer", p, "--table", "invoices"]) == 0
    out = capsys.readouterr().out
    assert "CREATE TABLE invoices" in out and "amount NUMERIC" in out and "paid BOOLEAN" in out
    url = f"sqlite:///{tmp_path / 'c.db'}"
    rep, rej = tmp_path / "r.json", tmp_path / "rej.csv"
    assert main(["load", p, "--url", url, "--table", "inv", "--report", str(rep), "--rejects", str(rej)]) == 0
    report = json.loads(rep.read_text())
    assert report["rows_loaded"] == 3 and report["method"] == "insert"
    assert rej.read_text().splitlines() == ["line,column,value,reason"]
    assert main(["load", p, "--url", url, "--table", "inv"]) == 2          # exists: nothing ran
    assert main(["load", write_csv("id\n1\n2\n", "ok.csv"), "--url", url, "--table", "b"]) == 0
    bad = write_csv("id\n3\nx\n", "bad.csv")
    assert main(["load", bad, "--url", url, "--table", "b", "--mode", "append", "--rejects", str(rej)]) == 1
    assert "not an integer" in rej.read_text()
    assert main(["load", str(tmp_path / "missing.csv"), "--url", url, "--table", "z"]) == 2
