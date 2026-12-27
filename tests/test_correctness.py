import subprocess
import sys
from pathlib import Path

import pytest
from conftest import (
    EXPECTED,
    condition,
    hba1c,
    metformin,
    patient,
    pid,
    rejected,
    write_folder,
)

from airlock.drugs import resolve
from airlock.ingest import LayoutError
from airlock.query import Dataset


def answer(report):
    return report["research_question"]["patients"]


def rows(out, sql):
    dataset = Dataset(out / "clinical.duckdb")
    try:
        return dataset.con.execute(sql).fetchall()
    finally:
        dataset.close()


def test_answer_worked_out_by_hand(pipeline):
    report, _ = pipeline()
    assert answer(report) == EXPECTED
    assert all(f["read"] == f["kept"] + f["removed"] for f in report["files"])


def test_date_shift_does_not_change_the_answer(pipeline):
    shifted, _ = pipeline(name="on")
    real, _ = pipeline(name="off", shift=False)
    assert answer(shifted) == answer(real) == EXPECTED


def test_separate_program_agrees(tmp_path):
    # It does not convert units, so patient 6 (39 mmol/mol) already reads as above 5.7.
    folder = write_folder(tmp_path / "data")
    script = Path(__file__).parents[1] / "scripts" / "independent_check.py"
    done = subprocess.run([sys.executable, script, folder], capture_output=True, text=True)
    assert done.stdout.strip() == f"Independent answer: {EXPECTED} patients"


def test_columns_in_another_order(pipeline):
    report, _ = pipeline(reverse=True)
    assert answer(report) == EXPECTED


def test_missing_file_or_column_stops_with_a_clear_message(pipeline, tmp_path):
    folder = write_folder(tmp_path / "broken")
    (folder / "patients.csv").write_text("Id,FIRST\n1,Ann\n", encoding="utf-8")
    from airlock.pipeline import run
    with pytest.raises(LayoutError, match="patients.csv is missing column.*BIRTHDATE"):
        run(folder, tmp_path / "out", tmp_path / "key")
    (folder / "patients.csv").unlink()
    with pytest.raises(LayoutError, match="does not contain: patients.csv"):
        run(folder, tmp_path / "out", tmp_path / "key")
    assert not (tmp_path / "out" / "clinical.duckdb").exists()


# Patient 3 is at exactly 5.7. If any of these bad rows were accepted, 3 would count.
@pytest.mark.parametrize(("row", "reason"), [
    (hba1c(3, "64"), "impossible_for_unit"),
    (hba1c(3, "9.9", UNITS="mg/dL"), "unit_not_recognised"),
    (hba1c(3, "9.9", UNITS=""), "unit_not_recognised"),
    (hba1c(3, "9.9", DATE="2016-02-30T09:00:00Z"), "impossible_date"),
    (hba1c(3, "9.9", DATE="03/04/2016"), "impossible_date"),
    (hba1c(3, "9.9", DATE="2999-01-01"), "date_in_future"),
    (hba1c(3, "9.9", DATE="1950-01-01"), "before_birth"),
    (hba1c(3, "9.9", DATE=""), "missing_date"),
    (hba1c(3, "9.9", CODE=""), "missing_code"),
    (hba1c(3, "9.9", PATIENT=""), "missing_patient_id"),
    (hba1c(3, "9.9", PATIENT=pid(999)), "unknown_patient"),
    (hba1c(3, ""), "missing_value"),
    (hba1c(3, "high"), "value_not_a_number"),
    (hba1c(3, "nan"), "value_not_a_number"),
    (hba1c(3, "inf"), "value_not_a_number"),
    (f'2016-01-01,{pid(3)},,"4548-4,x,9.9,%,numeric', "broken_row"),
    (f"2016-01-01,{pid(3)}", "broken_row"),
    (hba1c(3, "5.7"), "exact_duplicate"),
])
def test_bad_lab_row_is_removed_with_a_reason(pipeline, row, reason):
    report, out = pipeline({"observations": [row]})
    assert rejected(out) == [reason]
    assert answer(report) == EXPECTED


