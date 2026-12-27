import json
import random
from collections import Counter
from fractions import Fraction
from itertools import combinations, product

import pytest
from conftest import EXPECTED, folder_rows, hba1c, patient, pid, visit
from fastapi.testclient import TestClient

from airlock.api import create_app
from airlock.cli import main
from airlock.guard import Guard
from airlock.pipeline import LeakFound
from airlock.privacy import shift_days
from airlock.query import Dataset, Diagnosis, Drug, Question


def everything_written(out):
    """All output, as text: every table, and every other file."""
    dataset = Dataset(out / "clinical.duckdb")
    tables = "".join(
        str(dataset.con.execute(f"SELECT * FROM {t}").fetchall())
        for t in ("patients", "conditions", "medications", "observations")
    )
    dataset.close()
    others = [p for p in out.iterdir() if p.suffix != ".duckdb"]
    return tables + "".join(p.read_text(encoding="utf-8") for p in others)


def test_nothing_identifying_in_any_output(pipeline):
    note = hba1c(3, "Call Jane Roe 999-12-3456", CODE="75325-1", UNITS="", TYPE="text")
    _, out = pipeline({"observations": [note, hba1c(3, "9", PATIENT="Family3 typed here")]})
    text = everything_written(out).lower()
    raw_bytes = (out / "clinical.duckdb").read_bytes().lower()
    assert "jane roe" not in text and "typed here" not in text
    for person in folder_rows()["patients"]:
        for field in ("Id", "SSN", "DRIVERS", "PASSPORT", "ADDRESS", "FIRST", "LAST"):
            value = person[field].lower()
            assert f"'{value}'" not in text and value.encode() not in raw_bytes
        assert person["Id"] not in text
    # Look for the birth date as a date: "1960" alone can turn up inside a random made-up ID.
    assert visit(3) not in text
    assert "1960-05" not in text and "datetime.date(1960" not in text


def test_a_leak_stops_the_release(pipeline, monkeypatch):
    monkeypatch.setattr("airlock.privacy.made_up_id", lambda key, kind, value: value)
    with pytest.raises(LeakFound, match="patients.patient_id"):
        pipeline()


def test_failed_run_leaves_no_draft(pipeline, tmp_path, monkeypatch):
    monkeypatch.setattr("airlock.privacy.find_leaks", lambda con: ["x"])
    with pytest.raises(LeakFound):
        pipeline()
    assert list((tmp_path / "out-a").iterdir()) == []


def test_made_up_ids_are_stable_with_one_key_and_differ_with_another(pipeline, tmp_path):
    def ids(out):
        dataset = Dataset(out / "clinical.duckdb")
        found = dataset.con.execute("SELECT DISTINCT patient_id FROM observations").fetchall()
        dataset.close()
        return set(found)

    first, again = ids(pipeline(name="1")[1]), ids(pipeline(name="2")[1])
    other = ids(pipeline(name="3", key=tmp_path / "other-key")[1])
    assert first == again and not first & other


def test_date_shift_is_never_zero_and_stays_in_range():
    shifts = {shift_days(b"k" * 32, pid(n)) for n in range(5000)}
    assert 0 not in shifts and min(shifts) >= -365 and max(shifts) <= 365


def test_very_old_ages_are_grouped(pipeline):
    _, out = pipeline({"patients": [patient(70, BIRTHDATE="1910-01-01")],
                       "observations": [hba1c(70)]})
    dataset = Dataset(out / "clinical.duckdb")
    assert dataset.con.execute("SELECT max(age_at_test) FROM observations").fetchall() == [(90,)]
    dataset.close()


def group(start, stop):
    return ((1 << (stop - start)) - 1) << start


