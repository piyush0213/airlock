"""Answers the research question again without using any Airlock code.

Plain Python, straight from the raw files. If this and the pipeline agree, a mistake would have
to exist in two separate programs. Usage: python scripts/independent_check.py <data folder>
"""

import csv
import sys
from datetime import date
from pathlib import Path

folder = Path(sys.argv[1])


def rows(name):
    with (folder / name).open(encoding="utf-8-sig", newline="") as handle:
        yield from csv.DictReader(handle)


def day(text):
    return date.fromisoformat(text[:10])


born = {r["Id"]: day(r["BIRTHDATE"]) for r in rows("patients.csv")}
diabetic = {r["PATIENT"] for r in rows("conditions.csv") if r["CODE"] == "44054006"}
first = {}
for r in rows("medications.csv"):
    if "metformin" in r["DESCRIPTION"].lower():
        first[r["PATIENT"]] = min(day(r["START"]), first.get(r["PATIENT"], date.max))


def age(patient):
    birth, start = born[patient], first[patient]
    return start.year - birth.year - ((start.month, start.day) < (birth.month, birth.day))


group = {p for p in first if p in diabetic and age(p) >= 18}
answer = {
    r["PATIENT"] for r in rows("observations.csv")
    if r["CODE"] == "4548-4" and r["PATIENT"] in group
    and float(r["VALUE"]) > 5.7 and day(r["DATE"]) > first[r["PATIENT"]]
}
print(f"Independent answer: {len(answer)} patients")
