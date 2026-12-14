"""Blind, resumable human review. Keep decisions tied to the exact output and rubric."""
import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import random
from zipfile import ZipFile

from eval.kt3.common import output_hash, read_jsonl
from eval.kt3.ingestion import manual_review_template
from junkie.run import ROOT, write_json, write_jsonl


def prepare(folder, runs):
    tasks, mapping = {}, {}
    gold = read_jsonl(ROOT / "eval/ingestion/gold.jsonl")
    cases = read_jsonl(ROOT / "eval/queries/ingestion.jsonl")
    for run, rows in runs.items():
        forms = manual_review_template(cases, rows, gold)
        if not forms:
            raise ValueError(f"{run}: no successful uploads")
        mapping[run] = []
        for form in forms:
            # One decision can cover identical visible metadata against the same source.
            identity = output_hash([form["gold_sha256"], form["metadata"]])
            tasks[identity] = {k: v for k, v in form.items() if k != "output_sha256"}
            mapping[run].append([identity, form["output_sha256"]])
    items = list(tasks.items())
    random.SystemRandom().shuffle(items)
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    write_json(folder / "mapping.json", mapping)
    write_jsonl(folder / "blind.jsonl", [dict(item, key=key) for key, item in items])


def ask(label):
    while True:
        response = input(label + "  ").strip()
        if response:
            return response


def decide(label):
    while True:
        value = ask(label + " [д/н]").casefold()
        if value in ("д", "н"):
            return value == "д"


def review(folder, reviewer):
    if not reviewer.strip():
        raise ValueError("Reviewer required")
    forms = read_jsonl(folder / "blind.jsonl")
    journal = folder / "decisions.jsonl"
    done = {r["key"] for r in read_jsonl(journal)} if journal.exists() else set()
    for task in forms:
        if task["key"] in done:
            continue
        print("Источник", ROOT / "eval" / task["source"]["path"])
        print(json.dumps(task["metadata"], ensure_ascii=False, indent=2))
        for field, decision in task["fields"].items():
            print(field, json.dumps(decision["criteria"], ensure_ascii=False))
            decision.update(passed=decide("Поле соответствует критериям?"), reason=ask("Обоснование по источнику"))
        print(json.dumps(task["tag_criteria"], ensure_ascii=False))
        for tag in task["tags"]:
            print(tag["tag"])
            tag.update(supported=decide("Тег подтверждён?"), concept_id=ask("Понятие (одно для синонимов)"),
                       reason=ask("Обоснование по источнику"))
        task.update(reviewer=reviewer.strip(), status="ok")
        with journal.open("a", encoding="utf-8") as file:
            file.write(json.dumps(task, ensure_ascii=False) + "\n")
    export(folder)


def export(folder):
    expected = {r["key"]: r for r in read_jsonl(folder / "blind.jsonl")}
    decisions = read_jsonl(folder / "decisions.jsonl")
    answers = {r["key"]: r for r in decisions}
    if answers.keys() != expected.keys() or len(decisions) != len(expected):
        raise ValueError("Incomplete or duplicate reviews")
    for key, row in answers.items():
        template = expected[key]
        if (row["status"] != "ok" or not row["reviewer"].strip()
                or output_hash([row["gold_sha256"], row["metadata"]]) != key
                or set(row["fields"]) != set(template["fields"]) or len(row["tags"]) != len(template["tags"])):
            raise ValueError("Invalid metadata review")
        for field in row["fields"].values():
            if type(field.get("passed")) is not bool or not field.get("reason", "").strip():
                raise ValueError("Incomplete field review")
        for tag, original in zip(row["tags"], template["tags"], strict=True):
            if (tag["tag_index"] != original["tag_index"] or tag["tag"] != original["tag"]
                    or type(tag.get("supported")) is not bool or not (tag.get("concept_id") or "").strip()
                    or not tag.get("reason", "").strip()):
                raise ValueError("Incomplete tag review")
    for run, items in json.loads((folder / "mapping.json").read_text()).items():
        output = folder / run
        output.mkdir(exist_ok=True)
        rows = []
        for key, digest in items:
            row = deepcopy(answers[key])
            row.pop("key")
            rows.append(dict(row, output_sha256=digest))
        write_jsonl(output / "metadata-review.jsonl", rows)


def kt3_outputs():
    runs = {}
    for version, variants in [("full-01", ("b0", "b1", "junkie")), ("full-02", ("junkie",))]:
        with ZipFile(ROOT / f"kt3/results/{version}.zip") as archive:
            for variant in variants:
                data = archive.read(f"{variant}/ingestion.jsonl")
                runs[f"{version}-{variant}"] = [json.loads(line) for line in data.splitlines()]
    return runs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--kt3", action="store_true")
    mode.add_argument("--experiment", type=Path)
    mode.add_argument("--reviewer")
    args = parser.parse_args()
    os.umask(0o077)
    if args.reviewer is not None:
        review(args.folder, args.reviewer)
    elif args.kt3:
        prepare(args.folder, kt3_outputs())
    else:
        runs = {path.parent.name: read_jsonl(path) for path in args.experiment.glob("*/ingestion.jsonl")}
        if not runs:
            parser.error("No ingestion outputs")
        prepare(args.folder, runs)


if __name__ == "__main__":
    main()
