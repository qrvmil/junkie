"""Проверка секрета и тарифа без вызова генерации."""
import json
from pathlib import Path
from openai import APIError, APIStatusError

from junkie.openrouter import local_key, sdk_client


def main():
    out = Path("runs/connection")
    out.mkdir(parents=True, exist_ok=True)
    key = local_key()
    report = {"authenticated": False, "generation_calls": 0}
    try:
        if not key:
            raise ValueError("OPENROUTER_API_KEY secret is missing")
        client = sdk_client(key, timeout=30)
        data = client.get("/key", cast_to=dict)["data"]
        report["authenticated"] = True
        report["key_limit_usd"] = data.get("limit")
        report["key_limit_remaining_usd"] = data.get("limit_remaining")
        models = client.get("/models", cast_to=dict)["data"]
        wanted = "google/gemini-3.5-flash-lite"
        model = next((m for m in models if m["id"] == wanted), None)
        report["model"] = wanted
        report["model_available"] = model is not None
        if model:
            report["pricing"] = model.get("pricing")
            report["supported_parameters"] = model.get("supported_parameters")
    except APIStatusError as exc:
        report["error"] = f"OpenRouter HTTP {exc.status_code}"
    except (APIError, OSError, ValueError, KeyError) as exc:
        report["error"] = type(exc).__name__
    (out / "connection.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report))
    if not report["authenticated"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
