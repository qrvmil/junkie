"""Explicit, budgeted KT4 comparisons. No implicit downgrade from full to dev."""
import argparse
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import subprocess
from zipfile import ZipFile

from eval.kt3.common import read_jsonl
from junkie.archive import build_archive
from junkie.openrouter import OpenRouterClient, local_key
from junkie.run import ROOT, run_once, write_json
from junkie.service import Service, QUERY_PROMPT, METADATA_PROMPT, CHOOSE_PROMPT
from junkie.telemetry import prompt, recording, run_scope

EVAL = ROOT / "eval"
PROMPTS = {"query": QUERY_PROMPT, "choose": CHOOSE_PROMPT, "metadata": METADATA_PROMPT}


def check_file(path, digest):
    if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        raise ValueError(f"Missing file or SHA-256 mismatch: {path.name}")


def verify_snapshot(root, heldout=None):
    manifest = json.loads((root / "heldout/manifest.json").read_text())
    for item in [manifest["artifacts"]["ciphertext"], *manifest["source_snapshot"].values(),
                 *manifest["fixture_snapshot"]]:
        check_file(root.parent / item["path"], item["sha256"])
    for doc in read_jsonl(root / "documents.jsonl"):
        check_file(root / doc["path"], doc["sha256"])
    if heldout is None:
        return []
    check_file(heldout, manifest["artifacts"]["plaintext"]["sha256"])
    rows = read_jsonl(heldout)
    if sorted(row["id"] for row in rows) != sorted(manifest["case_ids"]):
        raise ValueError("Unexpected holdout IDs")
    return rows


