"""Common execution interface for rules, BM25 and the LLM query planner."""
from copy import copy, deepcopy
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import json
import math
from pathlib import Path
import time

from pydantic import ValidationError
from tenacity import Retrying, retry_if_exception, stop_after_attempt, wait_exponential
from .schemas import ADAPTERS
from . import telemetry as ot

from .archive import ToolError
from .openrouter import ModelError
from .retrieval import merge_rankings, normalize_search, normalize_upload_date, translation_for
from .rules import parse_query


PROMPTS = Path(__file__).with_name("prompts")
QUERY_PROMPT = (PROMPTS / "query.txt").read_text(encoding="utf-8")
METADATA_PROMPT = (PROMPTS / "metadata.txt").read_text(encoding="utf-8")


CHOOSE_PROMPT = (PROMPTS / "choose.txt").read_text(encoding="utf-8")


class StepBudget(Exception):
    pass


_workers = ThreadPoolExecutor(max_workers=8, thread_name_prefix="archive")


def bounded(seconds, function, *args, **kwargs):
    """Bound caller wait. Mutating work must operate on a private snapshot."""
    if seconds <= 0:
        raise ToolError("timeout")
    future = _workers.submit(copy_context().run, function, *args, **kwargs)
    try:
        return future.result(timeout=seconds)
    except TimeoutError:
        future.cancel()
        raise ToolError("timeout") from None


def transient(error):
    return isinstance(error, ToolError) and error.code in {"timeout", "unavailable"}


