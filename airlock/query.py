"""Step 4: count patients. This module is the only way to ask the clean dataset a question.

A question is a list of filters. Every filter becomes a set of patients, the sets are combined
with AND, and only the size of the result can leave, if the guard allows it.
"""

import json
import threading
from importlib.resources import files
from pathlib import Path
from typing import Annotated, Literal

import duckdb
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from airlock.guard import Guard
from airlock.privacy import MIN_GROUP

Code = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
DrugName = Annotated[Code, StringConstraints(to_lower=True)]
Age = Annotated[int, Field(ge=0, le=89)]
OPERATORS = {">": ">", ">=": ">=", "<": "<", "<=": "<="}

REFUSALS = {
    "small_group": f"Refused: fewer than {MIN_GROUP} patients match, or none do.",
    "subtraction": (
        "Refused: together with answers already given, this count could be used to work out "
        f"a group of fewer than {MIN_GROUP} patients."
    ),
}


class Filter(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a misspelt field is an error, not ignored
    exclude: bool = False


class Diagnosis(Filter):
    code: Code = Field(description="SNOMED code")


class Drug(Filter):
    name: DrugName = Field(description="Generic name, such as metformin")
    min_age_at_first: Age | None = None


class Lab(Filter):
    code: Code = Field(description="LOINC code")
    op: Literal[">", ">=", "<", "<="]
    value: float = Field(allow_inf_nan=False)
    after_first: DrugName | None = Field(
        default=None, description="Only tests on a later day than the first dose of this drug"
    )


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid")
    diagnoses: list[Diagnosis] = Field(default=[], max_length=5)
    drugs: list[Drug] = Field(default=[], max_length=5)
    labs: list[Lab] = Field(default=[], max_length=5)

    @model_validator(mode="after")
    def has_a_filter(self):
        if not (self.diagnoses or self.drugs or self.labs):
            raise ValueError("Add at least one diagnosis, drug or lab filter")
        return self

    def same_as(self) -> str:
        """Text that is equal for two ways of writing one question, such as another order."""
        filters = [*self.diagnoses, *self.drugs, *self.labs]
        return " and ".join(sorted({f.model_dump_json() for f in filters}))


class Answer(BaseModel):
    status: Literal["answered", "refused"]
    patients: int | None = None
    reason: str | None = None
    message: str


def load_question(path: Path | None = None) -> Question:
    """Read a question from a JSON file. Without a path, the hackathon's research question."""
    source = path or files("airlock") / "questions" / "metformin_hba1c.json"
    return Question.model_validate(json.loads(source.read_text(encoding="utf-8"))["question"])


# A combination drug is stored as "donepezil / memantine", so match any of its parts.
TAKES_DRUG = "list_contains(string_split(generic_name, ' / '), ?)"


class Dataset:
    """The clean dataset plus the memory of what has been released from it."""

    def __init__(self, database: Path):
        self.con = duckdb.connect(str(database), read_only=True)
        ids = self.con.execute("SELECT patient_id FROM patients ORDER BY patient_id").fetchall()
        self.position = {patient_id: i for i, (patient_id,) in enumerate(ids)}
        self.everyone = (1 << len(ids)) - 1
        self.guard = Guard(self.everyone)
        self.lock = threading.Lock()
        # Every released question is written to this file, so the memory survives a restart and
        # `airlock ask` and `airlock serve` share it.
        self.ledger = database.with_name("released_questions.jsonl")
        self.answered: list[str] = []
        self._read_ledger()

    def close(self) -> None:
        self.con.close()

    def _read_ledger(self) -> None:
        """Take in the released questions we have not seen yet, from this program or another."""
        if self.ledger.exists():
            lines = self.ledger.read_text(encoding="utf-8").splitlines()
            for line in lines[len(self.answered):]:
                question = Question.model_validate_json(line)
                self.guard.release(self.cohort(question))
                self.answered.append(question.same_as())

    def ask(self, question: Question) -> Answer:
        with self.lock:
            self._read_ledger()
            cohort = self.cohort(question)
            if question.same_as() not in self.answered:
                if reason := self.guard.refusal(cohort):
                    return Answer(status="refused", reason=reason, message=REFUSALS[reason])
                with self.ledger.open("a", encoding="utf-8") as handle:
                    handle.write(question.model_dump_json() + "\n")
                self._read_ledger()
            count = cohort.bit_count()
            return Answer(status="answered", patients=count, message=f"{count} patients match.")

    def cohort(self, question: Question) -> int:
        """The matching patients as a set of bits. Never returned to a caller of the API."""
        result = self.everyone
        for item in [*question.diagnoses, *question.drugs, *question.labs]:
            matches = self._matches(item)
            result &= ~matches if item.exclude else matches
        return result

    def _matches(self, item: Filter) -> int:
        if isinstance(item, Diagnosis):
            sql = "SELECT DISTINCT patient_id FROM conditions WHERE code = ?"
            values = [item.code]
        elif isinstance(item, Drug):
            sql = f"""SELECT patient_id FROM medications WHERE {TAKES_DRUG} GROUP BY patient_id
                      HAVING ? IS NULL OR arg_min(age_at_start, start_date) >= ?"""
            values = [item.name, item.min_age_at_first, item.min_age_at_first]
        elif item.after_first is None:
            sql = f"""SELECT DISTINCT patient_id FROM observations
                      WHERE code = ? AND value {OPERATORS[item.op]} ?"""
            values = [item.code, item.value]
        else:
            sql = f"""WITH first_dose AS (
                        SELECT patient_id, min(start_date) AS day FROM medications
                        WHERE {TAKES_DRUG} GROUP BY patient_id)
                      SELECT DISTINCT o.patient_id FROM observations o
                      JOIN first_dose f ON f.patient_id = o.patient_id AND o.test_date > f.day
                      WHERE o.code = ? AND o.value {OPERATORS[item.op]} ?"""
            values = [item.after_first, item.code, item.value]
        bits = 0
        for (patient_id,) in self.con.cursor().execute(sql, values).fetchall():
            bits |= 1 << self.position[patient_id]
        return bits

    def catalog(self) -> dict[str, list[dict]]:
        """Codes a researcher can ask about. Rare ones are left out: their name is a clue."""
        def rows(sql: str) -> list[dict]:
            cursor = self.con.cursor().execute(sql)
            names = [column[0] for column in cursor.description]
            return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]

        enough = f"HAVING count(DISTINCT patient_id) >= {MIN_GROUP}"
        return {
            "diagnoses": rows(f"SELECT code, any_value(name) AS name FROM conditions "
                              f"GROUP BY code {enough} ORDER BY name"),
            "drugs": rows(f"""SELECT name FROM (
                                SELECT patient_id, unnest(string_split(generic_name, ' / ')) AS name
                                FROM medications) GROUP BY name {enough} ORDER BY name"""),
            "labs": rows(f"SELECT code, any_value(name) AS name, any_value(unit) AS unit "
                         f"FROM observations WHERE value IS NOT NULL "
                         f"GROUP BY code {enough} ORDER BY name"),
        }
