"""Test data invented here, in code. No row comes from the real files."""

import csv
from pathlib import Path

import pytest

from airlock.pipeline import run
from airlock.query import Dataset

HEADERS = {
    "patients": "Id BIRTHDATE DEATHDATE SSN DRIVERS PASSPORT PREFIX FIRST LAST MAIDEN RACE "
                "ETHNICITY GENDER ADDRESS CITY",
    "conditions": "START STOP PATIENT ENCOUNTER CODE DESCRIPTION",
    "medications": "START STOP PATIENT PAYER ENCOUNTER CODE DESCRIPTION TOTALCOST",
    "observations": "DATE PATIENT ENCOUNTER CODE DESCRIPTION VALUE UNITS TYPE",
}
EXPECTED = 20  # worked out by hand from the comments in folder_rows


def pid(n: int) -> str:
    return f"{n:08x}-1111-2222-3333-444444444444"


def visit(n: int) -> str:
    return f"{n:08x}-5555-6666-7777-888888888888"


def patient(n: int, **changes) -> dict:
    return {
        "Id": pid(n), "BIRTHDATE": "1960-05-05", "SSN": f"999-55-{n:04d}",
        "DRIVERS": f"S9900{n:04d}", "PASSPORT": f"X8800{n:04d}X", "PREFIX": "Mx.",
        "FIRST": f"Given{n}", "LAST": f"Family{n}", "RACE": "white", "ETHNICITY": "nonhispanic",
        "GENDER": "F", "ADDRESS": f"{n} Example Street", "CITY": "Testville",
    } | changes


def condition(n: int, code="44054006", label="Diabetes", **changes) -> dict:
    return {"START": "2014-01-01", "PATIENT": pid(n), "ENCOUNTER": visit(n), "CODE": code,
            "DESCRIPTION": label} | changes


def metformin(n: int, **changes) -> dict:
    return {"START": "2015-01-01T08:00:00Z", "PATIENT": pid(n), "ENCOUNTER": visit(n),
            "CODE": "860975", "TOTALCOST": "1.00",
            "DESCRIPTION": "24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet",
            } | changes


def hba1c(n: int, value="7.0", **changes) -> dict:
    return {"DATE": "2016-01-01T09:00:00Z", "PATIENT": pid(n), "ENCOUNTER": visit(n),
            "CODE": "4548-4", "DESCRIPTION": "Hemoglobin A1c", "VALUE": value, "UNITS": "%",
            "TYPE": "numeric"} | changes


def folder_rows() -> dict[str, list]:
    """60 patients. 0-29 have diabetes, 0-24 of them and 30-39 take metformin."""
    births = {
        0: "2000-01-02",  # 14 at first dose: does not count
        1: "1997-01-01",  # turns 18 on the day of the first dose: counts
        2: "1997-01-02",  # turns 18 the day after: does not count
    }
    tests = [hba1c(n) for n in range(40) if n not in (3, 4, 5, 6)]
    tests += [
        hba1c(3, "5.7"),  # not above 5.7: does not count
        hba1c(4, DATE="2015-01-01T23:59:00Z"),  # same day as the first dose: does not count
        hba1c(5, DATE="2014-12-31T09:00:00Z"),  # before the first dose: does not count
        hba1c(6, "39", UNITS="mmol/mol"),  # 5.72%: counts
    ]
    return {
        "patients": [patient(n, BIRTHDATE=births.get(n, "1960-05-05")) for n in range(60)],
        "conditions": [condition(n) for n in range(30)],
        "medications": [metformin(n) for n in [*range(25), *range(30, 40)]],
        "observations": tests,
    }


def write_folder(folder: Path, extra: dict[str, list] | None = None, reverse=False) -> Path:
    """`extra` adds rows: a dict of fields, or a string written exactly as it is."""
    folder.mkdir(parents=True, exist_ok=True)
    for name, rows in folder_rows().items():
        header = HEADERS[name].split()
        if reverse:
            header.reverse()
        with (folder / f"{name}.csv").open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, header, lineterminator="\n")
            writer.writeheader()
            for row in rows + (extra or {}).get(name, []):
                if isinstance(row, str):
                    handle.write(row + "\n")
                else:
                    writer.writerow(row)
    return folder


def rejected(out: Path) -> list[str]:
    with (out / "rejected_rows.csv").open(encoding="utf-8") as handle:
        return [row["reason"] for row in csv.DictReader(handle)]


@pytest.fixture
def pipeline(tmp_path):
    """Run the pipeline on the invented patients plus some extra rows."""
    def go(extra=None, name="a", **options):
        data = write_folder(tmp_path / f"data-{name}", extra, options.pop("reverse", False))
        out = tmp_path / f"out-{name}"
        report = run(data, out, options.pop("key", tmp_path / "key"), **options)
        return report, out
    return go


@pytest.fixture
def dataset(pipeline):
    _, out = pipeline()
    opened = Dataset(out / "clinical.duckdb")
    yield opened
    opened.close()
