"""Paired retrieval experiment on public dev plans. No provider or judge calls."""
import argparse
from functools import partial
import gzip
import hashlib
import json
from pathlib import Path
from statistics import fmean, pstdev

from eval.kt3.common import read_jsonl
from eval.kt3.telemetry import percentile
from eval.metrics.score import score
from junkie.archive import build_archive
from junkie.embeddings import Embeddings, MODEL, REVISION, WINDOW, OVERLAP
from junkie.run import ROOT, search_rows, write_json
from junkie.service import Service
from junkie.telemetry import recording, run_scope
from .experiment import verify_snapshot
from .replay import RecordedModel

PLANS = ROOT / "kt4/results/dev-plans.json.gz"


def trial(cases, archives, plans, encoder):
    if plans is not None and set(plans) != {case["id"] for case in cases}:
        raise ValueError("Frozen plan set does not match the dev set")
    model = None
    if plans is not None:
        model = RecordedModel([{"trace": {"model_steps": plans[case["id"]]}} for case in cases])
    rows = list(search_rows(cases, archives, partial(Service, embeddings=encoder), "Junkie" if model else "B1", model,
                            ingestion_timeout_s=120))
    if (model and model.remaining) or any(r["status"] != "ok" for r in rows):
        raise ValueError("Replay diverged or a search failed. Do not compare incomplete runs.")
    per_case = {}
    stats = score(cases, rows, per_case=per_case)["metrics"]
    semantic = [per_case[c["id"]]["HitRate@5"] for c in cases
                if c["category"] == "semantic_search" and c["id"] in per_case]
    times = [r["elapsed_ms"] for r in rows]
    metrics = {k: v["value"] for k, v in stats.items()}
    metrics.update(hits=int(stats["HitRate@5"]["sum"]), actions=int(stats["ActionAccuracy"]["sum"]),
                   semantic_hits=int(sum(semantic)), semantic_count=len(semantic),
                   searches=stats["HitRate@5"]["n"], requests=len(rows),
                   model_steps=len(model.calls) if model else 0, dense_requests=sum("ranking" in r for r in rows),
                   p50_ms=percentile(times, .5), p95_ms=percentile(times, .95))
    return metrics, per_case, rows


def compare(output):
    root = ROOT / "eval"
    verify_snapshot(root)
    cases = read_jsonl(root / "queries/dev.jsonl")
    documents = read_jsonl(root / "documents.jsonl")
    env = json.loads((root / "fixtures/environment.json").read_text())
    archives = {key: build_archive(root, documents, env["fixtures"][key])
                for key in sorted({c.get("fixture_id", "base") for c in cases})}
    encoder = Embeddings()
    sizes = {key: encoder.warm(archive) for key, archive in archives.items()}
    frozen = json.loads(gzip.decompress(PLANS.read_bytes()))
    result = {"source": frozen["source"], "plans_sha256": hashlib.sha256(PLANS.read_bytes()).hexdigest(),
              "model": MODEL, "revision": REVISION, "window": WINDOW, "overlap": OVERLAP, "passages": sizes,
              "trials": [], "summary": {}}
    with recording(output / "spans.jsonl"):
        # Also compare the deterministic, local-only planner used in the web app.
        for i, plans in enumerate([*frozen["trials"], None], 1):
            values, scores, records = {}, {}, {}
            methods = [("current", None), ("hybrid", encoder)]
            for name, engine in (methods if i % 2 else methods[::-1]):
                with run_scope(f"{name}-{i:02}" if plans is not None else f"local-{name}"):
                    values[name], scores[name], records[name] = trial(cases, archives, plans, engine)
            changes = {key: [] for key in ("gained", "lost", "changed_ranking", "changed_action")}
            for old, new in zip(records["current"], records["hybrid"], strict=True):
                key = old["id"]
                if old["action"] != new["action"]:
                    changes["changed_action"].append(key)
                if old["result_doc_ids"] != new["result_doc_ids"]:
                    changes["changed_ranking"].append(key)
                if key in scores["current"]:
                    diff = scores["hybrid"][key]["HitRate@5"] - scores["current"][key]["HitRate@5"]
                    if diff:
                        changes["gained" if diff > 0 else "lost"].append(key)
            pair = {**values, "changes": changes}
            if plans is None:
                result["local"] = pair
            else:
                result["trials"].append(pair)
    for name in ("current", "hybrid"):
        stats = result["summary"][name] = {}
        for k in result["trials"][0][name]:
            vals = [t[name][k] for t in result["trials"]]
            stats[k] = {"mean": fmean(vals), "sd": pstdev(vals)}
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    folder = parser.parse_args().output
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    report = compare(folder)
    write_json(folder / "comparison.json", report)
    print(json.dumps(report["summary"], indent=2))