def arms(ablation):
    if not ablation:
        return {"B0": ("B0", None, False), "B1": ("B1", None, False),
                "Junkie": ("Junkie", QUERY_PROMPT, True)}
    with ZipFile(ROOT / "kt3/results/full-01.zip") as archive:
        original = json.loads(archive.read("junkie/run.json"))
    old = next(row["text"] for row in original["prompts"] if row["name"] == "query")
    return {f"p{i}-s{j}": ("Junkie", text, bool(j))
            for i, text in enumerate([old, QUERY_PROMPT]) for j in (0, 1)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--full", type=Path, metavar="HELDOUT_JSONL")
    mode.add_argument("--dev", action="store_true")
    mode.add_argument("--baselines", action="store_true", help="Offline B0/B1 without a judge")
    mode.add_argument("--ablation", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--model", default="google/gemini-3.5-flash-lite")
    parser.add_argument("--budget-usd", type=float, default=0)
    parser.add_argument("--workers", type=int, default=1, choices=range(1, 13))
    parser.add_argument("--max-calls", type=int, default=3000)
    parser.add_argument("--langfuse", action="store_true")
    parser.add_argument("--hybrid", action="store_true", help="Add local E5 retrieval to Junkie only")
    parser.add_argument("--prompt-versions", type=Path, help="Pinned Langfuse versions (JSON)")
    parser.add_argument("--json-mode", action="store_true", help="For providers without strict JSON schema")
    args = parser.parse_args()
    if args.repeat < 2:
        parser.error("Use at least two repeats to measure variation")
    if args.hybrid and (args.ablation or args.baselines):
        parser.error("--hybrid is for the --dev and --full comparisons")
    if args.baselines and (args.langfuse or args.prompt_versions or args.budget_usd):
        parser.error("--baselines is offline and requires no budget or remote prompts")
    if not args.baselines and args.budget_usd <= 0:
        parser.error("--budget-usd must be positive")
    key = None if args.baselines else local_key()
    if not args.baselines and not key:
        parser.error("OPENROUTER_API_KEY is required")
    if args.langfuse and not all(os.getenv(k) for k in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL")):
        parser.error("Configure LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY and LANGFUSE_BASE_URL")
    if args.prompt_versions and (not args.langfuse or args.ablation):
        parser.error("Pinned prompts require --langfuse and a single prompt version per purpose")
    versions = json.loads(args.prompt_versions.read_text()) if args.prompt_versions else {}
    if set(versions) - PROMPTS.keys() or any(type(v) is not int or v < 1 for v in versions.values()):
        parser.error("Expected positive version numbers for query, choose, metadata")
    client = None if args.baselines else OpenRouterClient(
        args.model, args.budget_usd, args.max_calls, api_key=key, structured=not args.json_mode)
    structured = getattr(client, "structured", None)
    os.umask(0o077)
    args.output.mkdir(parents=True, exist_ok=False)
    variants = arms(args.ablation)
    if args.baselines:
        variants.pop("Junkie")
        args.model = None
    args.eval_root, args.limit, args.case_ids = EVAL, None, None
    args.skip_ingestion, args.scenarios, args.judge = args.ablation, True, not args.baselines
    args.ingestion_timeout_s = 120
    if args.full and subprocess.check_output(["git", "status", "--porcelain", "-uno"], cwd=ROOT):
        parser.error("Commit tracked changes before the frozen evaluation")
    protocol = {"workers": args.workers, "heldout_version": "1.2.0" if args.full else None, "git": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
                "split": "full" if args.full else "dev", "model": args.model, "repeat": args.repeat,
                "arms": list(variants), "versions": versions, "structured": structured,
                "max_calls": args.max_calls, "budget_usd": args.budget_usd,
                "lock_sha256": hashlib.sha256((ROOT / "uv.lock").read_bytes()).hexdigest()}
    encoder = None
    if args.hybrid:
        from junkie.embeddings import Embeddings, MODEL, REVISION
        encoder = Embeddings()
        protocol["hybrid"] = {"model": MODEL, "revision": REVISION}
    # The runner clones each fixture before use. Cache only the pristine snapshots.
    archives = {}

    def archive_factory(root, documents, fixture):
        identity = json.dumps([documents, fixture], sort_keys=True)
        if identity not in archives:
            archives[identity] = build_archive(root, documents, fixture)
            if encoder:
                encoder.warm(archives[identity])
        return archives[identity]

    args.heldout = verify_snapshot(EVAL, args.full)
    if args.full:
        protocol["heldout_sha256"] = hashlib.sha256(args.full.read_bytes()).hexdigest()
    write_json(args.output / "protocol.json", protocol)
    try:
        with recording(args.output / "spans.jsonl", langfuse=args.langfuse, versions=versions):
            for name in versions:
                prompt(name, PROMPTS[name])
            for repeat in range(1, args.repeat + 1):
                order = list(variants)
                offset = (repeat - 1) % len(order)
                for label in order[offset:] + order[:offset]:
                    args.variant, args.query_prompt, enhanced = variants[label]
                    args.experiment = {"reuse_fixture_indexes": True, "arm": label, "workers": args.workers, "filename_retry": enhanced, "verify_choice": enhanced,
                                       "structured": structured, "prompt_versions": versions}
                    hybrid = encoder if args.variant == "Junkie" else None
                    if hybrid:
                        args.experiment["hybrid"] = protocol["hybrid"]
                    factory = partial(Service, filename_retry=enhanced, verify_choice=enhanced, embeddings=hybrid,
                                      query_prompt=args.query_prompt or QUERY_PROMPT)
                    series = f"{label}-{repeat:02d}"
                    with run_scope(series):
                        report = run_once(args, args.output / series, repeat, client,
                                          archive_factory=archive_factory, service_factory=factory)
                    print(series, "saved", flush=True)
                    if any(c.get("error_code") in {"cost_budget_exhausted", "model_call_budget_exhausted"}
                           for name in ("search", "clean", "ingestion", "messages")
                           for c in read_jsonl(args.output / series / (name + ".jsonl"))):
                        raise RuntimeError("Budget exhausted. The experiment is incomplete.")
                    if report["cost"]["search"]["unknown_cost"]:
                        print("Incomplete provider billing. Retaining reserved charges.", flush=True)
                    if args.variant == "Junkie" and not report["latency"]["search"]["measured"]:
                        raise RuntimeError("No successful model responses. Stopping.")
        from .dashboard import summarize
        from .report import markdown
        summary = summarize(args.output)
        write_json(args.output / "summary.json", summary)
        (args.output / "report.md").write_text(markdown(summary, protocol), encoding="utf-8")
    finally:
        write_json(args.output / "ledger.json", {"accounted_usd": getattr(client, "accounted_spend_usd", 0),
                                                   "calls": getattr(client, "calls", [])})


if __name__ == "__main__":
    main()
