"""Break our own pipeline: bad rows first, then questions built to single people out.

Everything here runs on a small copy of your folder in a temporary place, deleted afterwards.
Most of the bad HbA1c rows are given to one patient who does not count in the research
question. If the pipeline accepted any of them, the answer would change.
"""

import csv
import tempfile
from itertools import combinations, product
from pathlib import Path

from pydantic import ValidationError

from airlock import ingest
from airlock.guard import Guard
from airlock.pipeline import run
from airlock.privacy import MIN_GROUP
from airlock.query import Dataset, Diagnosis, Drug, Lab, Question, load_question

HBA1C = "4548-4"
DIABETES = "44054006"
KEEP_OTHERS = 300  # patients without metformin to include in the small copy


def read_all(folder: Path, name: str) -> tuple[list[str], list[list[str]]]:
    with (folder / f"{name}.csv").open(encoding="utf-8-sig", errors="replace") as handle:
        header = ingest.parse_line(handle.readline()) or []
        rows = [row for line in handle if (row := ingest.parse_line(line))]
    return header, [row for row in rows if len(row) == len(header)]


def small_copy(source: Path, target: Path) -> tuple[dict[str, list[str]], str, str]:
    """Copy some patients. Returns the headers, the test patient and one of their HbA1c days."""
    tables = {name: read_all(source, name) for name in ingest.LAYOUT}
    column = {n: {c.upper(): i for i, c in enumerate(h)} for n, (h, _) in tables.items()}

    med, obs = column["medications"], column["observations"]
    first_dose: dict[str, str] = {}
    for row in tables["medications"][1]:
        if "metformin" in row[med["DESCRIPTION"]].lower():
            patient, day = row[med["PATIENT"]], row[med["START"]][:10]
            first_dose[patient] = min(day, first_dose.get(patient, day))
    everyone = [row[column["patients"]["ID"]] for row in tables["patients"][1]]
    others = [p for p in everyone if p not in first_dose][:KEEP_OTHERS]
    chosen = set(first_dose) | set(others)

    # The test patient takes metformin, has diabetes, and never had an HbA1c above 5.7.
    high, tested = set(), {}
    for row in tables["observations"][1]:
        if row[obs["CODE"]] == HBA1C and row[obs["PATIENT"]] in first_dose:
            tested[row[obs["PATIENT"]]] = row[obs["DATE"]][:10]
            if float(row[obs["VALUE"]] or 0) > 5.7:
                high.add(row[obs["PATIENT"]])
    con = column["conditions"]
    diabetic = {r[con["PATIENT"]] for r in tables["conditions"][1] if r[con["CODE"]] == DIABETES}
    candidates = [
        p for p in tested if p in diabetic and p not in high and tested[p] > first_dose[p]
    ]
    test_patient = (candidates or list(first_dose) or everyone)[0]

    for name, (header, rows) in tables.items():
        id_column = column[name]["ID" if name == "patients" else "PATIENT"]
        with (target / f"{name}.csv").open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, lineterminator="\n")
            writer.writerow(header)
            writer.writerows(row for row in rows if row[id_column] in chosen)
    headers = {name: header for name, (header, _) in tables.items()}
    return headers, test_patient, tested.get(test_patient, "2020-01-01")


