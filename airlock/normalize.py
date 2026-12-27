"""Step 2: apply the cleaning rules.

Each file goes through the same two moves:
  1. `checked_*`: work out one reject reason per row (NULL means the row is fine).
  2. `good_*`: keep the fine rows. Everything else goes to `rejects` with its reason.
Repairs keep the row and are counted in `repairs`.
"""

import csv
from importlib.resources import files

import duckdb

from airlock import drugs

REFERENCE = files("airlock") / "reference"

# What each reject reason means, in words. The report prints these.
REASONS = {
    "broken_row": "Broken quotes or the wrong number of fields",
    "exact_duplicate": "Every field repeats an earlier row",
    "missing_patient_id": "No patient ID",
    "conflicting_patient_id": "Patient ID already used by a different, earlier row",
    "unknown_patient": "Patient ID is not in patients.csv",
    "missing_code": "No diagnosis, drug or test code",
    "missing_date": "No start or test date",
    "impossible_date": "Not a real calendar date, or not written year first",
    "date_in_future": "Date is after today",
    "before_birth": "Date is before the patient was born",
    "missing_value": "Lab row without a value",
    "value_not_a_number": "Numeric test with a value that is not a number",
    "unit_not_recognised": "Unit cannot be converted to the unit used for this test",
    "impossible_for_unit": "Value cannot be real in the unit written on the row",
}

MACROS = r"""
CREATE MACRO clean_date(text) AS CASE
  WHEN regexp_full_match(text,
    '\d{4}[-/]\d{2}[-/]\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?')
  THEN try_cast(replace(text[1:10], '/', '-') AS DATE) END;

-- Birthdays by the calendar. Someone born on 29 February has a birthday on 1 March
-- in years without one.
CREATE MACRO age_on(born, day) AS
  year(day) - year(born)
  - CASE WHEN (month(day), day(day)) < (month(born), day(born)) THEN 1 ELSE 0 END;
"""


def load_reference(con: duckdb.DuckDBPyConnection) -> None:
    for name in ("lab_units", "unit_aliases", "lab_splits", "drug_names"):
        with (REFERENCE / f"{name}.csv").open(encoding="utf-8", newline="") as handle:
            header, *rows = list(csv.reader(handle))
        numeric = {"factor", "offset", "written_min", "written_max"}
        columns = ", ".join(f'"{c}" {"DOUBLE" if c in numeric else "VARCHAR"}' for c in header)
        con.execute(f"CREATE TABLE ref_{name}({columns})")
        con.executemany(f"INSERT INTO ref_{name} VALUES ({', '.join('?' * len(header))})", rows)


def split_rejects(con: duckdb.DuckDBPyConnection, name: str, patient: str = "patient") -> None:
    """Move rows with a reason from checked_<name> to rejects and keep the rest as good_<name>."""
    con.execute(
        f"INSERT INTO rejects SELECT '{name}', row_no, {patient}, NULL, reason "
        f"FROM checked_{name} WHERE reason IS NOT NULL"
    )
    con.execute(
        f"CREATE TABLE good_{name} AS SELECT * EXCLUDE (reason) "
        f"FROM checked_{name} WHERE reason IS NULL"
    )


def note_repair(con: duckdb.DuckDBPyConnection, file: str, rule: str, count_sql: str) -> None:
    con.execute(f"INSERT INTO repairs SELECT '{file}', ?, ({count_sql})", [rule])


def clean_patients(con: duckdb.DuckDBPyConnection) -> None:
    con.execute("""
        CREATE TABLE checked_patients AS
        WITH parsed AS (
          SELECT *, lower(Id) AS patient,
                 clean_date(BIRTHDATE) AS parsed_birth, clean_date(DEATHDATE) AS parsed_death,
                 row_number() OVER (PARTITION BY whole_row ORDER BY row_no) AS copy_no,
                 row_number() OVER (PARTITION BY lower(Id) ORDER BY row_no) AS id_no
          FROM raw_patients
        )
        SELECT * EXCLUDE (whole_row, copy_no, id_no, parsed_birth, parsed_death),
               CASE WHEN parsed_birth <= current_date THEN parsed_birth END AS birth_date,
               CASE WHEN parsed_death <= current_date
                     AND (parsed_birth IS NULL OR parsed_death >= parsed_birth)
                    THEN parsed_death END AS death_date,
               CASE WHEN Id IS NULL THEN 'missing_patient_id'
                    WHEN copy_no > 1 THEN 'exact_duplicate'
                    WHEN id_no > 1 THEN 'conflicting_patient_id' END AS reason
        FROM parsed
    """)
    split_rejects(con, "patients")
    note_repair(
        con, "patients", "Birth date blanked: missing or impossible, so age is unknown",
        "SELECT count(*) FROM good_patients WHERE birth_date IS NULL",
    )
    note_repair(
        con, "patients", "Death date blanked: impossible, in the future or before birth",
        "SELECT count(*) FROM good_patients WHERE DEATHDATE IS NOT NULL AND death_date IS NULL",
    )


