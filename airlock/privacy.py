"""Step 3: remove identity.

- Every patient and visit ID becomes a made-up ID: HMAC-SHA256 with a secret key. The same
  patient always gets the same made-up ID, and nobody can recompute it without the key.
- Names, addresses, SSN, driving licence, passport and birth date are not carried over at all.
- All dates of one patient move by the same secret number of days.
- Ages are worked out before the dates move, so moving them cannot change an age.
"""

import hashlib
import hmac
import secrets
from pathlib import Path

import duckdb
import pyarrow as pa

MIN_GROUP = 10
MAX_SHIFT_DAYS = 365
WITHHELD = "[withheld: rare text]"


def load_key(path: Path) -> bytes:
    """Read the secret key, or make one on the first run."""
    if path.exists():
        key = bytes.fromhex(path.read_text(encoding="ascii").strip())
        if len(key) < 32:
            raise ValueError(f"{path} must hold at least 32 bytes written as hex")
        return key
    path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(32)
    path.write_text(key.hex(), encoding="ascii")
    path.chmod(0o600)
    return key


def digest(key: bytes, kind: str, value: str) -> bytes:
    return hmac.new(key, f"{kind}:{value}".encode(), hashlib.sha256).digest()


def made_up_id(key: bytes, kind: str, value: str) -> str:
    return f"{kind[0].upper()}-{digest(key, kind, value).hex()[:20]}"


def shift_days(key: bytes, patient: str) -> int:
    """A number from -365 to 365 that is never 0 and never changes for one patient."""
    number = int.from_bytes(digest(key, "shift", patient)[:8], "big") % (2 * MAX_SHIFT_DAYS)
    days = number - MAX_SHIFT_DAYS
    return days if days < 0 else days + 1


def build_id_maps(con: duckdb.DuckDBPyConnection, key: bytes, shift: bool) -> None:
    con.execute("CREATE TABLE patient_map(patient VARCHAR, patient_id VARCHAR, shift INTEGER)")
    con.execute("CREATE TABLE visit_map(encounter VARCHAR, visit_id VARCHAR)")
    patients = [p for (p,) in con.execute(
        "SELECT patient FROM good_patients UNION "
        "SELECT raw_patient FROM rejects WHERE raw_patient IS NOT NULL"
    ).fetchall()]
    visits = [v for (v,) in con.execute(
        "SELECT encounter FROM good_conditions UNION SELECT encounter FROM good_medications "
        "UNION SELECT encounter FROM good_observations"
    ).fetchall() if v is not None]
    insert_columns(con, "patient_map", [
        patients,
        [made_up_id(key, "patient", p) for p in patients],
        [shift_days(key, p) if shift else 0 for p in patients],
    ])
    insert_columns(con, "visit_map", [visits, [made_up_id(key, "visit", v) for v in visits]])


def insert_columns(con: duckdb.DuckDBPyConnection, table: str, columns: list[list]) -> None:
    if columns[0]:
        names = [f"c{i}" for i in range(len(columns))]
        con.register("batch", pa.table(dict(zip(names, columns, strict=True))))
        con.execute(f"INSERT INTO {table} SELECT * FROM batch")
        con.unregister("batch")


