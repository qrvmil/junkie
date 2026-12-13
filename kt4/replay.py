"""Re-run a recorded request or scenario locally. No API client, network or judge."""
import argparse
from collections import deque
from copy import deepcopy
from functools import partial
import json
from pathlib import Path

from eval.kt3.common import read_jsonl
from junkie.archive import build_archive, ToolError
from junkie.openrouter import ModelError
from junkie.run import ROOT, run_scenario, search_rows, ingestion_rows
from junkie.service import Service, QUERY_PROMPT, CHOOSE_PROMPT
from junkie.telemetry import encode, fingerprint
from .dashboard import traces


class RecordedModel:
    def __init__(self, rows):
        self.calls = []
        self.remaining = deque(step for row in rows for step in row["trace"].get("model_steps", []))

    def complete_json(self, messages, *, purpose, max_tokens):
        if not self.remaining:
            raise ValueError("Unexpected model call")
        step = self.remaining.popleft()
        if (step["purpose"] != purpose or step["prompt_sha256"] != fingerprint(messages[0]["content"])
                or step["input_sha256"] != fingerprint(encode(json.loads(messages[-1]["content"])))):
            raise ValueError("Model input or prompt changed")
        self.calls.append({"purpose": purpose, "status": "replayed"})
        if "output" in step:
            return deepcopy(step["output"])
        if step["error"] == "timeout":
            raise ToolError("timeout")
        raise ModelError(step["error"])


def comparable(row):
    # Durations, provider accounting and span IDs belong to the original execution.
    if "trace" not in row:
        raise ValueError("Missing or incomplete request trace")
    values = {k: v for k, v in row.items() if k not in {"elapsed_ms", "llm_usage", "trace_id", "trace"}}
    values["calls"] = [{k: v for k, v in call.items() if k not in {"duration_ms", "span_id"}}
                       for call in row["trace"]["calls"]]
    return values


def replay(path, trace_id, root=ROOT / "eval"):
    group = traces(path).get(trace_id)
    if not group:
        raise ValueError("Trace not found")
    fields = group[0]["attributes"]
    dataset = fields["dataset"]
    directory = path / fields["series"]
    run = json.loads((directory / "run.json").read_text())
    config = run["config"]
    rows = read_jsonl(directory / f"{dataset}.jsonl")
    case_id = fields["case"].split(":")[0]
    saved = next(r for r in rows if r["id"] == case_id)
    expected = saved["steps"] if dataset == "scenarios" else [saved]
    if not any(r["trace_id"] == trace_id and r["id"] == fields["case"] for r in expected):
        raise ValueError("Mismatched trace and recorded response")
    if dataset == "scenarios":
        inputs = json.loads((root / "kt3/scenarios.json").read_text())["scenarios"]
    elif dataset == "ingestion":
        inputs = read_jsonl(root / "queries/ingestion.jsonl")
    else:
        inputs = read_jsonl(directory / "cases.jsonl")
    case = next(r for r in inputs if r["id"] == case_id)
    fixtures = json.loads((root / "fixtures/environment.json").read_text())["fixtures"]
    key = case.get("fixture_id", "base")
    archive = build_archive(root, read_jsonl(root / "documents.jsonl"), fixtures[key],
                            search_version=config.get("search_version", 1))
    model = RecordedModel(expected)
    prompts = {item["name"]: item["text"] for item in run["prompts"]}
    encoder = None
    if config.get("hybrid"):
        from junkie.embeddings import Embeddings, MODEL, REVISION
        if config["hybrid"] != {"model": MODEL, "revision": REVISION}:
            raise ValueError("Embedding model changed")
        encoder = Embeddings()
        encoder.warm(archive, case["user_id"])
    factory = partial(Service, embeddings=encoder, filename_retry=config["filename_retry"], verify_choice=config["verify_choice"],
                      query_prompt=prompts.get("query", QUERY_PROMPT), choose_prompt=prompts.get("choose", CHOOSE_PROMPT))
    kwargs = dict(service_factory=factory, variant=run["variant"], client=model,
                  ingestion_timeout_s=config["ingestion_timeout_s"])
    if dataset == "scenarios":
        received = run_scenario(case, archive, **kwargs)
        actual = received["steps"]
        if received["termination_reason"] != saved["termination_reason"]:
            raise ValueError("Scenario termination changed")
    elif dataset == "ingestion":
        actual = list(ingestion_rows([case], {key: archive}, **kwargs))
    else:
        actual = list(search_rows([case], {key: archive}, clean=dataset == "clean", **kwargs))
    if model.remaining or list(map(comparable, expected)) != list(map(comparable, actual)):
        raise ValueError("Replay diverged: check inputs, tools, corpus version and failure timing")
    return {"trace_id": trace_id, "matched": True, "requests": len(actual),
            "recorded_model_replies": len(model.calls)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("trace_id")
    args = parser.parse_args()
    print(json.dumps(replay(args.path, args.trace_id)))


if __name__ == "__main__":
    main()
