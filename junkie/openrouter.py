"""Single OpenAI SDK transport. Each billable attempt has exactly one ledger entry."""
from copy import copy
from pathlib import Path
from threading import Lock
import json
import math
import os
import time

import httpx

from openai import APIError, APIStatusError, OpenAI

from .schemas import response_format

DEFAULT_MODEL = "google/gemini-3.5-flash-lite"


def local_key():
    key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if key:
        return key
    path = Path(__file__).resolve().parents[1] / ".openrouter-key"
    if path.is_file() and not path.is_symlink():
        if path.stat().st_mode & 0o077:
            raise ValueError("Restrict .openrouter-key permissions to 0600")
        return path.read_text().strip()
    return ""


def sdk_client(key, timeout):
    return OpenAI(api_key=key, base_url="https://openrouter.ai/api/v1",
                  timeout=timeout, max_retries=0)


class ModelError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class OpenRouterClient:
    temperature = 0

    def __init__(self, model, budget_usd, max_calls, api_key=None,
                 input_price=.30, output_price=2.50, timeout=60, *, structured=True):
        if (not isinstance(model, str) or not model.strip() or type(max_calls) is not int or max_calls < 1
                or any(type(x) not in (float, int) or not math.isfinite(x) or x <= 0
                       for x in (budget_usd, input_price, output_price, timeout))):
            raise ValueError("Model, positive budget/rates/timeout and max_calls are required")
        self.model = model
        self.reasoning_effort = "minimal" if model in {
            DEFAULT_MODEL, "google/gemini-3.5-flash-lite-20260721"} else None
        self.budget_usd, self.max_calls = budget_usd, max_calls
        self.input_price, self.output_price = input_price, output_price
        self.timeout, self.structured = timeout, structured
        key = api_key if api_key is not None else os.environ.get("OPENROUTER_API_KEY")
        self.sdk = sdk_client(key, timeout) if key else None
        self.calls = []
        self.accounted_spend_usd = 0.0
        self._ledger = self
        self._lock = Lock()

    def for_request(self):
        """Share SDK, call ceiling and dollars, isolate the per-request trace."""
        client = copy(self)
        client.calls = []
        return client

    def _account(self, call, usage):
        for source, target in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens")):
            value = getattr(usage, source, None)
            if type(value) is int and value >= 0:
                call[target] = value
        reasoning = getattr(getattr(usage, "completion_tokens_details", None), "reasoning_tokens", None)
        if type(reasoning) is int and reasoning >= 0:
            call["reasoning_tokens"] = reasoning
        price = getattr(usage, "cost", None)
        if type(price) in (int, float) and math.isfinite(price) and price >= 0:
            previous = call["cost_usd"]
            with self._lock:
                self._ledger.accounted_spend_usd += price - (previous if previous is not None else call["reserved_cost_usd"])
            call["cost_usd"] = price

    def complete_json(self, messages, max_tokens=1200, purpose="query"):
        if self.sdk is None:
            raise ModelError("missing_api_key")
        if type(max_tokens) is not int or max_tokens < 1 or not isinstance(messages, list) or not messages:
            raise ValueError("Positive max_tokens and nonempty messages required")
        fmt = response_format(purpose) if self.structured else {"type": "json_object"}
        input_bytes = len(json.dumps([messages, fmt], ensure_ascii=False).encode()) + 1024
        reserve = (input_bytes * self.input_price + max_tokens * self.output_price) / 1e6
        call = {"model": self.model, "purpose": purpose, "status": "error",
                "input_tokens": None, "output_tokens": None, "cost_usd": None, "ttft_ms": None,
                "reserved_cost_usd": reserve, "reasoning_effort": self.reasoning_effort,
                "response_format": fmt["type"], "finish_reason": None}
        with self._lock:
            if len(self._ledger.calls) >= self.max_calls:
                raise ModelError("model_call_budget_exhausted")
            if self._ledger.accounted_spend_usd + reserve > self.budget_usd:
                raise ModelError("cost_budget_exhausted")
            self._ledger.accounted_spend_usd += reserve
            self._ledger.calls.append(call)
            if self is not self._ledger:
                self.calls.append(call)
        started = time.perf_counter()
        extra = {"provider": {"max_price": {"prompt": self.input_price, "completion": self.output_price,
                                            "request": 0}, "allow_fallbacks": False,
                              "require_parameters": True}}
        if self.reasoning_effort:
            extra["reasoning"] = {"effort": self.reasoning_effort}
        try:
            pieces = []
            with self.sdk.chat.completions.create(
                model=self.model, messages=messages, max_tokens=max_tokens,
                **({"temperature": self.temperature} if self.temperature is not None else {}),
                response_format=fmt, stream=True, stream_options={"include_usage": True}, extra_body=extra
            ) as stream:
                for chunk in stream:
                    if chunk.usage:
                        self._account(call, chunk.usage)
                    call.update(generation_id=chunk.id, actual_model=chunk.model)
                    if getattr(chunk, "provider", None):
                        call["provider"] = chunk.provider
                    if not chunk.choices:
                        continue
                    choice = chunk.choices[0]
                    if choice.finish_reason:
                        call["finish_reason"] = choice.finish_reason
                    if choice.delta.content:
                        if not pieces:
                            call["ttft_ms"] = (time.perf_counter() - started) * 1000
                        pieces.append(choice.delta.content)
            if call["finish_reason"] != "stop":
                call["error_code"] = "incomplete_generation"
                raise ModelError(call["error_code"])
            call["response_issue"] = "json"
            value = json.loads("".join(pieces))
            call["response_issue"] = "shape"
            if self.structured and purpose in {"query", "choose"}:
                value = value["decision"]
            if not isinstance(value, dict):
                raise ValueError("JSON object required")
            if self.structured and purpose == "judge" and isinstance(value.get("checks"), dict):
                value["checks"] = {k: v for k, v in value["checks"].items() if v is not None}
            del call["response_issue"]
            call["status"] = "ok"
            return value
        except APIStatusError as exc:
            call["error_code"] = f"http_{exc.status_code}"
        except (APIError, httpx.HTTPError, TimeoutError, OSError):
            call["error_code"] = "model_unavailable"
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            call["error_code"] = "invalid_model_response"
        finally:
            call["duration_ms"] = (time.perf_counter() - started) * 1000
        raise ModelError(call["error_code"])
