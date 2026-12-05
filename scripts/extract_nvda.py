"""Extract NVDA rows from the instructor CSV into the 6 contract columns.

The supplied file (all_stocks_5yr.csv) holds 505 tickers plus a `Name` column.
Values are copied verbatim (no re-adjustment, no rounding).

    python scripts/extract_nvda.py SRC data/nvda.csv [--until YYYY-MM-DD]
"""
import argparse
import csv

COLS = ["date", "open", "high", "low", "close", "volume"]

ap = argparse.ArgumentParser()
ap.add_argument("src")
ap.add_argument("out")
ap.add_argument("--until", help="last date to keep (inclusive), for snapshot v1")
a = ap.parse_args()

with open(a.src, newline="") as f:
    rows = [r for r in csv.DictReader(f) if r.get("Name", "NVDA") == "NVDA"]
if a.until:
    rows = [r for r in rows if r["date"] <= a.until]
rows.sort(key=lambda r: r["date"])
with open(a.out, "w", newline="") as f:
    w = csv.writer(f, lineterminator="\n")
    w.writerow(COLS)
    w.writerows([r[c] for c in COLS] for r in rows)
print(f"{len(rows)} rows {rows[0]['date']}..{rows[-1]['date']} -> {a.out}")
