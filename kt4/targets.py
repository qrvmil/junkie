"""Recalculate the two 90% search targets from evaluator output, without new model calls."""
import argparse
import json
from pathlib import Path


def counts(report):
    hits = searches = correct = strict = total = pending = 0
    for case in report["cases"].values():
        if case["dataset"] != "search":
            continue
        total += 1
        score = case["metrics"]["HitRate@5"]
        if score["status"] != "not_applicable":
            searches += 1
            hits += score["value"] == 1
        action = case["metrics"]["ActionAccuracy"]["value"] == 1
        correct += action
        useful = case["checks"]["ClarificationUseful"]
        if action and useful["status"] == "pending":
            pending += 1
        elif action and (useful["status"] == "not_applicable" or useful["value"] == 1):
            strict += 1
    if searches != report["metrics"]["HitRate@5"]["eligible"] or total != report["metrics"]["ActionAccuracy"]["eligible"]:
        raise ValueError("Unexpected number of search cases")
    return {"hits": hits, "searches": searches, "correct_actions": correct,
            "with_useful_clarifications": strict if not pending else None,
            "pending_clarifications": pending, "requests": total}


def targets(path):
    protocol = json.loads((path / "protocol.json").read_text())
    if "Junkie" not in protocol["arms"]:
        raise ValueError("Use the dev or full comparison with Junkie")
    results = {}
    for trial in range(1, protocol["repeat"] + 1):
        name = f"Junkie-{trial:02d}"
        report = json.loads((path / name / "report.json").read_text())
        if report["run"]["git_commit"] != protocol["git"]:
            raise ValueError("Mismatched code revision")
        row = counts(report)
        if not row["searches"] or not row["requests"]:
            raise ValueError("Empty search cohort")
        # Use the exact integer counts so rounding cannot turn a miss into a pass.
        row["hit_target"] = 10 * row["hits"] >= 9 * row["searches"]
        useful = row["with_useful_clarifications"]
        row["action_target"] = None if useful is None else 10 * useful >= 9 * row["requests"]
        results[name] = row
    return {"commit": protocol["git"], "split": protocol["split"], "trials": results}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    print(json.dumps(targets(parser.parse_args().path), indent=2))
