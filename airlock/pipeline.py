"""Runs the steps in order and publishes the result only if the release check passes."""

import json
import time
from pathlib import Path

import duckdb

from airlock import ingest, normalize, privacy, report
from airlock.query import Dataset, load_question


class LeakFound(Exception):
    """A real identifier reached the output tables, so nothing was published."""


def run(data: Path, out: Path, key_file: Path, shift: bool = True) -> dict:
    """Turn a folder of raw CSV files into a clean dataset. Returns the report."""
    started = time.perf_counter()
    key = privacy.load_key(key_file)
    out.mkdir(parents=True, exist_ok=True)
    database, draft = out / "clinical.duckdb", out / "clinical.duckdb.draft"
    draft.unlink(missing_ok=True)

    con = duckdb.connect()  # in memory: raw identifiers never reach the disk
    try:
        con.execute("SET temp_directory = ''")
        rows_read = ingest.load_folder(con, data)
        normalize.clean(con)
        privacy.build_id_maps(con, key, shift)
        con.execute(f"ATTACH '{str(draft).replace(chr(39), chr(39) * 2)}' AS safe")
        privacy_counts = privacy.write_private_tables(con)
        leaks = privacy.find_leaks(con)
        if leaks:
            raise LeakFound(
                "Nothing was published. A real identifier was found in: " + ", ".join(leaks)
            )
        result = report.collect(con, rows_read, privacy_counts, shift)
        rejected = report.rejected_rows(con)
        con.execute("DETACH safe")
    except BaseException:
        con.close()
        draft.unlink(missing_ok=True)
        raise
    con.close()

    # A new dataset starts a new list of released questions.
    (out / "released_questions.jsonl").unlink(missing_ok=True)
    draft.replace(database)
    report.write_rejected(out / "rejected_rows.csv", rejected)

    dataset = Dataset(database)
    result["research_question"] = dataset.ask(load_question()).model_dump()
    dataset.close()
    result["seconds"] = round(time.perf_counter() - started, 1)
    (out / "report.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    (out / "report.md").write_text(report.as_markdown(result), encoding="utf-8")
    return result
