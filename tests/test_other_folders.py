"""Random messy folders. The pipeline and the separate script must agree on every one."""

import csv
import random
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import HEADERS, condition, hba1c, metformin, patient, pid

from airlock.pipeline import run
from airlock.query import Dataset, load_question

SCRIPT = Path(__file__).parents[1] / "scripts" / "independent_check.py"


def some_date(rng: random.Random, first_year: int, last_year: int) -> str:
    """Mostly good dates in several styles, sometimes a bad one."""
    if rng.random() < 0.06:
        return rng.choice(["", "2015-02-30", "03/04/2015", "2999-01-01", "1850-01-01", "soon"])
    day = f"{rng.randint(first_year, last_year)}-{rng.randint(1, 12):02}-{rng.randint(1, 28):02}"
    return rng.choice([day, day.replace("-", "/"), f"{day}T23:30:00Z", f"{day} 00:10:00",
                       f"{day}T23:30:00-05:00"])


def some_result(rng: random.Random) -> dict:
    value = rng.choice([f"{rng.uniform(4.5, 6.3):.1f}", "5.7", "5.70", "5.71"])
    unit = rng.choice(["%", "%", "%", "percent"])
    if rng.random() < 0.15:
        value, unit = str(rng.randint(30, 60)), rng.choice(["mmol/mol", "%"])
    if rng.random() < 0.10:
        value = rng.choice(["", "high", "nan", "inf", "-6", "0", "1e3"])
    if rng.random() < 0.05:
        unit = rng.choice(["", "mg/dL"])
    return {"VALUE": value, "UNITS": unit}


def messy_folder(folder: Path, rng: random.Random) -> None:
    people = range(400)
    tables: dict[str, list[dict]] = {name: [] for name in HEADERS}
    for n in people:
        tables["patients"].append(patient(n, BIRTHDATE=some_date(rng, 1940, 2004)))
        if rng.random() < 0.7:
            tables["conditions"].append(condition(n, START=some_date(rng, 2005, 2020)))
        doses = [some_date(rng, 2012, 2019) for _ in range(rng.choice([0, 1, 1, 2, 3]))]
        tables["medications"] += [metformin(n, START=day) for day in doses]
        for _ in range(rng.randint(0, 3)):  # sometimes on the same day as a dose
            day = rng.choice([some_date(rng, 2010, 2022), *doses])
            tables["observations"].append(hba1c(n, DATE=day, **some_result(rng)))
    tables["patients"].append(patient(rng.choice(people), FIRST="Other", BIRTHDATE="1950-01-01"))

    newline = rng.choice(["\n", "\r\n"])
    for name, rows in tables.items():
        for row in rng.sample(rows, 12):  # copies, near-copies and lost patient IDs
            changes = [{}, {"ENCOUNTER": "x"}]
            if name != "patients":
                changes += [{"PATIENT": ""}, {"PATIENT": pid(9999)}, {"CODE": ""},
                            {"PATIENT": row["PATIENT"].upper()}]
            rows.append(row | rng.choice(changes))
        header = [*HEADERS[name].split(), "NEW_COLUMN"]
        rng.shuffle(header)
        lines = []
        for row in rows:
            row = row | {"NEW_COLUMN": rng.choice(["", 'a "quoted", note', "Zoë"])}
            row = {column: row.get(column, "") for column in header}
            lines.append(row)
        encoding = rng.choice(["utf-8", "utf-8-sig"])
        with (folder / f"{name}.csv").open("w", encoding=encoding, newline="") as handle:
            writer = csv.DictWriter(handle, header, lineterminator=newline)
            writer.writeheader()
            for row in lines:
                writer.writerow(row)
                if rng.random() < 0.02:
                    handle.write(rng.choice(['"never closed', "too,short", ""]) + newline)


@pytest.mark.parametrize("seed", range(12))
def test_pipeline_and_separate_script_agree(tmp_path, seed):
    data = tmp_path / "data"
    data.mkdir()
    messy_folder(data, random.Random(seed))
    report = run(data, tmp_path / "out", tmp_path / "key")
    assert all(f["read"] == f["kept"] + f["removed"] for f in report["files"])

    dataset = Dataset(tmp_path / "out" / "clinical.duckdb")
    count = dataset.cohort(load_question()).bit_count()
    dataset.close()
    done = subprocess.run([sys.executable, SCRIPT, data], capture_output=True, text=True)
    assert done.stdout.strip() == f"Independent answer: {count} patients", done.stderr
    assert count > 10  # the folder did test something