def test_broken_quote_spoils_only_its_own_row(pipeline):
    report, out = pipeline({"observations": ['2016-01-01,"oops', hba1c(3, "6.0")]})
    assert rejected(out) == ["broken_row"]
    assert answer(report) == EXPECTED + 1


def test_second_person_with_the_same_id_is_removed(pipeline):
    report, out = pipeline({"patients": [patient(3, FIRST="Other9"), patient(4)]})
    assert rejected(out) == ["conflicting_patient_id", "exact_duplicate"]
    assert answer(report) == EXPECTED


def test_bad_stop_date_is_blanked_but_the_row_stays(pipeline):
    _, out = pipeline({"medications": [metformin(50, STOP="2001-01-01")]})
    assert rejected(out) == []
    found = rows(out, "SELECT count(*), count(stop_date) FROM medications")
    assert found == [(36, 0)]


def test_unknown_birth_date_never_counts_as_an_adult(pipeline):
    extra = {
        "patients": [patient(70, BIRTHDATE="not a date")],
        "conditions": [condition(70)], "medications": [metformin(70)],
        "observations": [hba1c(70)],
    }
    report, out = pipeline(extra)
    assert answer(report) == EXPECTED
    assert rejected(out) == []


def test_units(pipeline):
    def lab(n, code, value, unit):
        return hba1c(n, value, CODE=code, UNITS=unit, DESCRIPTION="x")

    _, out = pipeline({"observations": [
        lab(40, "2885-2", "70", "g/dL"), lab(41, "2885-2", "7.1", "g/dL"),
        lab(42, "10834-0", "2.5", "g/L"), lab(43, "2339-0", "5", "mmol/L"),
        lab(44, "38483-4", "88.4", "umol/L"), lab(45, "6690-2", "7", "10*3/uL"),
        lab(46, "6690-2", "8", "K/uL"),
    ]})
    found = rows(out, "SELECT code, unit, round(value, 1) FROM observations "
                      "WHERE code <> '4548-4' ORDER BY code, value")
    assert found == [
        ("10834-0", "g/dL", 2.5), ("2339-0", "mg/dL", 90.1), ("2885-2", "g/dL", 7.0),
        ("2885-2", "g/dL", 7.1), ("38483-4", "mg/dL", 1.0),
        ("6690-2", "10*3/uL", 7.0), ("6690-2", "10*3/uL", 8.0),
    ]


@pytest.mark.parametrize(("born", "day", "age"), [
    ("2000-02-29", "2018-02-28", 17), ("2000-02-29", "2018-03-01", 18),
    ("1990-06-15", "2008-06-14", 17), ("1990-06-15", "2008-06-15", 18),
])
def test_age_uses_birthdays(pipeline, born, day, age):
    _, out = pipeline({"patients": [patient(70, BIRTHDATE=born)],
                       "medications": [metformin(70, START=day)]})
    # Patient 1 (18) and patient 2 (17) are in the invented data, so one more makes two.
    assert rows(out, f"SELECT count(*) FROM medications WHERE age_at_start = {age}") == [(2,)]


@pytest.mark.parametrize(("label", "known", "expected"), [
    ("Metformin 500 MG", ("24 HR Metformin", "metformin"), ("metformin", "reference")),
    ("12 HR Metformin hydrochloride 1000 MG", None, ("metformin", "read_from_label")),
    ("Insulin 10 ML", ("Metformin 1 MG", "metformin"), ("insulin", "code_label_conflict")),
    ("Memantine 28 MG / Donepezil 10 MG", None, ("donepezil / memantine", "read_from_label")),
    ("Potassium Chloride 8 MEQ", None, ("potassium chloride", "read_from_label")),
])
def test_drug_names(label, known, expected):
    assert resolve(label, known) == expected