def write_private_tables(con: duckdb.DuckDBPyConnection) -> dict[str, int]:
    """Create the four output tables in the attached database `safe`."""
    # The usual label per code. A stray label with a name typed into it never wins.
    for name, code in (("conditions", "code"), ("medications", "code"),
                       ("observations", "lab_code")):
        con.execute(f"""
            CREATE TABLE label_{name} AS
            SELECT {code} AS code, arg_max(label, (n, label)) AS label FROM (
              SELECT {code}, label, count(DISTINCT patient) AS n
              FROM good_{name} WHERE label IS NOT NULL GROUP BY ALL
            ) GROUP BY {code}
        """)
    con.execute(f"""
        CREATE TABLE shared_text AS
        SELECT lab_code, value_text FROM good_observations WHERE NOT is_numeric
        GROUP BY ALL HAVING count(DISTINCT patient) >= {MIN_GROUP}
    """)
    con.execute(f"""
        CREATE TABLE safe.patients AS
        SELECT m.patient_id, p.GENDER AS gender,
               CASE WHEN g.n >= {MIN_GROUP} THEN p.RACE ELSE 'withheld' END AS race,
               CASE WHEN g.n >= {MIN_GROUP} THEN p.ETHNICITY ELSE 'withheld' END AS ethnicity,
               p.death_date + m.shift AS death_date
        FROM good_patients p JOIN patient_map m USING (patient)
        LEFT JOIN (SELECT GENDER, RACE, ETHNICITY, count(*) AS n FROM good_patients GROUP BY ALL) g
          ON (g.GENDER, g.RACE, g.ETHNICITY) IS NOT DISTINCT FROM (p.GENDER, p.RACE, p.ETHNICITY)
        ORDER BY m.patient_id
    """)
    # Ages above 89 are stored as 90: very old patients are easy to recognise.
    # An unknown age must stay empty. least(NULL, 90) would be 90, so it cannot be used here.
    exact_age = "age_on(e.birth_date, e.event_date)"
    age = f"(CASE WHEN {exact_age} > 90 THEN 90 ELSE {exact_age} END)::INTEGER"
    con.execute(f"""
        CREATE TABLE safe.conditions AS
        SELECT m.patient_id, v.visit_id, e.event_date + m.shift AS start_date,
               e.stop_date + m.shift AS stop_date, e.code, l.label AS name,
               {age} AS age_at_start
        FROM good_conditions e JOIN patient_map m USING (patient)
        LEFT JOIN visit_map v USING (encounter) LEFT JOIN label_conditions l ON l.code = e.code
        ORDER BY m.patient_id, start_date, e.code
    """)
    con.execute(f"""
        CREATE TABLE safe.medications AS
        SELECT m.patient_id, v.visit_id, e.event_date + m.shift AS start_date,
               e.stop_date + m.shift AS stop_date, e.code, d.generic_name,
               l.label, {age} AS age_at_start
        FROM good_medications e JOIN patient_map m USING (patient)
        JOIN drug_lookup d ON d.code = e.code AND d.label = coalesce(e.label, '')
        LEFT JOIN visit_map v USING (encounter) LEFT JOIN label_medications l ON l.code = e.code
        ORDER BY m.patient_id, start_date, e.code
    """)
    con.execute(f"""
        CREATE TABLE safe.observations AS
        SELECT m.patient_id, v.visit_id, e.event_date + m.shift AS test_date,
               e.lab_code AS code, l.label AS name,
               CASE WHEN e.is_numeric THEN e.value END AS value,
               e.final_unit AS unit,
               CASE WHEN e.is_numeric THEN NULL WHEN t.value_text IS NULL THEN '{WITHHELD}'
                    ELSE e.value_text END AS text_value,
               {age} AS age_at_test
        FROM good_observations e JOIN patient_map m USING (patient)
        LEFT JOIN visit_map v USING (encounter)
        LEFT JOIN label_observations l ON l.code = e.lab_code
        LEFT JOIN shared_text t ON t.lab_code = e.lab_code AND t.value_text = e.value_text
        ORDER BY m.patient_id, test_date, e.lab_code
    """)

    def one(sql: str) -> int:
        return con.execute(sql).fetchall()[0][0]

    return {
        "Made-up patient IDs": one("SELECT count(*) FROM safe.patients"),
        "Made-up visit IDs": one("SELECT count(*) FROM visit_map"),
        "Rare text results withheld": one(
            f"SELECT count(*) FROM safe.observations WHERE text_value = '{WITHHELD}'"),
        "Patients with a rare race and ethnicity mix withheld": one(
            "SELECT count(*) FROM safe.patients WHERE race = 'withheld'"),
        "Rows with an age above 89 grouped as 90": sum(
            one(f"SELECT count(*) FROM good_{t} WHERE age_on(birth_date, event_date) >= 90")
            for t in ("conditions", "medications", "observations")),
    }


def find_leaks(con: duckdb.DuckDBPyConnection) -> list[str]:
    """Release check: look for real identifiers in every text column we are about to publish.

    Returns the columns that contain one. It never returns the identifier itself.
    """
    con.execute("""
        CREATE OR REPLACE TABLE secrets AS
        SELECT DISTINCT lower(item) AS item FROM (
          SELECT unnest([Id, SSN, DRIVERS, PASSPORT, ADDRESS, FIRST || ' ' || LAST]) AS item
          FROM raw_patients
          UNION ALL
          -- A bare name counts only if it cannot be an ordinary word: 'White' is also a cell.
          SELECT unnest(list_filter([FIRST, LAST, MAIDEN], lambda n: regexp_matches(n, '\\d')))
          FROM raw_patients
          UNION ALL SELECT PATIENT FROM raw_conditions UNION ALL SELECT PATIENT FROM raw_medications
          UNION ALL SELECT PATIENT FROM raw_observations
          UNION ALL SELECT encounter FROM visit_map
        ) WHERE length(item) >= 5
    """)
    # Shapes that are identifiers wherever they come from: a UUID or a US SSN.
    shapes = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|\b\d{3}-\d{2}-\d{4}\b"
    leaks = []
    columns = con.execute("""
        SELECT table_name, column_name FROM duckdb_columns()
        WHERE database_name = 'safe' AND data_type = 'VARCHAR'
        ORDER BY ALL
    """).fetchall()
    for table, column in columns:
        con.execute(
            f"CREATE OR REPLACE TEMP TABLE texts AS SELECT DISTINCT lower({column}) AS text "
            f"FROM safe.{table} WHERE {column} IS NOT NULL"
        )
        found = con.execute(
            "SELECT EXISTS (SELECT 1 FROM texts JOIN secrets ON text = item) "
            "OR EXISTS (SELECT 1 FROM texts WHERE regexp_matches(text, ?))", [shapes]
        ).fetchall()[0][0]
        if not found and not column.endswith("_id"):  # free text: also search inside it
            found = con.execute(
                "SELECT EXISTS (SELECT 1 FROM texts JOIN secrets ON contains(text, item))"
            ).fetchall()[0][0]
        if found:
            leaks.append(f"{table}.{column}")
    return leaks