def test_guard_refuses_small_groups_and_subtraction():
    guard = Guard(group(0, 100))
    assert guard.refusal(group(0, 9)) == "small_group"
    assert guard.refusal(0) == "small_group"
    assert guard.refusal(group(0, 10)) is None
    assert guard.refusal(group(0, 95)) == "subtraction"  # the total, 100, is public
    guard.release(group(0, 50))
    assert guard.refusal(group(0, 50)) == "subtraction"  # equal counts show a group of nobody
    assert guard.refusal(group(0, 49)) == "subtraction"
    assert guard.refusal(group(0, 40)) is None


def test_guard_refuses_three_question_tracker():
    # A, B and "neither" give |A and B| = A + B + neither - everyone.
    a, b, everyone = group(0, 40), group(37, 80), group(0, 100)
    guard = Guard(everyone)
    for cohort in (a, b):
        assert guard.refusal(cohort) is None
        guard.release(cohort)
    assert guard.refusal(everyone & ~a & ~b) == "subtraction"


def test_guard_refuses_a_small_group_cut_in_pieces():
    # 6 people are in both A and B, and C cuts them into 3 and 3. Neither 3 can be worked out,
    # but A - (A, not B, C) - (A, not B, not C) = 6.
    everyone, a, b = group(0, 200), group(0, 60), group(54, 120)
    c = group(0, 27) | group(54, 57) | group(120, 150)
    guard = Guard(everyone)
    for cohort in (c, a, a & ~b & c):
        assert guard.refusal(cohort) is None
        guard.release(cohort)
    assert guard.refusal(a & ~b & ~c) == "subtraction"


def in_span(rows, target):
    """Is target a mix of the rows? Uses exact fractions, so it shares nothing with the guard."""
    rows = [[Fraction(v) for v in r] for r in rows]
    target = [Fraction(v) for v in target]
    for col in range(len(target)):
        pivot = next((r for r in rows if r[col]), None)
        if pivot is None:
            continue
        rows = [[a - r[col] / pivot[col] * b for a, b in zip(r, pivot, strict=True)]
                for r in rows if r is not pivot]
        target = [a - target[col] / pivot[col] * b for a, b in zip(target, pivot, strict=True)]
    return not any(target)


def blocks_and_table(cohorts, people):
    """Group people by which cohorts they are in. Returns block sizes and one row per cohort."""
    members = Counter(tuple(c >> i & 1 for c in cohorts) for i in range(people))
    return list(members.values()), [[p[r] for p in members] for r in range(len(cohorts))]


def small_group_in_reach(cohorts, people):
    """The slow way: try every group of under 10 people that is made of whole blocks."""
    sizes, table = blocks_and_table(cohorts, people)
    small = [i for i, size in enumerate(sizes) if size < 10]
    for how_many in range(1, len(small) + 1):
        for chosen in combinations(small, how_many):
            if sum(sizes[i] for i in chosen) < 10 and in_span(
                    table, [int(i in chosen) for i in range(len(sizes))]):
                return True
    return False


@pytest.mark.parametrize("seed", range(6))
def test_guard_is_right_about_every_random_question(seed):
    """It must refuse exactly when the slow way finds a small group: no misses, no extras."""
    rng = random.Random(seed)
    decisions = Counter()
    for _ in range(12):
        people = 80
        traits = [sum(1 << i for i in rng.sample(range(people), rng.randint(8, 72)))
                  for _ in range(3)]
        everyone = group(0, people)
        guard = Guard(everyone)
        for signs in rng.sample(list(product((0, 1, None), repeat=3)), 14):
            cohort = everyone
            for mask, sign in zip(traits, signs, strict=True):
                cohort &= everyone if sign is None else mask if sign else ~mask
            if cohort in guard.released or cohort.bit_count() < 10:
                continue
            exposed = small_group_in_reach([*guard.released, cohort], people)
            assert (guard.refusal(cohort) == "subtraction") == exposed
            decisions[exposed] += 1
            if not exposed:
                guard.release(cohort)
    assert min(decisions[True], decisions[False]) > 20  # it met both kinds