def check_events(name: str, date_column: str, extra_checks: str = "", joins: str = "",
                 extra_columns: str = "") -> str:
    """SQL shared by the three event files. The first matching reason wins."""
    return f"""
        CREATE TABLE checked_{name} AS
        WITH parsed AS (
          SELECT *, lower(PATIENT) AS patient_key, clean_date("{date_column}") AS event_date,
                 row_number() OVER (PARTITION BY whole_row ORDER BY row_no) AS copy_no
          FROM raw_{name}
        )
        SELECT e.row_no, e.patient_key AS patient, e.ENCOUNTER AS encounter, e.CODE AS code,
               e.DESCRIPTION AS label, e.event_date, p.birth_date, {extra_columns}
               CASE WHEN e.copy_no > 1 THEN 'exact_duplicate'
                    WHEN e.patient_key IS NULL THEN 'missing_patient_id'
                    WHEN p.patient IS NULL THEN 'unknown_patient'
                    WHEN e.CODE IS NULL THEN 'missing_code'
                    WHEN e."{date_column}" IS NULL THEN 'missing_date'
                    WHEN e.event_date IS NULL THEN 'impossible_date'
                    WHEN e.event_date > current_date THEN 'date_in_future'
                    WHEN e.event_date < p.birth_date THEN 'before_birth'
                    {extra_checks} END AS reason
        FROM parsed e LEFT JOIN good_patients p ON p.patient = e.patient_key {joins}
    """


def clean_conditions_and_medications(con: duckdb.DuckDBPyConnection) -> None:
    for name in ("conditions", "medications"):
        con.execute(check_events(
            name, "START",
            extra_columns="e.STOP AS stop_text, clean_date(e.STOP) AS stop_parsed,",
        ))
        split_rejects(con, name)
        # A bad stop date does not make the start date wrong, so keep the row.
        con.execute(f"ALTER TABLE good_{name} ADD COLUMN stop_date DATE")
        con.execute(f"""
            UPDATE good_{name} SET stop_date = stop_parsed
            WHERE stop_parsed >= event_date AND stop_parsed <= current_date
        """)
        note_repair(
            con, name, "Stop date blanked: impossible, in the future or before the start",
            f"SELECT count(*) FROM good_{name} WHERE stop_text IS NOT NULL AND stop_date IS NULL",
        )

    known = {
        code: (label, generic)
        for code, label, generic in con.execute(
            "SELECT code, label, generic_name FROM ref_drug_names"
        ).fetchall()
    }
    pairs = con.execute(
        "SELECT DISTINCT code, coalesce(label, '') FROM good_medications"
    ).fetchall()
    con.execute(
        "CREATE TABLE drug_lookup(code VARCHAR, label VARCHAR, generic_name VARCHAR, how VARCHAR)"
    )
    if pairs:
        con.executemany(
            "INSERT INTO drug_lookup VALUES (?, ?, ?, ?)",
            [(code, label, *drugs.resolve(label, known.get(code))) for code, label in pairs],
        )
    for how, rule in (
        ("reference", "Drug name set from its RxNorm code"),
        ("read_from_label", "Drug name read from the label: code not in our reference list"),
        ("code_label_conflict", "Drug name read from the label: the code means another drug"),
    ):
        note_repair(
            con, "medications", rule,
            "SELECT count(*) FROM good_medications m JOIN drug_lookup d "
            f"ON d.code = m.code AND d.label = coalesce(m.label, '') WHERE d.how = '{how}'",
        )
    note_repair(
        con, "medications", "Drug name follows the label: RxNorm gives this code to another drug",
        "SELECT count(*) FROM good_medications m JOIN ref_drug_names r USING (code, label) "
        "WHERE r.source <> 'RxNorm'",
    )