def bad_rows(patient: str, day: str) -> list[tuple[str, str, dict | str, str]]:
    """(what we did, file, the row, what should happen)"""
    lab = {"DATE": f"{day}T10:00:00Z", "PATIENT": patient, "ENCOUNTER": "", "CODE": HBA1C,
           "DESCRIPTION": "Hemoglobin A1c/Hemoglobin.total in Blood", "VALUE": "9.9",
           "UNITS": "%", "TYPE": "numeric"}
    stranger = "00000000-aaaa-bbbb-cccc-000000000000"
    return [
        ("HbA1c of 64 labelled % (it is mmol/mol)", "observations", lab | {"VALUE": "64"},
         "impossible_for_unit"),
        ("HbA1c of 36 mmol/mol, correctly labelled", "observations",
         lab | {"VALUE": "36", "UNITS": "mmol/mol"}, "converted"),
        ("HbA1c in mg/dL, which makes no sense", "observations", lab | {"UNITS": "mg/dL"},
         "unit_not_recognised"),
        ("Test on 30 February", "observations", lab | {"DATE": "2021-02-30T10:00:00Z"},
         "impossible_date"),
        ("Test in the year 2999", "observations", lab | {"DATE": "2999-01-01T10:00:00Z"},
         "date_in_future"),
        ("Test in 1850, before the patient was born", "observations",
         lab | {"DATE": "1850-01-01T10:00:00Z"}, "before_birth"),
        ("Lab result for an unknown patient", "observations", lab | {"PATIENT": stranger},
         "unknown_patient"),
        ("Lab result with no patient", "observations", lab | {"PATIENT": ""},
         "missing_patient_id"),
        ("Lab value left blank", "observations", lab | {"VALUE": ""}, "missing_value"),
        ("The word 'high' instead of a number", "observations", lab | {"VALUE": "high"},
         "value_not_a_number"),
        ("NaN instead of a number", "observations", lab | {"VALUE": "NaN"},
         "value_not_a_number"),
        ("A quote that never closes", "observations", f'{day},{patient},,"{HBA1C},x,9.9,%,numeric',
         "broken_row"),
        ("A row cut off halfway", "observations", f"{day},{patient}", "broken_row"),
        ("Same patient ID, different person", "patients",
         {"Id": patient, "BIRTHDATE": "2015-01-01", "FIRST": "Copy1", "LAST": "Cat1"},
         "conflicting_patient_id"),
        ("Name and SSN typed into a lab comment", "observations",
         lab | {"CODE": "75325-1", "DESCRIPTION": "Symptom", "TYPE": "text", "UNITS": "",
                "VALUE": "Call Jane Roe 999-12-3456"}, "withheld"),
    ]


