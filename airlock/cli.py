"""Command line: `airlock run`, `airlock ask`, `airlock serve` and `airlock attack`."""

import argparse
import sys
from pathlib import Path

from pydantic import ValidationError

from airlock.ingest import LayoutError


def parser() -> argparse.ArgumentParser:
    main_parser = argparse.ArgumentParser(prog="airlock", description=__doc__)
    commands = main_parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="clean a folder of CSV files and answer the question")
    run.add_argument("--no-shift", action="store_true", help="keep real dates (for testing)")
    attack = commands.add_parser("attack", help="feed the pipeline bad rows and nosy questions")
    for command in (run, attack):
        command.add_argument("--data", type=Path, required=True, help="folder with the 4 CSV files")

    ask = commands.add_parser("ask", help="count patients for a question in a JSON file")
    ask.add_argument("question", type=Path, nargs="?", help="default: the research question")
    serve = commands.add_parser("serve", help="start the query API and web page")
    serve.add_argument("--port", type=int, default=8000)
    for command in (run, ask, serve):
        command.add_argument("--out", type=Path, default=Path("out"), help="output folder")
    run.add_argument("--key-file", type=Path, default=Path("secrets/airlock.key"),
                     help="secret key for the made-up IDs; created on the first run")
    return main_parser


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    from airlock.pipeline import LeakFound, run  # imported late so --help is instant

    try:
        if args.command == "run":
            result = run(args.data, args.out, args.key_file, shift=not args.no_shift)
            for row in result["files"]:
                print(f"{row['file']:<18} read {row['read']:>9,}   removed {row['removed']:>6,}"
                      f"   kept {row['kept']:>9,}")
            print(f"\nLeak check {result['leak_check']}. Took {result['seconds']} s. "
                  f"Details: {args.out / 'report.md'}")
            print(f"Research question: {result['research_question']['message']}")
        elif args.command == "attack":
            from airlock.attack import run_all

            return run_all(args.data)
        elif args.command == "ask":
            from airlock.query import Dataset, load_question

            print(open_dataset(args.out, Dataset).ask(load_question(args.question)).message)
        else:
            import uvicorn

            from airlock.api import create_app

            uvicorn.run(create_app(args.out), host="127.0.0.1", port=args.port)
    except (LayoutError, LeakFound, FileNotFoundError, ValidationError, ValueError) as error:
        print(f"Stopped: {error}", file=sys.stderr)
        return 2
    return 0


def open_dataset(out: Path, dataset_class):
    database = out / "clinical.duckdb"
    if not database.exists():
        raise FileNotFoundError(f"{database} does not exist. Run `airlock run` first.")
    return dataset_class(database)