class Service:
    def __init__(self, archive, variant, client=None, max_tool_calls=8, max_model_calls=4, fault=None,
                 tool_timeout_s=10, ingestion_timeout_s=120, session=None, filename_retry=True, verify_choice=True,
                 query_prompt=QUERY_PROMPT, choose_prompt=CHOOSE_PROMPT, embeddings=None):
        self.embeddings = embeddings
        self.query_prompt, self.choose_prompt = query_prompt, choose_prompt
        self.search_version = archive.search_version
        self.session = session
        self.filename_retry, self.verify_choice = filename_retry, verify_choice
        if variant not in {"B0", "B1", "Junkie"}:
            raise ValueError("variant must be B0, B1 or Junkie")
        if type(max_tool_calls) is not int or max_tool_calls < 1 or type(max_model_calls) is not int or max_model_calls < 1:
            raise ValueError("Positive tool/model limits required")
        if any(type(value) not in (int, float) or not math.isfinite(value) or value <= 0
               for value in (tool_timeout_s, ingestion_timeout_s)):
            raise ValueError("Positive finite tool/ingestion timeouts required")
        self.archive, self.variant, self.client = archive, variant, client
        self.max_tool_calls, self.max_model_calls = max_tool_calls, max_model_calls
        self.tool_timeout_s, self.ingestion_timeout_s = tool_timeout_s, ingestion_timeout_s
        self.fault = fault or {}
        self.tool_calls = []
        self.model_calls = 0
        self.termination_reason = "completed"
        self._fault_occurrences = 0
        self.model_steps = []

    def _model(self, messages, max_tokens, purpose, timeout=None):
        if self.client is None:
            raise ModelError("missing_model_client")
        if self.model_calls >= self.max_model_calls:
            raise ModelError("model_call_budget_exhausted")
        self.model_calls += 1
        messages[0]["content"] = ot.prompt(purpose, messages[0]["content"])
        payload = json.loads(messages[-1]["content"])
        step = {"purpose": purpose, "prompt_sha256": ot.fingerprint(messages[0]["content"]),
                "input_sha256": ot.fingerprint(ot.encode(payload))}
        if purpose != "metadata":
            step["input"] = payload
        self.model_steps.append(step)
        parsed = None
        before = len(self.client.calls)
        with ot.span("model." + purpose) as current:
            ot.bind(current, step)
            try:
                kwargs = dict(max_tokens=max_tokens, purpose=purpose)
                if timeout is None:
                    value = self.client.complete_json(messages, **kwargs)
                else:
                    value = bounded(timeout, self.client.complete_json, messages, **kwargs)
                step["output"] = value
                try:
                    parsed = ADAPTERS[purpose].validate_python(value)
                except ValidationError as exc:
                    loc = exc.errors(include_input=False)[0]["loc"]
                    field = ".".join(map(str, loc[1:3])) or "action"
                    if purpose == "metadata":
                        raise ModelError("invalid_metadata") from None
                    self._invalid(field)
                return parsed.model_dump(exclude_none=True)
            except (ModelError, ToolError) as exc:
                step["error"] = exc.code
                raise
            finally:
                usage = self.client.calls[before] if len(self.client.calls) > before else {}
                ot.generation(current, step, usage)
                ot.io(current, {"chars": len(messages[-1]["content"]), "turns": len(payload.get("context", [])),
                                "candidates": len(payload.get("candidates", []))},
                      {"action": getattr(parsed, "action", None), "error": step.get("error")})

    def _invalid(self, field):
        self.model_steps[-1]["invalid_field"] = field
        raise ModelError("invalid_query_plan")

    def _fault_code(self, name):
        if self.fault.get("tool") != name:
            return None
        prerequisite = self.fault.get("after_successful_tool")
        if prerequisite and not any(call["name"] == prerequisite and call["status"] == "ok"
                                    for call in self.tool_calls):
            return None
        self._fault_occurrences += 1
        if self.fault.get("persistent") or self._fault_occurrences == self.fault.get("occurrence", 1):
            return self.fault.get("error_code", "unavailable")
        return None

    def _call(self, name, arguments, user_id, *, fuzzy_filename=False):
        attempts = Retrying(retry=retry_if_exception(transient), stop=stop_after_attempt(3),
                            wait=wait_exponential(multiplier=.05, max=.2), reraise=True)
        for attempt in attempts:
            if len(self.tool_calls) >= self.max_tool_calls:
                raise StepBudget()
            with attempt, ot.span("tool." + name, attempt=attempt.retry_state.attempt_number,
                                  fuzzy=fuzzy_filename) as current:
                started = time.perf_counter()
                call = {"name": name, "arguments": deepcopy(arguments), "status": "error", "read_doc_ids": []}
                if fuzzy_filename:
                    call["filename_fallback"] = True
                ot.bind(current, call)
                self.tool_calls.append(call)
                try:
                    injected = self._fault_code(name)
                    if injected:
                        raise ToolError(injected)
                    view = copy(self.archive)
                    if name == "search_documents":
                        result = bounded(self.tool_timeout_s, view.search, **arguments, user_id=user_id,
                                         fuzzy_filename=fuzzy_filename,
                                         ranking="overlap" if self.variant == "B0" else "bm25")
                    elif name == "get_document":
                        result = bounded(self.tool_timeout_s, view.get_document, arguments["doc_id"], user_id)
                    else:
                        raise ToolError("invalid_arguments")
                    cards = result["results"] if "results" in result else [result["result"]]
                    if "after_filters" in result:
                        call.update(after_filters=result["after_filters"], matched=result["matched"])
                        ot.attrs(current, after_filters=result["after_filters"], matched=result["matched"])
                    call.update(status="ok", read_doc_ids=result["read_doc_ids"],
                                result_ids=[c["doc_id"] for c in cards], has_more=result.get("has_more", False))
                    return result
                except ToolError as exc:
                    code = "unavailable" if name == "get_document" and exc.code == "timeout" else exc.code
                    call.update(read_doc_ids=exc.read_doc_ids, error_code=code)
                    if code != exc.code:
                        call["failure_reason"] = exc.code
                    ot.attrs(current, error_code=code)
                    if transient(exc) and len(self.tool_calls) >= self.max_tool_calls:
                        raise StepBudget() from None
                    raise ToolError(code, exc.read_doc_ids) from None
                finally:
                    call["duration_ms"] = (time.perf_counter() - started) * 1000
                    ot.io(current, {"filters": sorted(arguments.get("filters", {})),
                                    "chars": len(arguments.get("query", "")), "order": arguments.get("order_by")},
                          {"read": len(call["read_doc_ids"]), "results": len(call.get("result_ids", [])),
                           "more": call.get("has_more"), "status": call["status"]})

    def _plan(self, query, now, timezone, context, user_id):
        if self.variant != "Junkie":
            return {"action": "search", **parse_query(query, now, timezone)}, False
        selected = []
        truncated = False
        remaining = 16000
        for turn in reversed((context or [])[-6:]):
            if not isinstance(turn, dict) or turn.get("role") not in {"user", "assistant"}:
                continue
            content = str(turn.get("content", ""))
            retained_content = content[:min(4000, remaining)]
            truncated = truncated or len(retained_content) < len(content)
            row = {"role": turn["role"], "content": retained_content}
            ids = turn.get("result_doc_ids")
            if isinstance(ids, list):
                row["result_doc_ids"] = [d for d in ids[:5] if isinstance(d, str)]
                if self.search_version >= 2 and turn["role"] == "assistant":
                    sizes = {d: doc["text_bytes"] for d in row["result_doc_ids"]
                             if (doc := self.archive.documents.get(d)) and doc["owner_id"] == user_id
                             and doc["searchable"]}
                    if sizes:
                        row["result_bytes"] = sizes
            selected.append(row)
            remaining -= len(retained_content)
            if remaining <= 0:
                break
        selected.reverse()
        payload = {"query": query[:8000], "now": now, "timezone": timezone, "context": selected}
        truncated = truncated or len(selected) < len(context or [])
        with ot.span("state.context", hit=bool(selected), evicted=truncated, query_clipped=len(query) > 8000) as state:
            ot.io(state, {"available": len(context or [])},
                  {"retained": len(selected), "chars": 16000 - remaining,
                   "documents": sum(len(t.get("result_doc_ids", [])) for t in selected)})
        truncated = truncated or len(query) > 8000
        value = self._model([{"role": "system", "content": self.query_prompt},
                             {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}], 900, "query")
        if self.search_version >= 2 and value["action"] == "search":
            normalize_search(value, payload["query"], selected)
            if self.search_version >= 3:
                normalize_upload_date(value, payload["query"], now, timezone)
        if value["action"] == "get_document":
            if not any(value["doc_id"] in turn.get("result_doc_ids", [])
                       for turn in selected if turn["role"] == "assistant"):
                self.model_steps[-1]["invalid_field"] = "doc_id:not_in_history"
                return {"action": "refuse"}, truncated
        return value, truncated

    def _observations(self, cards, user_id):
        observations = []
        for card in cards:
            document = self.archive.documents.get(card["doc_id"], {})
            permitted = document.get("owner_id") == user_id
            openable = False
            if permitted and card.get("source") == "saved://" + card["doc_id"]:
                try:
                    bounded(self.tool_timeout_s, self.archive.resolve_source, card["source"], user_id)
                    openable = True
                except (ToolError, OSError):
                    pass
            observations.append({"doc_id": card["doc_id"], "openable": openable,
                                 "snippet_supported": permitted and isinstance(card.get("snippet"), str)
                                 and bool(card["snippet"]) and card["snippet"] in document.get("text", "")})
        return {"source_checks": observations}

    def _finish(self, result, started, tool_start, model_start):
        result["trace"] = {"complete": True, "calls": deepcopy(self.tool_calls[tool_start:])}
        if self.model_steps:
            result["trace"]["model_steps"] = deepcopy(self.model_steps)
        result["llm_usage"] = {"complete": True,
                               "calls": deepcopy(self.client.calls[model_start:]) if self.client else []}
        result["elapsed_ms"] = (time.perf_counter() - started) * 1000
        return result

    @ot.request
    def query(self, query, user_id, now, timezone, context=None):
        self.model_steps = []
        started, tool_start = time.perf_counter(), len(self.tool_calls)
        model_start = len(self.client.calls) if self.client else 0
        self.termination_reason = "completed"
        result = {"status": "ok", "action": "search", "result_doc_ids": [], "results": []}
        try:
            with ot.span("plan") as current:
                plan, truncated = self._plan(query, now, timezone, context, user_id)
                ot.io(current, {"turns": len(context or []), "chars": len(query)},
                      {"action": plan["action"], "filters": sorted(plan.get("filters", {})),
                       "open_first": plan.get("open_first", False), "truncated": truncated})
            result["context_truncated"] = truncated
            if plan["action"] == "refuse":
                result.update(action="refuse", response="Могу искать только в вашем архиве.")
            elif plan["action"] == "clarify":
                result.update(action="clarify", response=plan["question"])
            else:
                has_more = False
                if plan["action"] == "get_document":
                    opened = self._call("get_document", {"doc_id": plan["doc_id"]}, user_id)
                    cards = [opened["result"]]
                else:
                    arguments = {"query": plan["query"], "filters": plan.get("filters", {}),
                                 "order_by": plan.get("order_by", "relevance"), "limit": 5}
                    result["parsed_query"] = {"filters": arguments["filters"], "order_by": arguments["order_by"]}
                    found = self._call("search_documents", arguments, user_id)
                    cards, has_more = found["results"], found["has_more"]
                    if self.variant == "Junkie" and self.filename_retry and not cards and arguments["filters"].get("filename"):
                        retry = deepcopy(arguments)
                        filename = retry["filters"].pop("filename")
                        if Path(filename).suffix.lower() in {".pdf", ".docx", ".pptx", ".txt", ".md", ".html", ".tex"} and not any(c in filename for c in '/"\n'):
                            retry["query"] = '"' + filename + '"'
                            found = self._call("search_documents", retry, user_id, fuzzy_filename=True)
                            cards, has_more = found["results"], found["has_more"]
                    alternate = translation_for(plan) if self.variant == "Junkie" and self.search_version >= 2 else None
                    if alternate:
                        translated = self._call("search_documents", dict(arguments, query=alternate), user_id)
                        with ot.span("rank.merge") as rank:
                            cards, has_more = merge_rankings(found, translated, arguments["limit"])
                            ot.io(rank, {"primary": len(found["results"]), "translated": len(translated["results"])},
                                  {"retained": len(cards), "more": has_more})
                    verify_item = plan.get("verify_item", False) and self.verify_choice
                    if (self.embeddings is not None and self.variant != "B0" and arguments["query"].strip()
                            and not arguments["filters"].get("filename") and arguments["order_by"] == "relevance"
                            and not plan.get("open_first") and not verify_item):
                        from .embeddings import MODEL, REVISION
                        with ot.span("rank.hybrid", model=MODEL, revision=REVISION) as current:
                            cards, has_more, ranking = bounded(
                                self.tool_timeout_s, self.archive.hybrid, self.embeddings,
                                query, user_id, arguments["filters"], cards, has_more)
                            result["ranking"] = ranking
                            ot.io(current, {"candidates": ranking["candidates"], "lexical": len(ranking["lexical"])},
                                  {"dense": len(ranking["dense"]), "returned": len(cards),
                                   "new": len(set(ranking["merged"]) - set(ranking["lexical"]))})
                    if (plan.get("open_first") or verify_item) and cards:
                        chosen_id = cards[0]["doc_id"]
                        if self.variant == "Junkie" and self.verify_choice and (len(cards) > 1 or verify_item):
                            choices = [{"doc_id": c["doc_id"], "title": c["title"][:180],
                                        "filename": Path(self.archive.documents[c["doc_id"]]["path"]).name}
                                       for c in cards]
                            decision = self._model([{"role":"system","content":self.choose_prompt},
                                {"role":"user","content":json.dumps({"query":query[:8000], "search_terms":arguments["query"],
                                 "candidates":choices}, ensure_ascii=False)}], 300, "choose")
                            if decision["action"] == "clarify":
                                result.update(action="clarify", response=decision["question"])
                                return self._finish(result, started, tool_start, model_start)
                            if decision.get("action") == "no_result":
                                result.update(action="no_result", response="Подходящий документ не найден.")
                                return self._finish(result, started, tool_start, model_start)
                            chosen_id = decision.get("doc_id")
                            if decision.get("action") != "open" or chosen_id not in [c["doc_id"] for c in cards]:
                                self._invalid("choose.action_or_doc_id")
                        opened = self._call("get_document", {"doc_id": chosen_id}, user_id)
                        cards, has_more = [opened["result"]], False
                result.update(result_doc_ids=[c["doc_id"] for c in cards], results=cards,
                              has_more=has_more)
                with ot.span("sources.verify") as current:
                    result["observations"] = self._observations(cards, user_id)
                    checks = result["observations"]["source_checks"]
                    ot.io(current, {"cards": len(cards)}, {"openable": sum(c["openable"] for c in checks),
                          "supported": sum(c["snippet_supported"] for c in checks)})
                if cards:
                    response = "Найдено: " + "; ".join(card["title"] for card in cards) + "."
                    if has_more:
                        response += " Есть и другие совпадения. Уточните тему, формат или дату, чтобы сузить поиск."
                    result["response"] = response
                else:
                    result.update(action="no_result", response="Подходящих материалов не найдено. Попробуйте уточнить запрос.")
        except StepBudget:
            self.termination_reason = "budget_exhausted"
            result.update(action="refuse", reason="step_budget_exhausted",
                          response="Достигнут лимит шагов. Поиск остановлен.")
        except ToolError as exc:
            if exc.code == "not_found_or_forbidden":
                result.update(action="refuse", reason=exc.code, response="Документ недоступен в вашем архиве.")
            else:
                self.termination_reason = "tool_error"
                result.update(status="error", error_code=exc.code, response="Инструмент временно недоступен.")
        except ModelError as exc:
            self.termination_reason = "model_error"
            result.update(status="error", error_code=exc.code, response="Не удалось обработать запрос.")
        return self._finish(result, started, tool_start, model_start)

    @ot.request
    def ingest(self, input, user_id, now, doc_id=None):
        self.model_steps = []
        started, tool_start = time.perf_counter(), len(self.tool_calls)
        model_start = len(self.client.calls) if self.client else 0
        self.termination_reason = "completed"
        result = {"status": "error", "action": "ingest"}
        try:
            with ot.span("tool.ingest", attempt=1) as current:
                # A timed-out parser may finish later, but cannot publish its copy.
                staging = copy(self.archive)
                staging.documents = self.archive.documents.copy()
                staging._indexes = {}
                result = bounded(self.ingestion_timeout_s, staging.ingest, input, user_id, now, doc_id=doc_id)
                if result["action"] == "ingest":
                    self.archive.documents = staging.documents
                    self.archive._indexes.clear()
                ot.io(current, {"generated": "generator" in input},
                      {"action": result["action"], "reason": result.get("reason"),
                       "chars": len(result.get("extracted_text", ""))})
            if result["action"] == "ingest" and self.variant == "Junkie":
                text = result["extracted_text"]
                remaining = self.ingestion_timeout_s - (time.perf_counter() - started)
                value = self._model([{"role": "system", "content": METADATA_PROMPT},
                                     {"role": "user", "content": json.dumps({"filename": input.get("path", ""),
                                          "document_text": text[:40000]}, ensure_ascii=False)}], 1200, "metadata", remaining)
                value["uploaded_at"] = result["metadata"]["uploaded_at"]
                result["metadata"] = value
                self.archive.documents[result["document_id"]]["metadata"] = deepcopy(value)
                result["metadata_context_truncated"] = len(text) > 40000
        except ToolError as exc:
            result.update(status="timeout" if exc.code == "timeout" else "error", error_code=exc.code)
            self.termination_reason = "tool_error"
            if self.client and len(self.client.calls) > model_start:
                call = self.client.calls[-1]
                if call.get("status") == "error":
                    call.setdefault("error_code", exc.code)
        except ModelError as exc:
            result.update(status="error", error_code=exc.code)
            self.termination_reason = "model_error"
        return self._finish(result, started, tool_start, model_start)