def test_bad_rows(source: Path, work: Path) -> tuple[bool, Path]:
    folder, key = work / "data", work / "key"
    folder.mkdir()
    headers, patient, day = small_copy(source, folder)
    before = run(folder, work / "before", key)["research_question"]

    cases, lines = bad_rows(patient, day), {}
    for name in ingest.LAYOUT:
        path = folder / f"{name}.csv"
        with path.open(encoding="utf-8") as handle:
            line_no = sum(1 for _ in handle)
        with path.open("a", encoding="utf-8", newline="") as handle:
            for i, (_, file, row, _) in enumerate(cases):
                if file != name:
                    continue
                line_no += 1
                lines[(f"{file}.csv", line_no)] = i
                if isinstance(row, dict):
                    row = ",".join(row.get(column, "") for column in headers[name])
                handle.write(row + "\n")
    after = run(folder, work / "after", key)["research_question"]

    outcome = {i: None for i in range(len(cases))}
    with (work / "after" / "rejected_rows.csv").open(encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            if (index := lines.get((row["file"], int(row["line"])))) is not None:
                outcome[index] = row["reason"]
    dataset = Dataset(work / "after" / "clinical.duckdb")
    (converted,), = dataset.con.execute(
        "SELECT count(*) FROM observations WHERE code = ? AND value BETWEEN 5.44 AND 5.45", [HBA1C]
    ).fetchall()
    (exposed,), = dataset.con.execute(
        "SELECT count(*) FROM observations WHERE contains(text_value, 'Jane Roe')").fetchall()
    dataset.close()

    print("PART 1. Bad rows\n")
    all_good = True
    for i, (what, _, _, expected) in enumerate(cases):
        got = outcome[i]
        if got is None and expected == "converted" and converted:
            got = "converted"
        if got is None and expected == "withheld" and not exposed:
            got = "withheld"
        all_good &= got == expected
        print(f"  {'ok  ' if got == expected else 'FAIL'} {what:<46} -> {got or 'accepted'}")
    same = before == after
    print(f"\n  {'ok  ' if same else 'FAIL'} Research answer before: {before['message']}"
          f" After: {after['message']}")
    return all_good and same, work / "after" / "clinical.duckdb"


def test_nosy_questions(database: Path) -> bool:
    """Real attacks on the query step. Each one uses the group sizes in this dataset."""
    print("\nPART 2. Questions built to single someone out\n")
    dataset = Dataset(database)
    codes = [c for (c,) in dataset.con.execute(
        "SELECT code FROM conditions GROUP BY code ORDER BY count(DISTINCT patient_id), code"
    ).fetchall()]
    group = {code: dataset.cohort(Question(diagnoses=[Diagnosis(code=code)])) for code in codes}
    letters: dict[str, str] = {}
    small = range(1, MIN_GROUP)
    results = []

    def attempt(title: str, *questions: Question) -> None:
        print(f"  {title}")
        for number, question in enumerate(questions, start=1):
            answer = dataset.ask(question)
            print(f"       question {number}: {answer.message}")
        results.append(answer.status == "refused")
        print(f"  {'ok  ' if results[-1] else 'FAIL'} the last question was {answer.status}\n")

    def looks_harmless(*cohorts: int) -> bool:
        """Are the first ones answered in turn, and is the last one a group of 10 or more?"""
        guard = Guard(dataset.everyone)
        guard.released = list(dataset.guard.released)
        for cohort in cohorts[:-1]:
            if guard.refusal(cohort):
                return False
            guard.release(cohort)
        return cohorts[-1].bit_count() >= MIN_GROUP

    def has(yes: str, no: str) -> Question:
        """Letters stand for diagnoses: has("A", "B") is 'has A and does not have B'."""
        return Question(diagnoses=[Diagnosis(code=letters[x]) for x in yes]
                        + [Diagnosis(code=letters[x], exclude=True) for x in no])

    rare = next((c for c in codes if group[c].bit_count() in small), None)
    if rare:
        attempt("Ask about a rare diagnosis", Question(diagnoses=[Diagnosis(code=rare)]))

    base = load_question()
    whole = dataset.cohort(base)
    for tenth in range(58, 100):
        nudged = base.model_copy(update={"labs": [
            Lab(code=HBA1C, op=">", value=tenth / 10, after_first="metformin")]})
        inside = dataset.cohort(nudged)
        if inside.bit_count() >= MIN_GROUP and (whole & ~inside).bit_count() in small:
            attempt("Ask twice with a slightly different limit, then subtract", base, nudged)
            break

    # Two real diagnoses that enough people have, but very few have together.
    common = [c for c in codes if group[c].bit_count() >= MIN_GROUP]
    pairs = [(a, b) for a, b in combinations(common, 2)
             if (group[a] & group[b]).bit_count() in small]
    for a, b in pairs:
        in_a, in_b = group[a], group[b]
        if looks_harmless(in_a, in_b, dataset.everyone & ~in_a & ~in_b):
            letters = {"A": a, "B": b}
            attempt("Ask for A, B and 'neither', then work out who has both",
                    has("A", ""), has("B", ""), has("", "AB"))
            break

    for (a, b), c in product([*pairs, *((b, a) for a, b in pairs)], reversed(common)):
        in_a, in_b, in_c = group[a], group[b], group[c]
        cut = in_a & in_b & in_c and in_a & in_b & ~in_c
        if cut and looks_harmless(in_c, in_a, in_a & ~in_b & in_c, in_a & ~in_b & ~in_c):
            letters = {"A": a, "B": b, "C": c}
            attempt("Use C to cut the few who have A and B in two, then add up the pieces",
                    has("C", ""), has("A", ""), has("AC", "B"), has("A", "BC"))
            break

    trick = "metformin' OR '1'='1"
    attempt("Type database commands into the drug name", Question(drugs=[Drug(name=trick)]))
    dataset.close()

    try:
        Question.model_validate({"drugs": [{"name": "metformin"}], "patient_id": "P-123"})
        results.append(False)
    except ValidationError:
        results.append(True)
    print(f"  {'ok  ' if results[-1] else 'FAIL'} A question naming one patient_id is not accepted")
    return all(results)


def run_all(source: Path) -> int:
    with tempfile.TemporaryDirectory(prefix="airlock-") as folder:
        rows_ok, database = test_bad_rows(source, Path(folder))
        questions_ok = test_nosy_questions(database)
    passed = rows_ok and questions_ok
    print("\nEvery attack was stopped." if passed else "\nAt least one attack got through.")
    return 0 if passed else 1
