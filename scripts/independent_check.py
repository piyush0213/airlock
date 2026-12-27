"""Answers the research question again without using any Airlock code.

Plain Python, straight from the raw files, with the same written rules (see README) but none of
the same code. If this and the pipeline agree, a mistake would have to exist in two separate
programs. Usage: python scripts/independent_check.py <data folder>
"""

import csv
import math
import re
import sys
from datetime import date
from pathlib import Path

folder = Path(sys.argv[1])
TIME = r"([T ]\d\d:\d\d(:\d\d(\.\d+)?)?(Z|[+-]\d\d:?\d\d)?)?"


def rows(name):
    """Rows as dicts, one line at a time. Broken lines are skipped."""
    with (folder / name).open(encoding="utf-8-sig", errors="replace", newline="\n") as handle:
        header = [h.strip().upper() for h in next(csv.reader([handle.readline().strip()]))]
        for line in handle:
            try:
                fields = next(csv.reader([line.rstrip("\r\n")], strict=True), [])
            except csv.Error:
                continue
            if len(fields) == len(header):
                yield dict(zip(header, (f.strip() for f in fields), strict=True))


def day(text):
    """A real calendar date up to today, or None."""
    found = re.fullmatch(r"(\d{4})[-/](\d\d)[-/](\d\d)" + TIME, text)
    try:
        value = date(*map(int, found.groups()[:3]))
    except (AttributeError, ValueError):  # another format, or a day like 30 February
        return None
    return value if value <= date.today() else None


def hba1c_percent(value, unit):
    """The result in %, or None if the value cannot be real in its unit."""
    try:
        number = float(value)
    except ValueError:
        return None
    if not math.isfinite(number):
        return None
    if unit.lower() in ("%", "percent"):
        return number if 1 <= number <= 20 else None
    if unit == "mmol/mol" and 10 <= number <= 200:
        return round(number * 0.09148 + 2.152, 4)  # the standard NGSP and IFCC formula
    return None


born = {}
for r in rows("patients.csv"):
    if r["ID"]:
        born.setdefault(r["ID"].lower(), day(r["BIRTHDATE"]))  # the first row for an ID counts


def events(name, column):
    """(patient, day, row) for rows with a known patient, a code and a possible date."""
    for r in rows(name):
        patient, when = r["PATIENT"].lower(), day(r[column])
        if patient in born and r["CODE"] and when and not (born[patient] and when < born[patient]):
            yield patient, when, r


def age(patient, when):
    birth = born[patient]
    return when.year - birth.year - ((when.month, when.day) < (birth.month, birth.day))


diabetic = {p for p, _, r in events("conditions.csv", "START") if r["CODE"] == "44054006"}
first = {}
for p, when, r in events("medications.csv", "START"):
    if "metformin" in r["DESCRIPTION"].lower():
        first[p] = min(when, first.get(p, when))

group = {p for p in first if p in diabetic and born[p] and age(p, first[p]) >= 18}
answer = {
    p for p, when, r in events("observations.csv", "DATE")
    if r["CODE"] == "4548-4" and p in group and when > first[p]
    and (hba1c_percent(r["VALUE"], r["UNITS"]) or 0) > 5.7
}
print(f"Independent answer: {len(answer)} patients")
