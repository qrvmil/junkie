"""LLM-проверка сообщений; подготовка задач работает без API-ключа."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
from junkie.openrouter import ModelError, OpenRouterClient
from junkie.schemas import Judgment

from eval.metrics.score import outcome
from .common import index_rows, output_hash, read_jsonl

ROOT = Path(__file__).resolve().parents[1]
PROMPT_PATH = Path(__file__).with_name("prompts") / "messages.txt"


def digest(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def build_tasks(cases, outputs, documents, environment):
    cases = index_rows(cases, "cases")
    outputs = index_rows(outputs, "predictions")
    if outputs.keys() - cases.keys():
        raise ValueError("predictions: unknown case ids")
    tasks = []
    for id_, case in cases.items():
        output = outputs.get(id_)
        action, _ = outcome(output)
        expected = case["expected"]
        checks = []
        if expected.get("has_more") is True and action == "search":
            checks.extend(["mentions_more", "suggests_narrowing"])
        if expected["action"] == "clarify" and action == "clarify":
            checks.append("clarification_useful")
        if not checks:
            continue
        response = output.get("response")
        if not isinstance(response, str):
            raise ValueError(f"{id_}: response must be a string for message judging")
        fixture_id = case.get("fixture_id", "base")
        fixtures = environment.get("fixtures", {})
        if fixture_id not in fixtures:
            raise ValueError(f"{id_}: unknown fixture {fixture_id}")
        fixture = fixtures[fixture_id]
        docs = {doc["doc_id"]: dict(doc) for doc in documents}
        for doc in fixture.get("additional_documents", []):
            docs[doc["doc_id"]] = dict(doc)
        for doc_id, fields in fixture.get("document_overrides", {}).items():
            if doc_id not in docs:
                raise ValueError(f"{id_}: fixture overrides unknown document {doc_id}")
            docs[doc_id].update(fields)
        candidates = []
        for doc_id in expected.get("clarify_candidates", []):
            if doc_id not in docs:
                raise ValueError(f"{id_}: unknown clarification candidate {doc_id}")
            doc = docs[doc_id]
            candidates.append({"doc_id": doc_id,
                               "title": doc.get("title") or Path(doc["path"]).name})
        judge_input = {
            "query": case["query"], "context": case.get("context", []),
            "response": response, "requested_checks": checks,
            "clarify_attribute": expected.get("clarify_attribute"),
            "clarify_candidates": candidates,
        }
        tasks.append({"id": id_, "kind": "messages", "output_sha256": output_hash(output),
                      "judge_input": judge_input, "judge_input_sha256": digest(judge_input)})
    return tasks


def validate_judgment(value, requested_checks):
    checks = Judgment.model_validate(value).checks.model_dump(exclude_none=True)
    if set(checks) != set(requested_checks):
        raise ValueError("judge checks differ from requested_checks")
    return checks


def judge_task(task, prompt, client, max_output_tokens=1200):
    record = {key: value for key, value in task.items() if key != "judge_input"}
    record.update(model=client.model, temperature=0, max_output_tokens=max_output_tokens,
                  prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest(), status="error")
    before = len(client.calls)
    try:
        value = client.complete_json([
            {"role": "system", "content": prompt},
            {"role": "user", "content": json.dumps(task["judge_input"], ensure_ascii=False)}],
            max_tokens=max_output_tokens, purpose="judge")
        record["raw_judgment"] = json.dumps(value, ensure_ascii=False)
        record["checks"] = validate_judgment(value, task["judge_input"]["requested_checks"])
        record["status"] = "ok"
    except ModelError as exc:
        record.update(error_type="ModelError", error_code=exc.code)
    except ValueError:
        record.update(error_type="invalid_judgment")
    call = client.calls[-1] if len(client.calls) > before else None
    record["usage"] = {key: call.get(key) if call else 0
                       for key in ("input_tokens", "output_tokens", "cost_usd")}
    record["generation_id"] = call.get("generation_id") if call else None
    record["actual_model"] = (call or {}).get("actual_model") or client.model
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--predictions", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--cases", type=Path, default=ROOT / "queries/dev.jsonl")
    parser.add_argument("--documents", type=Path, default=ROOT / "documents.jsonl")
    parser.add_argument("--environment", type=Path, default=ROOT / "fixtures/environment.json")
    parser.add_argument("--max-calls", type=int)
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument("--max-output-tokens", type=int, default=1200)
    parser.add_argument("--prepare-only", action="store_true", help="Save requests without calling OpenRouter")
    args = parser.parse_args()
    try:
        if (not args.model.strip() or not math.isfinite(args.timeout) or args.timeout <= 0
                or args.max_output_tokens <= 0 or (args.max_calls is not None and args.max_calls < 0)):
            raise ValueError("model and positive timeout/output limit are required; max-calls must be nonnegative")
        tasks = build_tasks(read_jsonl(args.cases), read_jsonl(args.predictions), read_jsonl(args.documents),
                            json.loads(args.environment.read_text(encoding="utf-8")))
        if args.max_calls is not None:
            tasks = tasks[:args.max_calls]
        prompt = PROMPT_PATH.read_text(encoding="utf-8")
        api_key = os.environ.get("OPENROUTER_API_KEY", "")
        if not args.prepare_only and tasks and not api_key:
            raise ValueError("OPENROUTER_API_KEY is required")
        client = None if args.prepare_only else OpenRouterClient(args.model, 1, max(len(tasks), 1), api_key, timeout=args.timeout)
        errors = 0
        # Exclusive creation prevents accidentally replacing an earlier evaluation.
        with args.output.open("x", encoding="utf-8") as stream:
            for task in tasks:
                if args.prepare_only:
                    record = dict(task, status="pending", model=args.model, temperature=0,
                                  max_output_tokens=args.max_output_tokens,
                                  prompt_sha256=hashlib.sha256(prompt.encode("utf-8")).hexdigest())
                else:
                    record = judge_task(task, prompt, client, args.max_output_tokens)
                    errors += record["status"] == "error"
                stream.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
                stream.flush()
    except (ValueError, KeyError, TypeError, OSError) as exc:
        parser.exit(1, f"Cannot judge: {exc}\n")
    print(json.dumps({"tasks": len(tasks), "errors": errors, "prepared_only": args.prepare_only}))
    if errors:
        parser.exit(1)


if __name__ == "__main__":
    main()
