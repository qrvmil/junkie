"""Fixed four-way comparison on public dev only. Judge runs separately."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import subprocess

from junkie.archive import build_archive
from junkie.openrouter import DEFAULT_MODEL, OpenRouterClient
from junkie.run import SMOKE_IDS, run_once, write_json
from junkie.telemetry import recording, run_scope
from kt4.experiment import EVAL, verify_snapshot

LUNA = "openai/gpt-6-luna"
ARMS = {"G0": (DEFAULT_MODEL, "minimal"), "G1": (DEFAULT_MODEL, "low"),
        "L0": (LUNA, "none"), "L1": (LUNA, "low")}
PRICES = {DEFAULT_MODEL: (.30, 2.50), LUNA: (.10, .50)}
LIMITS = {"query": 4096, "choose": 2048, "metadata": 4096}
PILOT = (*SMOKE_IDS, "E114", "E119", "E122", "E124")
CAPS = {"pilot": .15, "dev": 2.35}


class ComparisonClient(OpenRouterClient):
    def complete_json(self, messages, max_tokens, purpose):
        return super().complete_json(messages, LIMITS[purpose], purpose)


def schedule(repeats):
    arms = list(ARMS)
    for i in range(repeats):
        for label in arms[i:] + arms[:i]:
            yield label, i + 1


def summarize(calls):
    return dict(calls=len(calls), errors=dict(Counter(c.get("error_code", "other") for c in calls
                                                      if c["status"] != "ok")),
                models=sorted({c["actual_model"] for c in calls if c.get("actual_model")}),
                cost=sum(c["cost_usd"] or 0 for c in calls),
                missing_cost=sum(c["cost_usd"] is None for c in calls),
                output_max={p: max((c["output_tokens"] or 0 for c in calls if c["purpose"] == p), default=0)
                            for p in LIMITS},
                reasoning_reported=sum("reasoning_tokens" in c for c in calls),
                reasoning=sum(c.get("reasoning_tokens", 0) for c in calls),
                truncated=sum(c["finish_reason"] == "length" for c in calls))


def run(stage, output):
    if not os.environ.get("OPENROUTER_API_KEY", "").strip():
        raise ValueError("Missing OPENROUTER_API_KEY")
    verify_snapshot(EVAL)
    if subprocess.check_output(["git", "status", "--porcelain", "-uno"]):
        raise ValueError("Commit tracked changes before starting")
    os.umask(0o077)
    output.mkdir(exist_ok=False, parents=True)
    pilot = stage == "pilot"
    repeats = 1 if pilot else 3
    cap = CAPS[stage]
    workers = 2 if pilot else 6
    write_json(output / "protocol.json", dict(git=subprocess.check_output(
        ["git", "rev-parse", "HEAD"], text=True).strip(), stage=stage, split="dev", repeat=repeats,
        arms=list(ARMS), configs=ARMS, limits=LIMITS, budget_usd=cap, workers=workers, order=list(schedule(repeats))))
    archives = {}

    def archive_factory(root, documents, fixture):
        key = json.dumps([documents, fixture], sort_keys=True)
        if key not in archives:
            archives[key] = build_archive(root, documents, fixture)
        return archives[key]

    spent = 0.
    with recording(output / "spans.jsonl"):
        for label, repeat in schedule(repeats):
            series = f"{label}-{repeat:02d}"
            model, effort = ARMS[label]
            args = argparse.Namespace(eval_root=EVAL, budget_usd=cap - spent, max_calls=350,
                                      model=model, workers=workers, variant="Junkie", limit=None,
                                      case_ids=",".join(PILOT) if pilot else None, scenarios=not pilot,
                                      skip_ingestion=False, ingestion_timeout_s=120, judge=False,
                                      experiment=dict(arm=label, workers=workers, structured=True,
                                                      filename_retry=True, verify_choice=True, limits=LIMITS))
            client = ComparisonClient(model, args.budget_usd, args.max_calls,
                                      input_price=PRICES[model][0], output_price=PRICES[model][1])
            client.reasoning_effort = effort
            try:
                with run_scope(series):
                    run_once(args, output / series, repeat, client, archive_factory=archive_factory)
            finally:
                spent += client.accounted_spend_usd
                summary = summarize(client.calls)
                write_json(output / (series + ".json"), dict(summary=summary, cumulative_usd=spent,
                                                             calls=client.calls))
                print(series, summary, "reserved or spent", round(spent, 6), flush=True)
            if not client.calls or summary["missing_cost"] or sum(summary["errors"].values()) == len(client.calls):
                raise RuntimeError("Missing provider billing or failed series, stopping")
            if spent >= cap:
                raise RuntimeError("Comparison cap reached")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=CAPS)
    parser.add_argument("output", type=Path)
    options = parser.parse_args()
    run(options.stage, options.output)