def test_released_answers_are_remembered_after_a_restart(dataset, tmp_path):
    diabetes = Question(diagnoses=[Diagnosis(code="44054006")])
    # 30 have diabetes and 25 of those take metformin, so 5 do not.
    both = Question(diagnoses=[Diagnosis(code="44054006")], drugs=[Drug(name="metformin")])
    assert dataset.ask(diabetes).patients == 30
    reopened = Dataset(tmp_path / "out-a" / "clinical.duckdb")
    assert reopened.ask(both).reason == "subtraction"
    reopened.close()


def test_two_programs_share_the_memory(dataset, tmp_path):
    other = Dataset(tmp_path / "out-a" / "clinical.duckdb")  # both are open at the same time
    diabetes = Question(diagnoses=[Diagnosis(code="44054006")])
    both = Question(diagnoses=[Diagnosis(code="44054006")], drugs=[Drug(name="metformin")])
    assert other.ask(diabetes).patients == 30
    assert dataset.ask(both).reason == "subtraction"
    other.close()


def test_same_question_can_be_asked_again_but_equal_counts_are_refused(dataset):
    code, everyone_with_it = "44054006", 30
    first = Question(diagnoses=[Diagnosis(code=code), Diagnosis(code="none", exclude=True)])
    turned = Question(diagnoses=[Diagnosis(code="none", exclude=True), Diagnosis(code=code)])
    assert dataset.ask(first).patients == dataset.ask(turned).patients == everyone_with_it
    # 30 again would prove that nobody was left out. That is a group of 0.
    assert dataset.ask(Question(diagnoses=[Diagnosis(code=code)])).reason == "subtraction"


def test_removed_rows_do_not_link_a_line_to_a_made_up_id(pipeline):
    _, out = pipeline({"observations": [hba1c(3, "high")]})
    text = (out / "rejected_rows.csv").read_text(encoding="utf-8")
    assert "observations.csv,42,value_not_a_number" in text and "P-" not in text


def test_api(pipeline):
    _, out = pipeline()
    client = TestClient(create_app(out))
    assert client.get("/").status_code == 200
    assert client.get("/v1/research-question").json()["patients"] == EXPECTED
    assert client.get("/v1/report").json()["leak_check"] == "passed"
    assert client.get("/v1/catalog").json()["drugs"] == [{"name": "metformin"}]

    refused = client.post("/v1/count", json={"diagnoses": [{"code": "nobody has this"}]}).json()
    assert refused["status"] == "refused" and refused["patients"] is None
    injected = {"drugs": [{"name": "x') OR 1=1 --"}]}
    assert client.post("/v1/count", json=injected).json()["status"] == "refused"
    for bad in ({}, {"patient_id": "P-1"}, {"diagnoses": [{"code": "1", "colour": "red"}]},
                {"labs": [{"code": "4548-4", "op": "; DROP", "value": 1}]},
                {"labs": [{"code": "4548-4", "op": ">", "value": "lots"}]}):
        assert client.post("/v1/count", json=bad).status_code == 422


def test_no_route_returns_rows(pipeline):
    _, out = pipeline()
    routes = create_app(out).openapi()["paths"]
    assert set(routes) == {"/v1/count", "/v1/research-question", "/v1/catalog", "/v1/report"}


def test_command_line(pipeline, tmp_path, capsys):
    from conftest import write_folder
    data, out = write_folder(tmp_path / "cli"), tmp_path / "cli-out"
    options = ["--out", str(out)]
    assert main(["run", "--data", str(data), "--key-file", str(tmp_path / "k"), *options]) == 0
    assert f"Research question: {EXPECTED} patients match." in capsys.readouterr().out
    question = tmp_path / "q.json"
    question.write_text(json.dumps({"question": {"drugs": [{"name": "Metformin"}]}}))
    assert main(["ask", str(question), *options]) == 0
    assert capsys.readouterr().out.strip() == "35 patients match."
    assert main(["run", "--data", str(tmp_path / "nowhere"), *options,
                 "--key-file", str(tmp_path / "k")]) == 2
    assert "does not contain" in capsys.readouterr().err
