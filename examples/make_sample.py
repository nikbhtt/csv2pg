"""Writes examples/vendor_payments.csv: 1,000 synthetic rows in the shape of a typical ERP export.

It has Indian digit grouping (1,23,456.50), day-first dates, Yes/No flags, 'NA' nulls,
codes with leading zeros, a header with spaces and symbols, and 6 deliberately bad rows.
"""
import csv
import random
from datetime import date, timedelta
from pathlib import Path

random.seed(42)
OUT = Path(__file__).parent / "vendor_payments.csv"
VENDORS = ["Shree Packaging", "Kaveri Logistics", "Nimbus Cloud Pvt Ltd", "Arora Stationers",
           "Delta Freight", "Green Leaf Caterers", "Orbit Electricals", "Sagar Printers"]


def inr(x: float) -> str:
    whole, frac = f"{x:.2f}".split(".")
    head, tail = whole[:-3], whole[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return ",".join(groups + [tail]) + "." + frac if groups else tail + "." + frac


rows = []
start = date(2026, 4, 1)
for i in range(1, 1001):
    d = start + timedelta(days=random.randint(0, 250))
    amount = round(random.uniform(500, 2500000), 2)
    rows.append([
        f"PAY-{i:05d}", random.choice(VENDORS), f"{random.randint(1, 999):04d}",
        d.strftime("%d/%m/%Y"), inr(amount), random.choice(["Yes", "No"]),
        random.choice(["NA", "", str(random.randint(1, 30))]),
        f"{d.isoformat()} {random.randint(9, 18):02d}:{random.randint(0, 59):02d}:00",
        random.randint(100000000000, 999999999999),
    ])

bad = {
    101: (4, "12,34,5"),          # broken digit grouping
    202: (3, "31/02/2026"),       # no such date
    303: (5, "maybe"),            # not a Yes/No flag
    404: (6, "ten"),              # not a number
}
for idx, (col, val) in bad.items():
    rows[idx][col] = val
rows[505] = rows[505][:5]           # truncated line
rows[606] = rows[606] + ["extra"]   # extra field

with OUT.open("w", newline="", encoding="utf-8") as fh:
    w = csv.writer(fh)
    w.writerow(["Payment ID", "Vendor Name", "Branch Code", "Invoice Date", "Amount (₹)",
                "GST Registered?", "Days Late", "Paid At", "Bank Ref No"])
    w.writerows(rows)
print(f"wrote {OUT} with {len(rows)} rows")
