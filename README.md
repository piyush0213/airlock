# Airlock

Raw patient CSV files go in. One clean dataset without identities comes out. Researchers can count
patients in it, but never see one, and cannot get there by combining several counts.

**Research question:** how many patients aged 18 or over when they started metformin, with type 2
diabetes, had at least one HbA1c above 5.7% after their first metformin date?
**Answer: 66.** A separate script that shares no code with the pipeline gets the same number.

![The query page answering the research question and refusing a follow-up](docs/screenshot.png)

## Run it

You need Python 3.11 or newer and the four files `patients.csv`, `conditions.csv`,
`medications.csv` and `observations.csv` in one folder.

```
git clone https://github.com/piyush0213/airlock
cd airlock
pip install .
airlock run --data path/to/folder
```

About 1.9 million rows take around 20 seconds on a laptop. The result is in `out/`:

| File | What it is |
| --- | --- |
| `clinical.duckdb` | The clean, private dataset |
| `report.md`, `report.json` | Every rule and how many rows it touched |
| `rejected_rows.csv` | Every removed row: file, line number and reason. No content and no made-up ID, because next to a line number that ID would point to a real patient |

Then:

```
airlock ask                              # the research question again
airlock ask my_question.json             # your own question
airlock serve                            # web page and API on http://127.0.0.1:8000
airlock attack --data path/to/folder     # bad rows and nosy questions, see below
python scripts/independent_check.py path/to/folder
```

For the tests: `pip install -e ".[dev]"`, then `pytest -n auto`. They use invented patients only, and
run on Linux, Windows and Mac with every push.

## How it works

```mermaid
flowchart LR
  A[4 CSV files] --> B[ingest.py<br>read line by line]
  B --> C[normalize.py<br>dates, drugs, units, duplicates]
  C --> D[privacy.py<br>made-up IDs, shifted dates]
  D --> E{Leak check}
  E -->|clean| F[(clinical.duckdb)]
  E -->|identifier found| X[Nothing is published]
  F --> G[query.py + guard.py<br>counts only]
  C --> R[rejected_rows.csv]
```

Raw data stays in memory. The run stops if rows read is not exactly rows kept plus rows removed.

## Cleaning rules

The counts are from the hackathon data. `report.md` has them for any folder.

| Rule | Rows | Why |
| --- | ---: | --- |
| Remove a row when every original field repeats an earlier row | 1,249 | A copy adds no information |
| Convert total protein labelled g/dL that is really g/L | 12,773 | The values are 60 to 80. Nobody has 70 g/dL of protein |
| Relabel globulin written as g/L that is really g/dL | 12,773 | The values are 2 to 3.5, which is normal only in g/dL |
| Use one unit for eGFR | 14,640 | The LOINC code already means "per 1.73 m2" |
| Use one spelling per unit, such as `K/uL` and `10*3/uL` | 59 | They mean the same |
| Give urine odor its own code | 4,733 | It shared one code with urine appearance |
| Name drugs by RxNorm code, such as `metformin` | 371,210 | One drug has many labels |
| Trust the label over code 833036 | 175 | The label says captopril, but RxNorm gives that code to an opioid |
| Blank a stop date that is before the start | 70 | The start can still be right, so the row stays |

Rows are removed, with a reason, when they have broken quotes, no patient ID, an unknown patient, an
impossible or future date, a date before birth, a missing or non-numeric value, an unknown unit, or
a value that is impossible in its unit. A field with a line break inside it counts as broken. An HbA1c of "64 %" is removed and not guessed to be
mmol/mol. A correctly labelled mmol/mol value is converted.

Kept on purpose: 93 medication rows that match an earlier one except for visit or cost, and rows
dated after death (141 medication, 2,081 lab), which are mostly cause-of-death records.

**Choices in the research question.** "After" means a later calendar day, because a test on the day
of the first dose cannot show its effect. Dates are used as written in the files. The diabetes
diagnosis can have any date.

**Other folders.** Nothing in the code depends on these patients. `tests/test_other_folders.py`
invents messy folders (shuffled and extra columns, mixed date styles, copies, blanks, broken lines,
wrong units) and checks that the pipeline and the separate script get the same answer on each.

## Privacy

- **IDs.** Patient and visit IDs become HMAC-SHA256 codes. They stay the same between runs with the
  same key. The key is made on the first run in `secrets/`, which git ignores.
- **Dropped.** Names, addresses, SSN, licence, passport and birth date never reach the output. Only
  listed columns are read, so an unexpected extra column cannot slip through.
