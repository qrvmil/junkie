"""Small paid OpenRouter check. Fail before starting a large batch on incompatible settings."""
import argparse
import json
from pathlib import Path
import tempfile

from eval.kt3.judge import PROMPT_PATH, judge_task
from junkie.archive import build_archive
from junkie.openrouter import local_key, OpenRouterClient
from junkie.run import write_json
from junkie.service import Service


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--json-mode", action="store_true")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a fresh path")
    args.output.parent.mkdir(exist_ok=True, parents=True)
    client = OpenRouterClient("google/gemini-3.5-flash-lite", .04, 4, api_key=local_key(),
                              structured=not args.json_mode)
    statuses = {}
    try:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "apple.txt").write_text("Яблочный пирог. Нарежьте яблоки и добавьте корицу.")
            service = Service(build_archive(root, []), "Junkie", client)
            result = service.query("Найди apple.txt", "test", "2026-10-24", "UTC")
            statuses["query"] = result.get("error_code", result["status"])
            if result["status"] == "ok":
                added = service.ingest({"path": "apple.txt"}, "test", "2026-10-24")
                statuses["metadata"] = added.get("error_code", added["status"])
                task = {"id": "test", "kind": "messages", "judge_input": {
                        "query": "Открой рецепт", "response": "Какой рецепт открыть, пирог или суп?",
                        "requested_checks": ["clarification_useful"], "context": [],
                        "clarify_candidates": [], "clarify_attribute": "topic"}}
                judgment = judge_task(task, PROMPT_PATH.read_text(), client)
                statuses["judge"] = judgment.get("error_code", judgment["status"])
    finally:
        report = {"statuses": statuses, "accounted_usd": client.accounted_spend_usd, "calls": client.calls}
        write_json(args.output, report)
        print(json.dumps({"statuses": statuses, "accounted_usd": client.accounted_spend_usd}))
    if (set(statuses.values()) != {"ok"} or len(statuses) != 3 or
            any(call["cost_usd"] is None or call["ttft_ms"] is None for call in client.calls)):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
