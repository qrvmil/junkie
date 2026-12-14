"""OpenTelemetry instrumentation. Only the local evaluation bundle holds replay payloads."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import hashlib
import inspect
import json
import time
from threading import Lock

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import ConsoleSpanExporter, SimpleSpanProcessor
from opentelemetry.trace import StatusCode, format_span_id, format_trace_id

_tracer = ContextVar("junkie_tracer", default=trace.NoOpTracer())
_run = ContextVar("series", default="local")
_case = ContextVar("evaluation_case", default={})
_prompts = ContextVar("pinned_prompts", default={})
LF = "langfuse.observation."


def fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest()


def encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _line(item):
    return encode({"trace_id": format_trace_id(item.context.trace_id),
                   "span_id": format_span_id(item.context.span_id),
                   "parent_id": format_span_id(item.parent.span_id) if item.parent else None,
                   "name": item.name, "start_ns": item.start_time,
                   "duration_ms": (item.end_time - item.start_time) / 1e6,
                   "status": item.status.status_code.name, "attributes": dict(item.attributes)}) + "\n"


class _Writer:
    def __init__(self, stream):
        self.stream, self.lock = stream, Lock()

    def write(self, text):
        with self.lock:
            self.stream.write(text)

    def flush(self):
        with self.lock:
            self.stream.flush()


@contextmanager
def recording(path, *, langfuse=False, versions=None):
    """Use a private provider per experiment, never auto-instrument HTTP or capture exceptions."""
    provider = TracerProvider(shutdown_on_exit=False)
    client = None
    with path.open("x", encoding="utf-8") as output:
        provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter(out=_Writer(output), formatter=_line)))
        token = _tracer.set(provider.get_tracer("junkie"))
        pins = {}
        pin_token = _prompts.set(pins)
        try:
            if langfuse:
                from langfuse import Langfuse
                client = Langfuse(tracer_provider=provider)
                for name, version in (versions or {}).items():
                    pins[name] = client.get_prompt("junkie-" + name, version=version)
            yield
        finally:
            _prompts.reset(pin_token)
            _tracer.reset(token)
            if client:
                client.flush()
            provider.shutdown()


def prompt(name, local):
    pinned = _prompts.get().get(name)
    if pinned is not None and pinned.prompt != local:
        raise ValueError(f"Langfuse prompt differs from frozen local {name}")
    return pinned.prompt if pinned is not None else local


@contextmanager
def run_scope(name):
    token = _run.set(name)
    try:
        yield
    finally:
        _run.reset(token)


@contextmanager
def case_scope(case_id, dataset):
    token = _case.set({"case": case_id, "dataset": dataset})
    try:
        yield
    finally:
        _case.reset(token)


@contextmanager
def span(name, *, root=False, **fields):
    with _tracer.get().start_as_current_span(
        name, context=Context() if root else None, record_exception=False, set_status_on_exception=False
    ) as current:
        attrs(current, **fields)
        try:
            yield current
        except BaseException as exc:
            current.set_status(StatusCode.ERROR)
            attrs(current, failure=type(exc).__name__)
            raise


def attrs(current, **fields):
    for key, value in fields.items():
        if value is not None:
            current.set_attribute(key, encode(value) if isinstance(value, (dict, list)) else value)


def io(current, incoming, outgoing):
    attrs(current, **{LF + "input": encode(incoming), LF + "output": encode(outgoing)})


def bind(current, step):
    if current.is_recording():
        step["span_id"] = format_span_id(current.get_span_context().span_id)


def generation(current, step, usage):
    purpose = step["purpose"]
    pinned = _prompts.get().get(purpose)
    model = usage.get("actual_model") or usage.get("model")
    tokens = {k: usage.get(k + "_tokens") for k in ("input", "output") if usage.get(k + "_tokens") is not None}
    cost = usage.get("cost_usd")
    attrs(current, model=model, prompt_sha256=step["prompt_sha256"],
          input_tokens=tokens.get("input"), output_tokens=tokens.get("output"),
          cost_usd=cost, ttft_ms=usage.get("ttft_ms"), finish_reason=usage.get("finish_reason"),
          attempted=bool(usage), **{LF + "type": "generation", LF + "model.name": model,
          LF + "usage_details": tokens, LF + "cost_details": {"total": cost} if cost is not None else None,
          LF + "prompt.name": "junkie-" + purpose if pinned else None,
          LF + "prompt.version": pinned.version if pinned else None})


def request(fn):
    signature = inspect.signature(fn)

    @wraps(fn)
    def traced(self, *args, **kwargs):
        params = signature.bind(self, *args, **kwargs).arguments
        user = params["user_id"]
        with span("request." + fn.__name__, root=True, series=_run.get(), variant=self.variant, **_case.get()) as root:
            started = time.perf_counter()
            history = params.get("context")
            if self.session:
                with span("state.read") as state:
                    if history is None and fn.__name__ == "query":
                        history = self.session.history(user)
                        params["context"] = history
                    io(state, {"scope": "owner/session"}, {"turns": len(history or [])})
            before = self.archive.size(user)
            try:
                result = fn(**params)
            except Exception as exc:
                if not _case.get():
                    raise
                result = {"status": "error", "error_type": type(exc).__name__, "result_doc_ids": [],
                          "trace": {"complete": False, "calls": []}}
                attrs(root, failure=type(exc).__name__)
                self.termination_reason = "internal_error"
            with span("state.write") as state:
                if self.session:
                    self.session.save(self.archive, user, params.get("query"), result)
                after = self.archive.size(user)
                io(state, {"documents": before[0]}, {"documents": after[0],
                   "session_saved": bool(self.session), "source_saved": result.get("observations", {}).get("source_saved", False)})
            result["elapsed_ms"] = elapsed = (time.perf_counter() - started) * 1000
            if root.is_recording():
                result["trace_id"] = format_trace_id(root.get_span_context().trace_id)
            attrs(root, e2e_ms=elapsed, action=result.get("action"), outcome=result["status"],
                  error_code=result.get("error_code"), termination=self.termination_reason,
                  escalated=result.get("action") == "escalate", documents=after[0],
                  archive_bytes=after[1], growth_bytes=after[1] - before[1],
                  evicted=bool(result.get("context_truncated") or result.get("metadata_context_truncated")))
            io(root, {"query_chars": len(params.get("query", "")), "turns": len(history or [])},
               {"action": result.get("action"), "results": len(result.get("result_doc_ids", [])),
                "reason": result.get("reason")})
            if result["status"] != "ok":
                root.set_status(StatusCode.ERROR)
            return result
    return traced
