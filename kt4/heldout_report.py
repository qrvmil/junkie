"""Offline verified holdout and pooled search results without raw queries in public output."""
import argparse
from collections import defaultdict
from pathlib import Path
import math
import os

from eval.kt3.common import read_jsonl
from eval.kt3.evaluate import evaluate
from junkie.run import write_json
from kt4.comparison_report import load, stats
from kt4.dashboard import observations, traces, aggregate
from kt4.heldout_compare import (ARMS, BASELINES, CAP, DEV, EVAL, INPUT_HASH, LIMITS, ORDER,
                                 summarize, verify_snapshot)
from kt4.targets import counts


def metrics(rows, total):
    m = aggregate(rows)
    if m["n"] != total["requests"] or m["HitRate@5_n"] != total["searches"]:
        raise ValueError("Telemetry denominators disagree")
    strict = total["with_useful_clarifications"]
    if strict is None:
        raise ValueError("Missing clarification judgment")
    m["strict"] = strict / m["n"]
    m["passed"] = (10 * total["hits"] >= 9 * total["searches"] and 10 * strict >= 9 * m["n"]
                   and m["MRR@5"] >= .75 and m["e2e_p95"] is not None and m["e2e_p95"] <= 6000)
    return dict(counts=total, **{k:m[k] for k in ("HitRate@5", "MRR@5", "Recall@5", "ActionAccuracy",
        "strict", "passed", "errors", "ttft_p50", "ttft_p95", "e2e_p50", "e2e_p95",
        "cost_usd", "n", "e2e_n", "ttft_n")})


def analyze(source, plaintext, dev):
    cases = verify_snapshot(EVAL, plaintext)
    manifest = load(source / "protocol.json")
    if (manifest["order"] != [list(x) for x in ORDER] or manifest["dev"] != DEV
            or manifest["input_sha256"] != INPUT_HASH or manifest["limits"] != LIMITS):
        raise ValueError("Unexpected protocol")
    docs = read_jsonl(EVAL / "documents.jsonl")
    env = load(EVAL / "fixtures/environment.json")
    dev_metrics = load(EVAL.parent / "kt4/results/compare/metrics.json")
    if load(dev / "protocol.json") != dev_metrics["protocol"] or dev_metrics["protocol"]["git"] != DEV:
        raise ValueError("Unexpected dev revision")
    opened = defaultdict(list)
    for row in observations(dev):
        if row["dataset"] == "search":
            opened[row["series"]].append(row)
    groups = traces(source)
    result = {"protocol":manifest, "arms":{}}
    for arm in [*ARMS, *BASELINES]:
        trials, held, combined = [], [], []
        for i in range(1,4):
            name = f"{arm}-{i:02d}"
            directory = source / name
            run = load(directory / "run.json")
            config = run["config"]
            rows = read_jsonl(directory / "search.jsonl")
            model, effort = ARMS.get(arm, (None, None))
            if (run["git_commit"] != manifest["git"] or run["model"] != model or config["arm"] != arm
                    or config["workers"] != 6 or config["repeat"] != i or config["limits"] != LIMITS
                    or config["dirty_worktree"] or config["reasoning_effort"] != effort
                    or [r["id"] for r in rows] != [c["id"] for c in cases]):
                raise ValueError("Mismatched series: " + name)
            reviews = read_jsonl(source.parent / "judge" / (name+".jsonl"))
            report = evaluate(cases, rows, docs, env, reviews=reviews)
            total = counts(report)
            sample = []
            for row in rows:
                root, spans = groups.pop(row["trace_id"])
                attrs = root["attributes"]
                if (attrs["case"],attrs["series"],attrs["dataset"]) != (row["id"],name,"search"):
                    raise ValueError("Wrong trace")
                sample.append(dict(**attrs, spans=spans, irrelevant=None,
                                   metrics=report["cases"][row["id"]]["metrics"]))
            held.extend(sample)
            ledger = load(source / (name+".json"))
            if (ledger["summary"] != summarize(ledger["calls"]) or ledger["cumulative_usd"] > CAP
                    or any(c["model"] != model or c["reasoning_effort"] != effort for c in ledger["calls"])):
                raise ValueError("Invalid billing or configuration")
            trial = dict(holdout=metrics(sample,total), billing=ledger["summary"],
                         useful=report["checks"]["ClarificationUseful"]["sum_scored"],
                         overflow=report["metrics"]["OverflowFullPassRate"]["sum_scored"],
                         overflow_n=report["metrics"]["OverflowFullPassRate"]["eligible"])
            if not math.isclose(ledger["summary"]["cost"], report["cost"]["search"]["known_cost_usd"]):
                raise ValueError("Ledger mismatch")
            if arm in ARMS:
                previous = load(dev/name/"run.json")
                if (previous["git_commit"] != DEV
                        or any(previous[k] != run[k] for k in ("prompts","temperature","model"))):
                    raise ValueError("Different evaluator configuration")
                dev_trial = dev_metrics["arms"][arm]["trials"][i-1]
                merged = {k:v+dev_trial[k] for k,v in total.items()}
                union = opened[name]+sample
                combined.extend(union)
                trial["combined"] = metrics(union, merged)
            trials.append(trial)
        summary = result["arms"][arm] = {"trials":trials}
        for label, cohort in [("holdout",held),("combined",combined)]:
            if not cohort:
                continue
            totals = {k:sum(t[label]["counts"][k] for t in trials) for k in trials[0][label]["counts"]}
            summary[label] = metrics(cohort, totals)
            summary[label]["successful_repeats"] = sum(t[label]["passed"] for t in trials)
            summary[label]["variation"] = {m:stats([t[label][m] for t in trials])
                                            for m in ("HitRate@5","strict","MRR@5","e2e_p95")}
    if groups:
        raise ValueError("Unmatched telemetry")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source",type=Path)
    parser.add_argument("cases",type=Path)
    parser.add_argument("dev",type=Path)
    parser.add_argument("output",type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    write_json(args.output, analyze(args.source,args.cases,args.dev))