- **Dates.** All dates of one patient move by the same secret number of days, 1 to 365 in either
  direction. Ages are calculated first. The answer is 66 with and without shifting.
- **Time of day.** Dropped. In this data, a patient's most common test time is unique to 1,527 of
  3,539 patients, so it works like a fingerprint.
- **Rare things.** Ages above 89 become 90. Text results shared by fewer than 10 patients are
  withheld, and so are rare mixes of gender, race and ethnicity.
- **Leak check.** Before publishing, every text column is searched for the real IDs, names and
  addresses. One hit and nothing is published.

### Several questions that together reveal one person

Refusing counts under 10 is not enough. Ask "how many have diabetes?", then "how many have diabetes
and do not take drug X?", subtract, and you may have learned about one patient.

`guard.py` remembers every answer it has given. Before a new one it asks: *could these counts now be
added and subtracted to give the exact size of a group of 1 to 9 patients?*

1. Refuse if fewer than 10 patients match. Zero gets the same reply, because "nobody" is also a fact.
   For the same reason, refuse a new question that matches exactly the same patients as an old one.
2. Split all patients into blocks that the released counts cannot tell apart, biggest first.
3. Row reduce the counts. What is left over at the bottom are the mixes in which every big block
   cancels out. If any of them is a group under 10, made of one block or several, refuse.

A small example, with 6 patients who have both A and B. Every answer below is 10 or more:

| Question | Count |
| --- | ---: |
| Has A | 60 |
| Has A, not B, has C | 27 |
| Has A, not B, not C | refused, because 60 - 27 - 27 = 6 |

The total number of patients counts as already known. The list of answers survives a restart and is
shared by everyone, also between `airlock ask` and `airlock serve`, so two people cannot split an
attack between them. After 71 different answers on the full data, a decision took at most half a
second.

Checking past answers with matrices is called query auditing. The idea is from
[Chin and Ozsoyoglu, 1982](https://hub.hku.hk/handle/10722/152213), and the attacks are from
[Denning, Denning and Schwartz, 1979](https://faculty.nps.edu/dedennin/publications/TrackerThreat.pdf).

**What it does not stop:** somebody who already knows private facts about a patient, limits that
narrow a small group down without giving its exact size, comparing two releases of the dataset (a new
`airlock run` starts a new list), and hints from the refusals themselves. Asking in a different order
can also give different refusals. For public use I would add accounts, a limit on questions, and
noise.

## Break it

`airlock attack` copies a few hundred patients to a temporary folder, adds 15 bad rows, and checks
that each gets the right treatment and that the research answer stays the same. Most are fake high
HbA1c results for a patient who should not count, so accepting one would change the answer. Then it
runs six attacks on the query step:

```
  ok   HbA1c of 64 labelled % (it is mmol/mol)        -> impossible_for_unit
  ok   Test on 30 February                            -> impossible_date
  ok   A quote that never closes                      -> broken_row
  ok   Same patient ID, different person              -> conflicting_patient_id
  ok   Name and SSN typed into a lab comment          -> withheld
  ...
  Ask twice with a slightly different limit, then subtract
       question 1: 66 patients match.
       question 2: Refused: together with answers already given, this count could be used to work
                   out a group of fewer than 10 patients.
```

## API

`POST /v1/count` takes up to five diagnoses, drugs and lab filters. All must match, and any can have
`"exclude": true`. Unknown fields are an error. `/docs` has the full description.

```
curl -X POST http://127.0.0.1:8000/v1/count -H "Content-Type: application/json" -d '{
  "diagnoses": [{"code": "44054006"}],
  "drugs": [{"name": "metformin", "min_age_at_first": 18}],
  "labs": [{"code": "4548-4", "op": ">", "value": 5.7, "after_first": "metformin"}]
}'
```

A question file for `airlock ask` has the same content inside `{"question": ...}`.

## Data and credit

Built for the Dumroo AI hackathon, problem 3. The data is not in this repository. It is the
synthetic [Coherent Data Set](https://registry.opendata.aws/synthea-coherent-data) by MITRE,
CC BY 4.0. No real patients. Generic drug names were looked up in
[RxNorm](https://www.nlm.nih.gov/research/umls/rxnorm/) by the US National Library of Medicine.

The code was written by an AI agent (OpenBot, running Claude) working for piyush0213. The
[one-page write-up](docs/airlock-one-page.pdf) lists what it got wrong.
