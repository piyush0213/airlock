"""Step 1: read the four CSV files into an in-memory store.

Every physical line is parsed on its own. That way one broken quote can spoil one row,
never the thousands of rows after it. Nothing raw is written to disk.
"""

import csv
from collections.abc import Iterator
from pathlib import Path

import duckdb
import pyarrow as pa

# Only these columns are read. Anything extra in a file is ignored, so a new identifying
# column in another folder cannot slip through.
LAYOUT = {
    "patients": (
        "Id BIRTHDATE DEATHDATE SSN DRIVERS PASSPORT FIRST LAST MAIDEN ADDRESS "
        "RACE ETHNICITY GENDER"
    ).split(),
    "conditions": "START STOP PATIENT ENCOUNTER CODE DESCRIPTION".split(),
    "medications": "START STOP PATIENT ENCOUNTER CODE DESCRIPTION".split(),
    "observations": "DATE PATIENT ENCOUNTER CODE DESCRIPTION VALUE UNITS TYPE".split(),
}
CHUNK_ROWS = 200_000


class LayoutError(Exception):
    """The folder does not have the four files or columns we need."""


def parse_line(line: str) -> list[str] | None:
    """Split one CSV line. Returns None when its quotes are broken."""
    line = line.rstrip("\r\n")
    if '"' not in line:
        return line.split(",")
    try:
        return next(csv.reader([line], strict=True))
    except (csv.Error, StopIteration):
        return None


def read_file(path: Path, wanted: list[str], broken: list[tuple]) -> Iterator[pa.Table]:
    """Yield chunks of one file. Rows with the wrong number of fields go to `broken`.

    `whole_row` is a fingerprint of every field, including the ones we drop. Two rows are an
    exact repeat only if the complete original rows match.
    """
    with path.open(encoding="utf-8-sig", errors="replace", newline="\n") as handle:
        header = [name.strip().upper() for name in parse_line(handle.readline()) or []]
        missing = [name for name in wanted if name.upper() not in header]
        if missing:
            raise LayoutError(f"{path.name} is missing column(s): {', '.join(missing)}")
        positions = [header.index(name.upper()) for name in wanted]

        rows: list[tuple] = []
        for row_no, line in enumerate(handle, start=2):  # line 1 is the header
            if not line.strip():
                continue
            fields = parse_line(line)
            if fields is None or len(fields) != len(header):
                broken.append((path.stem, row_no))
                continue
            whole_row = "\x1f".join(field.strip() for field in fields)
            rows.append((row_no, whole_row, *(fields[i].strip() or None for i in positions)))
            if len(rows) == CHUNK_ROWS:
                yield to_table(rows, wanted)
                rows = []
        yield to_table(rows, wanted)


def to_table(rows: list[tuple], wanted: list[str]) -> pa.Table:
    schema = pa.schema(
        [("row_no", pa.int64()), ("whole_row", pa.string())] + [(c, pa.string()) for c in wanted]
    )
    columns = list(zip(*rows, strict=True)) if rows else [[] for _ in schema]
    return pa.table(
        [pa.array(c, type=f.type) for c, f in zip(columns, schema, strict=True)], schema=schema
    )


def load_folder(con: duckdb.DuckDBPyConnection, folder: Path) -> dict[str, int]:
    """Fill raw_patients, raw_conditions, raw_medications and raw_observations.

    Returns the number of data rows read per file, broken ones included.
    """
    absent = [f"{name}.csv" for name in LAYOUT if not (folder / f"{name}.csv").is_file()]
    if absent:
        raise LayoutError(f"{folder} does not contain: {', '.join(absent)}")

    con.execute(
        "CREATE TABLE rejects(file VARCHAR, row_no BIGINT, raw_patient VARCHAR, "
        "column_name VARCHAR, reason VARCHAR)"
    )
    rows_read = {}
    for name, wanted in LAYOUT.items():
        columns = ", ".join(f'"{c}" VARCHAR' for c in wanted)
        con.execute(f"CREATE TABLE raw_{name}(row_no BIGINT, whole_row VARCHAR, {columns})")
        broken: list[tuple] = []
        for chunk in read_file(folder / f"{name}.csv", wanted, broken):
            con.register("chunk", chunk)
            con.execute(f"INSERT INTO raw_{name} SELECT * FROM chunk")
            con.unregister("chunk")
        for file, row_no in broken:
            con.execute(
                "INSERT INTO rejects VALUES (?, ?, NULL, NULL, 'broken_row')", [file, row_no]
            )
        loaded = con.execute(f"SELECT count(*) FROM raw_{name}").fetchall()[0][0]
        rows_read[name] = loaded + len(broken)
    return rows_read
