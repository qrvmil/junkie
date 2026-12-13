"""Recalculate the open comparison from recorded predictions and blind judge exports."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
from statistics import fmean, pstdev

import numpy as np

from eval.kt3.common import read_jsonl
from eval.kt3.evaluate import evaluate
from junkie.run import write_json
from kt4.compare import ARMS, EVAL, LIMITS, LUNA, schedule, summarize as summarize_calls
from kt4.dashboard import summarize
from kt4.targets import counts


def load(path):
    return json.loads(path.read_text())


def paired(cases, differences):
    """Resample entire groups with replacement, weighting each selected case equally."""
    groups = defaultdict(list)
    for case in cases:
        key = case["id"]
        if key in differences:
            groups[case["group_id"]].append(differences[key])
    blocks = list(groups.values())
    sums = np.array([sum(b) for b in blocks])
    sizes = np.array([len(b) for b in blocks])
    sample = np.random.default_rng(42).integers(len(blocks), size=(10000, len(blocks)))
    interval = np.quantile(sums[sample].sum(axis=1) / sizes[sample].sum(axis=1), [.025, .975])
    return dict(n=len(differences), groups=len(groups), delta=fmean(differences.values()),
                ci95=interval.tolist(), improved=[k for k, v in differences.items() if v > 0],
                regressed=[k for k, v in differences.items() if v < 0])


def rescore(folder, reviews, cases):
    return evaluate(cases, read_jsonl(folder / "search.jsonl"), read_jsonl(EVAL / "documents.jsonl"),
                    load(EVAL / "fixtures/environment.json"),
                    clean_predictions=read_jsonl(folder / "clean.jsonl"),
                    ingestion_cases=read_jsonl(EVAL / "queries/ingestion.jsonl"),
                    ingestion_outputs=read_jsonl(folder / "ingestion.jsonl"),
                    ingestion_gold=read_jsonl(EVAL / "ingestion/gold.jsonl"),
                    ingestion_timeout_s=120, scenarios=load(EVAL / "kt3/scenarios.json")["scenarios"],
                    scenario_outputs=read_jsonl(folder / "scenarios.jsonl"), reviews=reviews)


def stats(values):
    return dict(mean=fmean(values), sd=pstdev(values), min=min(values), max=max(values))


def scores(row):
    metrics = row["metrics"]
    useful = row["checks"]["ClarificationUseful"]
    action = metrics["ActionAccuracy"]["value"]
    if action and useful["status"] == "pending":
        raise ValueError("Missing clarification judgment")
    strict = int(action and (useful["status"] == "not_applicable" or useful["value"] == 1))
    return dict(hit=metrics["HitRate@5"]["value"], action=strict)


def compare(source):
    protocol = load(source / "protocol.json")
    if (protocol["stage"] != "dev" or protocol["order"] != [list(x) for x in schedule(3)]
            or protocol["limits"] != LIMITS or protocol["workers"] != 6):
        raise ValueError("Unexpected protocol")
    dataset = read_jsonl(EVAL / "queries/dev.jsonl")
    telemetry = summarize(source)
    result = dict(protocol=protocol, arms={}, paired={}, categories={c["id"]: c["category"] for c in dataset})
    prompts = None
    for arm, (model, effort) in ARMS.items():
        by_id = defaultdict(list)
        trials, all_calls, search_calls = [], [], []
        outcomes = defaultdict(list)
        for i in range(1, 4):
            name = f"{arm}-{i:02d}"
            folder = source / name
            run = load(folder / "run.json")
            config = run["config"]
            if prompts is None:
                prompts = run["prompts"]
            if (run["prompts"] != prompts or run["git_commit"] != protocol["git"]
                    or config["dirty_worktree"] or config["reasoning_effort"] != effort
                    or run["model"] != model or config["arm"] != arm or config["repeat"] != i
                    or run["temperature"] != (None if model == LUNA else 0)
                    or config["limits"] != LIMITS or config["workers"] != 6
                    or read_jsonl(folder / "cases.jsonl") != dataset):
                raise ValueError("Changed inputs or configuration: " + name)
            reviews = read_jsonl(source.parent / "judge" / (name + ".jsonl"))
            report = rescore(folder, reviews, dataset)
            trial = counts(report)
            if (trial["pending_clarifications"] or trial["requests"] != 140 or trial["searches"] != 116):
                raise ValueError("Incomplete trial: " + name)
            for case in dataset:
                key = case["id"]
                by_id[key].append(scores(report["cases"][key]))
            ledger = load(source / (name + ".json"))
            if (summarize_calls(ledger["calls"]) != ledger["summary"]
                    or any(c["model"] != model or c["reasoning_effort"] != effort for c in ledger["calls"])):
                raise ValueError("Inconsistent ledger: " + name)
            all_calls.extend(ledger["calls"])
            rows = read_jsonl(folder / "search.jsonl")
            for row in rows:
                search_calls.extend(row["llm_usage"]["calls"])
                outcomes[row["id"]].append(row.get("error_code") or row.get("action"))
            if trial["hits"] != sum(r[-1]["hit"] or 0 for r in by_id.values()):
                raise ValueError("Inconsistent hit count")
            if trial["with_useful_clarifications"] != sum(r[-1]["action"] for r in by_id.values()):
                raise ValueError("Inconsistent action count")
            trial.update(telemetry=telemetry[arm]["search"]["trials"][i-1],
                         scenarios=report["checks"]["ScenarioSuccess"],
                         overflow=report["metrics"]["OverflowFullPassRate"],
                         clarify=report["checks"]["ClarificationUseful"],
                         ingestion=report["metrics"]["IngestionSuccessRate"],
                         sources=report["checks"]["Sources"], billing=ledger["summary"])
            trials.append(trial)
        per_case = {k: {m: sum(r[m] for r in rows) if rows[0][m] is not None else None
                        for m in ("hit", "action")} for k, rows in by_id.items()}
        pooled = telemetry[arm]["search"]["pooled"]
        strict = [r["with_useful_clarifications"] / 140 for r in trials]
        categories = {}
        for category in sorted({c["category"] for c in dataset}):
            cohort = [per_case[c["id"]] for c in dataset if c["category"] == category]
            categories[category] = {m: [sum(r[m] or 0 for r in cohort),
                                         3 * sum(r[m] is not None for r in cohort)] for m in ("hit", "action")}
        result["arms"][arm] = dict(trials=trials, search=pooled, categories=categories, scores=per_case,
            strict=stats(strict), variation=telemetry[arm]["search"]["variation"],
            providers=dict(Counter(c.get("provider") or "unreported" for c in all_calls)),
            action_changes={k:v for k,v in outcomes.items() if len(set(v)) > 1},
            response_issues=dict(Counter(c["response_issue"] for c in all_calls if "response_issue" in c)),
            search_calls=summarize_calls(search_calls),
            search_reasoning_positive=sum(c.get("reasoning_tokens", 0) > 0 for c in search_calls),
            reasoning_positive=sum(c.get("reasoning_tokens", 0) > 0 for c in all_calls),
            tokens={k: sum(c.get(k) or 0 for c in all_calls)
                    for k in ("input_tokens", "output_tokens", "reasoning_tokens")})
    result["prompts"] = {p["name"]: hashlib.sha256(p["text"].encode()).hexdigest() for p in prompts}
    for new, base in (("G1", "G0"), ("L1", "L0"), ("L0", "G0"), ("L1", "G1"), ("L1", "G0")):
        a, b = [result["arms"][x]["scores"] for x in (new, base)]
        result["paired"][new+"-"+base] = {m: paired(dataset, {k: (a[k][m] - b[k][m])/3
            for k in a if b[k][m] is not None}) for m in ("hit", "action")}
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    write_json(args.destination, compare(args.source))
