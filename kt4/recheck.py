"""Measure local retrieval changes on frozen dev plans. Never call a model or edit the original reports."""
import argparse
import hashlib
import json
from pathlib import Path

from eval.kt3.common import read_jsonl
from eval.kt3.judge import build_tasks, PROMPT_PATH
from eval.kt3.search import score_search
from junkie.archive import build_archive
from junkie.rules import SEARCH_VERSION
from junkie.run import ROOT, search_rows
from junkie.service import Service
from .experiment import verify_snapshot
from .replay import RecordedModel


def check(directory, previous=None):
    protocol = json.loads((directory / "protocol.json").read_text())
    if protocol["split"] != "dev" or "Junkie" not in protocol["arms"]:
        raise ValueError("Expected the open comparison")
    root = ROOT / "eval"
    verify_snapshot(root)
    cases = read_jsonl(root / "queries/dev.jsonl")
    documents = read_jsonl(root / "documents.jsonl")
    env = json.loads((root / "fixtures/environment.json").read_text())
    archives = {key: build_archive(root, documents, env["fixtures"][key])
                for key in {case.get("fixture_id", "base") for case in cases}}
    judge_hash = hashlib.sha256(PROMPT_PATH.read_bytes()).hexdigest()
    result = {"source_commit": protocol["git"], "search_version": SEARCH_VERSION, "trials": {}}
    for trial in range(1, protocol["repeat"] + 1):
        name = f"Junkie-{trial:02d}"
        folder = directory / name
        if cases != read_jsonl(folder / "cases.jsonl"):
            raise ValueError("Dev inputs changed")
        saved = read_jsonl(folder / "search.jsonl")
        # Only pass a response back when purpose, prompt hash and complete input hash match.
        model = RecordedModel(saved)
        actual = list(search_rows(cases, archives, Service, "Junkie", model, ingestion_timeout_s=120))
        if model.remaining or any(r["status"] != "ok" for r in actual):
            raise ValueError("Incomplete offline comparison or model inputs changed")
        scored = score_search(cases, actual, documents, env)
        changed = [new["id"] for new, old in zip(actual, saved, strict=True)
                   if (new.get("response"), new["result_doc_ids"]) != (old.get("response"), old["result_doc_ids"])]
        # Compare judge inputs, without relabelling a cached judgment as a new evaluation.
        reviews = {}
        for source in [previous, directory]:
            if source:
                for review in read_jsonl(source / name / "messages.jsonl"):
                    if (review["prompt_sha256"] == judge_hash and review["model"] == protocol["model"]
                            and review["status"] == "ok"):
                        reviews[review["judge_input_sha256"]] = review["checks"]
        tasks = build_tasks(cases, actual, documents, env)
        matched = sum(task["judge_input_sha256"] in reviews for task in tasks)
        overflow = {c["id"] for c in cases if c["expected"].get("has_more")}
        checks = {t["id"]: reviews.get(t["judge_input_sha256"], {}) for t in tasks}
        shape = {r["id"] for r in actual if r["id"] in overflow and r.get("has_more")
                 and len(set(r["result_doc_ids"])) == len(r["result_doc_ids"]) == 5}
        result["trials"][name] = {
            "requests": len(actual), "recorded_model_replies": len(model.calls), "changed_responses": changed,
            "hits": sum(s["metrics"]["HitRate@5"]["value"] == 1 for s in scored.values()),
            "searches": sum(s["metrics"]["HitRate@5"]["status"] == "ok" for s in scored.values()),
            "correct_actions": sum(s["metrics"]["ActionAccuracy"]["value"] == 1 for s in scored.values()),
            "judge_tasks": len(tasks), "identical_judge_inputs": matched,
            "overflow_cases": len(overflow), "five_distinct_and_more": len(shape),
            "identical_passing_overflow_messages": sum(
                all(checks.get(k, {}).get(field, {}).get("passed") is True
                    for field in ("mentions_more", "suggests_narrowing")) for k in shape),
        }
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dev", type=Path)
    parser.add_argument("--previous", type=Path)
    args = parser.parse_args()
    print(json.dumps(check(args.dev, args.previous), indent=2))