def clean_observations(con: duckdb.DuckDBPyConnection) -> None:
    # 1. One spelling per unit, and one code per meaning.
    con.execute("""
        CREATE TABLE obs_units AS
        SELECT o.row_no, coalesce(s.new_code, o.CODE) AS lab_code,
               coalesce(a.unit, nullif(o.UNITS, 'null')) AS unit,
               CASE WHEN isfinite(try_cast(o.VALUE AS DOUBLE)) THEN try_cast(o.VALUE AS DOUBLE)
               END AS number,
               coalesce(lower(o.TYPE) = 'numeric', try_cast(o.VALUE AS DOUBLE) IS NOT NULL)
                 OR o.CODE IN (SELECT code FROM ref_lab_units) AS is_numeric
        FROM raw_observations o
        LEFT JOIN ref_unit_aliases a ON a.written = lower(o.UNITS)
        LEFT JOIN ref_lab_splits s ON s.code = o.CODE AND s.label = o.DESCRIPTION
    """)
    # 2. Tests without a conversion rule use their most common unit.
    con.execute("""
        CREATE TABLE usual_unit AS
        SELECT lab_code, arg_max(unit, (n, unit)) AS unit FROM (
          SELECT lab_code, unit, count(*) AS n FROM obs_units
          WHERE is_numeric AND unit IS NOT NULL GROUP BY ALL
        ) GROUP BY lab_code
    """)
    # 3. Pick the conversion whose unit matches and whose range fits the written value.
    con.execute("""
        CREATE TABLE obs_values AS
        SELECT u.row_no, u.lab_code, u.is_numeric, u.number, r.label_problem,
               round(u.number * coalesce(r.factor, 1) + coalesce(r."offset", 0), 4) AS value,
               CASE WHEN u.is_numeric
                    THEN coalesce(r.canonical_unit, u.unit) END AS final_unit,
               coalesce(r.factor <> 1 OR r.label_problem <> '', FALSE) AS converted,
               CASE WHEN NOT u.is_numeric THEN NULL
                    WHEN u.number IS NULL THEN 'value_not_a_number'
                    WHEN has_rule.code IS NOT NULL AND r.code IS NOT NULL THEN NULL
                    WHEN has_rule.code IS NOT NULL AND EXISTS (
                      SELECT 1 FROM ref_lab_units x
                      WHERE x.code = u.lab_code AND x.unit = u.unit) THEN 'impossible_for_unit'
                    WHEN has_rule.code IS NOT NULL OR u.unit IS DISTINCT FROM d.unit
                      THEN 'unit_not_recognised' END AS unit_reason
        FROM obs_units u
        LEFT JOIN usual_unit d ON d.lab_code = u.lab_code
        LEFT JOIN (SELECT DISTINCT code FROM ref_lab_units) has_rule ON has_rule.code = u.lab_code
        LEFT JOIN ref_lab_units r ON r.code = u.lab_code AND r.unit = u.unit
              AND u.number BETWEEN r.written_min AND r.written_max
    """)
    con.execute(check_events(
        "observations", "DATE",
        extra_checks="WHEN e.VALUE IS NULL THEN 'missing_value' ELSE v.unit_reason",
        joins="JOIN obs_values v ON v.row_no = e.row_no",
        extra_columns=(
            "v.lab_code, v.is_numeric, v.value, v.final_unit, v.converted, v.label_problem, "
            "e.UNITS AS unit_text, e.VALUE AS value_text,"
        ),
    ))
    split_rejects(con, "observations")
    note_repair(
        con, "observations", "Unit spelling made the same (such as K/uL and 10*3/uL)",
        "SELECT count(*) FROM good_observations o JOIN ref_unit_aliases a "
        "ON a.written = lower(o.unit_text) WHERE a.unit <> o.unit_text",
    )
    note_repair(
        con, "observations", "Value converted to the usual unit for its test",
        "SELECT count(*) FROM good_observations WHERE converted AND label_problem = ''",
    )
    problems = con.execute(
        "SELECT DISTINCT lab, label_problem, code, unit FROM ref_lab_units "
        "WHERE label_problem <> '' ORDER BY lab"
    ).fetchall()
    for lab, problem, code, unit in problems:
        con.execute(
            "INSERT INTO repairs SELECT 'observations', ?, count(*) FROM good_observations o "
            "LEFT JOIN ref_unit_aliases a ON a.written = lower(o.unit_text) "
            "WHERE o.code = ? AND o.label_problem = ? AND coalesce(a.unit, o.unit_text) = ?",
            [f"{lab}: {problem}", code, problem, unit],
        )
    note_repair(
        con, "observations", "Urine odor given its own code: it shared one with urine appearance",
        "SELECT count(*) FROM good_observations WHERE lab_code <> code",
    )


def clean(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(MACROS)
    con.execute("CREATE TABLE repairs(file VARCHAR, rule VARCHAR, rows_affected BIGINT)")
    load_reference(con)
    clean_patients(con)
    clean_conditions_and_medications(con)
    clean_observations(con)
