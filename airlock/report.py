"""Explains what the pipeline did: every rule and how many rows it touched."""

import csv
from pathlib import Path

import duckdb

from airlock.normalize import REASONS
from airlock.privacy import MIN_GROUP

FILES = ("patients", "conditions", "medications", "observations")


def rejected_rows(con: duckdb.DuckDBPyConnection) -> list[tuple]:
    """One line per removed row. It points at the raw file but repeats none of its content."""
    return con.execute("""
        SELECT r.file || '.csv', r.row_no, r.reason, m.patient_id
        FROM rejects r LEFT JOIN patient_map m ON m.patient = lower(r.raw_patient)
        ORDER BY r.file, r.row_no
    """).fetchall()


def write_rejected(path: Path, rows: list[tuple]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(["file", "line", "reason", "explanation", "patient_id"])
        for file, line, reason, patient_id in rows:
            writer.writerow([file, line, reason, REASONS[reason], patient_id or ""])


def collect(con: duckdb.DuckDBPyConnection, rows_read: dict[str, int],
            privacy_counts: dict[str, int], shift: bool) -> dict:
    def pairs(sql: str) -> list[tuple]:
        return con.execute(sql).fetchall()

    kept = {name: pairs(f"SELECT count(*) FROM safe.{name}")[0][0] for name in FILES}
    removed = {name: 0 for name in FILES} | dict(
        pairs("SELECT file, count(*) FROM rejects GROUP BY file")
    )
    for name in FILES:  # nothing may disappear without a reason
        if rows_read[name] != kept[name] + removed[name]:
            raise RuntimeError(f"{name}: rows read do not equal rows kept plus rows removed")

    late = "SELECT count(*) FROM good_{0} e JOIN good_patients p USING (patient) " \
           "WHERE e.event_date > p.death_date"
    return {
        "files": [
            {"file": f"{n}.csv", "read": rows_read[n], "removed": removed[n], "kept": kept[n]}
            for n in FILES
        ],
        "removed": [
            {"file": f"{file}.csv", "reason": reason, "explanation": REASONS[reason], "rows": rows}
            for file, reason, rows in pairs(
                "SELECT file, reason, count(*) FROM rejects GROUP BY ALL ORDER BY ALL")
        ],
        "repaired": [
            {"file": f"{file}.csv", "rule": rule, "rows": rows}
            for file, rule, rows in pairs("SELECT * FROM repairs WHERE rows_affected > 0")
        ],
        "kept_but_unusual": [
            {"note": f"{n}.csv rows dated after the patient's death", "rows": rows}
            for n in ("conditions", "medications", "observations")
            if (rows := pairs(late.format(n))[0][0])
        ],
        "privacy": {
            what: count if count == 0 or count >= MIN_GROUP else f"fewer than {MIN_GROUP}"
            for what, count in privacy_counts.items()
        },
        "dates_shifted": shift,
        "leak_check": "passed",
    }


def as_markdown(result: dict) -> str:
    def table(headers: list[str], rows: list[list]) -> list[str]:
        cells = [[f"{c:,}" if isinstance(c, int) else str(c) for c in row] for row in rows]
        return ["| " + " | ".join(r) + " |" for r in [headers, ["---"] * len(headers), *cells]]

    lines = ["# Pipeline report", "", f"**Research question:** "
             f"{result['research_question']['message']}", "", "## Rows", ""]
    lines += table(["File", "Read", "Removed", "Kept"], [list(f.values()) for f in result["files"]])
    lines += ["", "## Removed rows", ""]
    lines += table(["File", "Reason", "Rows"],
                   [[r["file"], r["explanation"], r["rows"]] for r in result["removed"]])
    lines += ["", "Each one is listed with its line number in `rejected_rows.csv`.",
              "", "## Repaired rows (kept)", ""]
    lines += table(["File", "Rule", "Rows"],
                   [[r["file"], r["rule"], r["rows"]] for r in result["repaired"]])
    if result["kept_but_unusual"]:
        lines += ["", "## Kept, but worth knowing", ""]
        lines += table(["Note", "Rows"], [[r["note"], r["rows"]]
                                          for r in result["kept_but_unusual"]])
    lines += ["", "## Privacy", ""]
    lines += table(["What", "Count"], [[k, v] for k, v in result["privacy"].items()])
    shifted = "yes" if result["dates_shifted"] else "NO"
    lines += ["", f"Dates shifted: {shifted}. Leak check: {result['leak_check']}. "
              f"Run time: {result['seconds']} s.", ""]
    return "\n".join(lines)
