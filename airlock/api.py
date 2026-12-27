"""The query API. It can only count: no route returns a row, an ID or a date."""

import json
from importlib.resources import files
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse

from airlock.cli import open_dataset
from airlock.query import Answer, Dataset, Question, load_question


def create_app(out: Path) -> FastAPI:
    app = FastAPI(title="Airlock", description="Counts of patients, never patients.")
    dataset: Dataset = open_dataset(out, Dataset)
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    catalog = dataset.catalog()
    page = (files("airlock") / "web" / "index.html").read_text(encoding="utf-8")

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def home() -> str:
        return page

    @app.post("/v1/count")
    def count(question: Question) -> Answer:
        """Count the patients who match every filter."""
        return dataset.ask(question)

    @app.get("/v1/research-question")
    def research_question() -> Answer:
        """The hackathon question, asked through the same path as any other."""
        return dataset.ask(load_question())

    @app.get("/v1/catalog")
    def codes() -> dict:
        """Diagnoses, drugs and lab tests that at least 10 patients have."""
        return catalog

    @app.get("/v1/report")
    def pipeline_report() -> dict:
        """What the pipeline removed, repaired and hid."""
        return report

    return app
