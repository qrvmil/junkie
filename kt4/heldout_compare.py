"""Frozen search-only run. The runner receives no labels or evaluation keys."""
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import zlib

from eval.kt3.common import read_jsonl
from junkie.archive import build_archive
from junkie.run import metadata, search_rows, write_json, write_jsonl
from junkie.service import Service
from junkie.telemetry import recording, run_scope
from kt4.compare import ARMS, ComparisonClient, EVAL, LIMITS, PRICES, schedule, summarize
from kt4.experiment import verify_snapshot

DEV = "61c4fb92d31a1bb95ed33d2006e4787b90417362"
FIELDS = ("id", "query", "now", "user_id", "timezone", "fixture_id", "context")
INPUT_HASH = "03b9f0fc9230691ee73c559360b369fbc43d310acd3f510805d559fca59f8f6e"
CAP = .75
BASELINES = ("B0", "B1")
ORDER = list(schedule(3)) + [(a, i) for i in range(1, 4) for a in BASELINES]


def pack(path):
    cases = verify_snapshot(EVAL, path)
    raw = json.dumps([{k: c[k] for k in FIELDS} for c in cases], sort_keys=True, ensure_ascii=False).encode()
    if hashlib.sha256(raw).hexdigest() != INPUT_HASH:
        raise ValueError("Unexpected input version")
    return base64.b64encode(zlib.compress(raw))


def unpack(payload):
    raw = zlib.decompress(base64.b64decode(payload, validate=True))
    if hashlib.sha256(raw).hexdigest() != INPUT_HASH:
        raise ValueError("Unexpected input version")
    return json.loads(raw)


def run(output):
    os.umask(0o077)
    cases = unpack(os.environ.pop("EVALUATION_INPUTS"))
    key = os.environ.pop("OPENROUTER_API_KEY", "").strip()
    if not key:
        raise ValueError("Missing API credential")
    verify_snapshot(EVAL)
    subprocess.run(["git", "diff", "--quiet", DEV, "--", "junkie", "eval",
                    "kt4/compare.py", "uv.lock", "pyproject.toml"], check=True)
    output.mkdir(parents=True, exist_ok=False)
    write_json(output / "protocol.json", dict(git=subprocess.check_output(
        ["git","rev-parse","HEAD"], text=True).strip(), dev=DEV, order=ORDER, split="holdout",
        arms=list(ARMS)+list(BASELINES), configs=ARMS, limits=LIMITS, budget_usd=CAP,
        repeat=3, workers=6, input_sha256=INPUT_HASH))
    docs = read_jsonl(EVAL / "documents.jsonl")
    env = json.loads((EVAL / "fixtures/environment.json").read_text())
    archives = {k: build_archive(EVAL, docs, env["fixtures"][k]) for k in sorted({c["fixture_id"] for c in cases})}
    spent = 0.
    with recording(output / "spans.jsonl"):
        for arm, repeat in ORDER:
            name = f"{arm}-{repeat:02d}"
            directory = output / name
            directory.mkdir()
            variant = "Junkie" if arm in ARMS else arm
            model, effort = ARMS.get(arm, (None, None))
            client = None
            if model:
                client = ComparisonClient(model, CAP - spent, 100, api_key=key,
                                          input_price=PRICES[model][0], output_price=PRICES[model][1])
                client.reasoning_effort = effort
            config = dict(arm=arm, workers=6, limits=LIMITS, reasoning_effort=effort,
                          search_version=archives["base"].search_version, structured=True,
                          ingestion_timeout_s=120, filename_retry=True, verify_choice=True)
            run_meta = metadata(variant, model, config, repeat)
            if client:
                run_meta["temperature"] = client.temperature
            write_json(directory / "run.json", run_meta)
            try:
                with run_scope(name):
                    write_jsonl(directory / "search.jsonl", search_rows(cases, archives, Service, variant,
                                client, ingestion_timeout_s=120, workers=6))
            finally:
                calls = client.calls if client else []
                stats = summarize(calls)
                spent += client.accounted_spend_usd if client else 0
                write_json(output / (name+".json"), dict(summary=stats, calls=calls, cumulative_usd=spent))
                print(name, "calls", len(calls), "reserved or spent", round(spent, 6), flush=True)
            if client and (getattr(client, "fatal", None) or not calls or stats["missing_cost"] > 3
                           or sum(stats["errors"].values()) == len(calls) or spent >= CAP):
                raise RuntimeError("Incomplete series or limit reached")


if __name__ == "__main__":
    run(Path("runs/heldout-search"))
