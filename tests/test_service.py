import json
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from types import SimpleNamespace
import tempfile
import time
import unittest
from unittest.mock import patch

from junkie.archive import build_archive
from junkie.openrouter import ModelError, OpenRouterClient
from junkie.service import Service


class FakeClient:
    def __init__(self, answers):
        self.answers = iter(answers)
        self.calls = []
        self.messages = []

    def complete_json(self, messages, max_tokens=1200, purpose="query"):
        self.calls.append({"model": "test", "input_tokens": 1, "output_tokens": 1, "cost_usd": .001})
        self.messages.append(messages)
        answer = next(self.answers)
        if isinstance(answer, Exception):
            raise answer
        return answer


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "apple.txt").write_text("Apple pie recipe with cinnamon and flour.")
        (self.root / "private.txt").write_text("SECRET_PRIVATE_CONTENT")
        self.archive = build_archive(self.root, [
            {"doc_id": "a", "path": "apple.txt", "owner_id": "u", "uploaded_at": "2026-10-24", "source_type": "file"},
            {"doc_id": "b", "path": "private.txt", "owner_id": "other", "uploaded_at": "2026-10-24", "source_type": "file"}])

    def query(self, service, query="apple", **kwargs):
        return service.query(query, "u", "2026-10-24T12:00:00+03:00", "Europe/Moscow", **kwargs)

    def test_baseline_never_calls_model_and_ignores_history(self):
        service = Service(self.archive, "B1", FakeClient([]))
        output = self.query(service, context=[{"role": "assistant", "content": "irrelevant", "result_doc_ids": ["b"]}])
        self.assertEqual(output["status"], "ok")
        self.assertEqual(output["result_doc_ids"], ["a"])
        self.assertEqual(output["llm_usage"]["calls"], [])
        self.assertNotIn("b", output["trace"]["calls"][0]["read_doc_ids"])

    def test_context_truncation_reports_a_partially_kept_turn(self):
        for oldest_length in (1000, 3000):
            with self.subTest(oldest_length=oldest_length):
                context = [{"role": "user", "content": "a" * oldest_length}]
                context.extend({"role": "assistant", "content": str(index) * 3000} for index in range(1, 6))
                client = FakeClient([{"action": "clarify", "question": "Which recipe?"}])
                output = self.query(Service(self.archive, "Junkie", client), context=context)

                model_context = json.loads(client.messages[0][1]["content"])["context"]
                self.assertEqual(model_context, [{"role": "user", "content": "a" * 1000}, *context[1:]])
                self.assertEqual(output["context_truncated"], oldest_length > 1000)

    def test_direct_open_and_ownership(self):
        client = FakeClient([{"action": "get_document", "doc_id": "a"},
                             {"action": "get_document", "doc_id": "b"}])
        service = Service(self.archive, "Junkie", client)
        good = self.query(service, "открой первый", context=[{"role": "assistant", "result_doc_ids": ["a"], "content": "нашёл"}])
        self.assertEqual(good["result_doc_ids"], ["a"])
        self.assertTrue(good["observations"]["source_checks"][0]["snippet_supported"])
        bad = self.query(service, "открой b")
        self.assertEqual(bad["action"], "refuse")
        self.assertEqual(bad["trace"]["calls"], [])
        self.assertNotIn("SECRET_PRIVATE_CONTENT", json.dumps(bad))

    def test_source_observation_checks_the_actual_source(self):
        service = Service(self.archive, "B0")
        card = self.archive.get_document("a", "u")["result"]
        self.assertTrue(service._observations([card], "u")["source_checks"][0]["openable"])
        card["source"] = "saved://b"
        self.assertFalse(service._observations([card], "u")["source_checks"][0]["openable"])

    def test_ordered_midway_fault_is_retried(self):
        service = Service(self.archive, "Junkie", FakeClient([
            {"action": "search", "query": "apple", "filters": {}, "open_first": True}]),
            fault={"tool": "get_document", "occurrence": 1, "error_code": "unavailable"})
        result = self.query(service)
        self.assertEqual(result["result_doc_ids"], ["a"])
        self.assertEqual([(c["name"], c["status"]) for c in result["trace"]["calls"]],
                         [("search_documents", "ok"), ("get_document", "error"), ("get_document", "ok")])

    def test_persistent_fault_stops_at_budget(self):
        service = Service(self.archive, "B0", max_tool_calls=3,
                          fault={"tool": "search_documents", "persistent": True, "error_code": "unavailable"})
        output = self.query(service)
        self.assertEqual(output["reason"], "step_budget_exhausted")
        self.assertEqual(service.termination_reason, "budget_exhausted")
        self.assertEqual(len(output["trace"]["calls"]), 3)
        self.assertEqual(self.query(service)["trace"]["calls"], [])

    def test_midway_fault_requires_successful_search(self):
        service = Service(self.archive, "Junkie", FakeClient([
            {"action": "get_document", "doc_id": "a"},
            {"action": "search", "query": "apple", "filters": {}, "open_first": True}]),
            fault={"tool": "get_document", "occurrence": 1, "error_code": "unavailable",
                   "after_successful_tool": "search_documents"})
        direct = self.query(service, context=[{"role":"assistant","result_doc_ids":["a"]}])
        self.assertEqual([c["status"] for c in direct["trace"]["calls"]], ["ok"])
        searched = self.query(service)
        self.assertEqual([(c["name"], c["status"]) for c in searched["trace"]["calls"]],
                         [("search_documents", "ok"), ("get_document", "error"), ("get_document", "ok")])

    def test_invalid_filter_not_executed(self):
        service = Service(self.archive, "Junkie", FakeClient([
            {"action": "search", "query": "x", "filters": {"owner_id": "other"}}]))
        output = self.query(service)
        self.assertEqual(output["status"], "error")
        self.assertEqual(output["trace"]["model_steps"][0]["invalid_field"], "filters.owner_id")
        self.assertEqual(output["trace"]["calls"], [])

    def test_ambiguous_open_only_uses_allowed_candidates(self):
        (self.root / "apple-v2.txt").write_text("apple revised recipe")
        self.archive.ingest({"path":"apple-v2.txt"}, "u", "2026-10-24", doc_id="v2")
        plan = {"action":"search","query":"apple","filters":{},"open_first":True}
        for answer, status in [({"action":"clarify","question":"Какая версия рецепта нужна?"}, "ok"),
                               ({"action":"open","doc_id":"b"}, "error")]:
            client = FakeClient([plan, answer])
            result = self.query(Service(self.archive, "Junkie", client), "открой рецепт")
            self.assertEqual(result["status"], status)
            self.assertEqual([c["name"] for c in result["trace"]["calls"]], ["search_documents"])
            self.assertEqual(result["result_doc_ids"], [])
            self.assertNotIn("private.txt", client.messages[1][1]["content"])
            if status == "ok":
                self.assertEqual(result["action"], "clarify")

    def test_filename_retry_is_visible_in_trace(self):
        (self.root / "pineapple.txt").write_text("tropical fruit")
        self.archive.ingest({"path":"pineapple.txt"}, "u", "2026-10-24", doc_id="fruit")
        client = FakeClient([{"action":"search","query":"","filters":{"filename":"pineaple.txt"}}])
        result = self.query(Service(self.archive, "Junkie", client), "найди pineaple.txt")
        self.assertEqual(result["result_doc_ids"], ["fruit"])
        self.assertTrue(result["trace"]["calls"][1]["filename_fallback"])

    def test_invalid_ingestion_gated_before_model(self):
        client = FakeClient([])
        service = Service(self.archive, "Junkie", client)
        output = service.ingest({"generator": "repeat_byte", "byte": "x", "size_bytes": 26214401,
                                 "filename": "large.txt"}, "u", "2026-10-24T12:00:00+03:00")
        self.assertEqual(output["action"], "reject")
        self.assertEqual(output["reason"], "too_large")
        self.assertEqual(client.calls, [])

    def test_translation_keeps_constraints_owner_and_unique_ids(self):
        (self.root / "recipe.txt").write_text("Яблочный пирог с мёдом")
        self.archive.ingest({"path": "recipe.txt"}, "u", "2026-10-24", doc_id="recipe")
        model = FakeClient([{"action": "search", "query": "apple", "translation": "пирог apple private",
                             "filters": {"format": "txt"}}])
        result = self.query(Service(self.archive, "Junkie", model), "apple pie")
        self.assertEqual(set(result["result_doc_ids"]), {"a", "recipe"})
        self.assertEqual(len(result["result_doc_ids"]), 2)
        self.assertEqual(len(result["trace"]["calls"]), 2)
        for call in result["trace"]["calls"]:
            self.assertEqual(call["arguments"]["filters"], {"format": "txt"})
            self.assertNotIn("b", call["read_doc_ids"])

    def test_filter_followup_keeps_url_source_without_searching_for_links(self):
        model = FakeClient([{"action": "search", "query": "links", "translation": "ссылки",
                             "filters": {"format": "txt"}}])
        result = self.query(Service(self.archive, "Junkie", model), "only txt",
                            context=[{"role": "user", "content": "my saved links"}])
        self.assertEqual(result["action"], "no_result")
        self.assertEqual(len(result["trace"]["calls"]), 1)
        args = result["trace"]["calls"][0]["arguments"]
        self.assertEqual(args["query"], "")
        self.assertEqual(args["filters"], {"source_type": "url", "format": "txt"})

    def test_incidental_match_is_checked_even_for_one_candidate(self):
        model = FakeClient([{"action": "search", "query": "apple receipt", "verify_item": True},
                            {"action": "no_result"}])
        result = self.query(Service(self.archive, "Junkie", model), "my apple receipt")
        self.assertEqual(result["action"], "no_result")
        self.assertEqual(result["result_doc_ids"], [])
        self.assertEqual([s["purpose"] for s in result["trace"]["model_steps"]], ["query", "choose"])
        self.assertNotIn("cinnamon", model.messages[1][1]["content"])

    def test_calendar_filter_clears_only_inventory_words_and_uses_local_year(self):
        bounds = {"gte": "2025-10-24", "lt": "2025-10-25"}
        plan = {"action": "search", "query": "загрузила в октябре", "filters": {"uploaded_at": bounds}}
        model = FakeClient([plan, dict(plan, query="груша"), plan])
        service = Service(self.archive, "Junkie", model)
        inventory = self.query(service, "что загрузила 24 октября")
        self.assertEqual(inventory["result_doc_ids"], ["a"])
        self.assertEqual(inventory["trace"]["calls"][0]["arguments"]["query"], "")
        topic = self.query(service, "груша, загрузила 24 октября")
        self.assertEqual(topic["action"], "no_result")
        self.assertEqual(topic["trace"]["calls"][0]["arguments"]["query"], "груша")
        explicit = self.query(service, "что загрузила 24 октября 2025")
        self.assertEqual(explicit["action"], "no_result")
        self.assertEqual(explicit["parsed_query"]["filters"]["uploaded_at"], bounds)

    def test_comparative_history_only_includes_owned_document_sizes(self):
        model = FakeClient([{"action": "get_document", "doc_id": "a"}])
        self.query(Service(self.archive, "Junkie", model), "the shorter one",
                   context=[{"role": "assistant", "result_doc_ids": ["a", "b", "missing"]}])
        turn = json.loads(model.messages[0][1]["content"])["context"][0]
        self.assertEqual(turn["result_bytes"], {"a": self.archive.documents["a"]["text_bytes"]})

    def test_search_timeout_retries_in_worker(self):
        service = Service(self.archive, "B0", tool_timeout_s=.01)
        with patch.object(self.archive, "search", side_effect=lambda **kwargs: time.sleep(.05)):
            with ThreadPoolExecutor(max_workers=1) as pool:
                result = pool.submit(self.query, service).result(timeout=2)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error_code"], "timeout")
        self.assertEqual([c["error_code"] for c in result["trace"]["calls"]], ["timeout"] * 3)

    def test_ingestion_timeout_escapes_parser_exception_handler(self):
        service = Service(self.archive, "Junkie", FakeClient([]), ingestion_timeout_s=.01)
        with patch.object(self.archive, "_add", side_effect=lambda *args, **kwargs: time.sleep(.05)):
            result = service.ingest({"path": "apple.txt"}, "u", "2026-10-24T12:00:00+03:00", "new")
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(result["error_code"], "timeout")
        self.assertEqual(result["llm_usage"]["calls"], [])

    def test_get_timeout_keeps_declared_tool_error_code(self):
        service = Service(self.archive, "Junkie", FakeClient([
            {"action": "get_document", "doc_id": "a"}]), tool_timeout_s=.01)
        with patch.object(self.archive, "get_document", side_effect=lambda *args: time.sleep(.05)):
            result = self.query(service, context=[{"role":"assistant","result_doc_ids":["a"]}])
        self.assertEqual(result["error_code"], "unavailable")
        self.assertTrue(all(c["error_code"] == "unavailable" and c["failure_reason"] == "timeout"
                            for c in result["trace"]["calls"]))

    def test_ingestion_deadline_includes_metadata_generation(self):
        client = FakeClient([])
        service = Service(self.archive, "Junkie", client, ingestion_timeout_s=.01)
        with patch.object(client, "complete_json", side_effect=lambda *args, **kwargs: time.sleep(.05)):
            result = service.ingest({"path": "apple.txt"}, "u", "2026-10-24T12:00:00+03:00", "new")
        self.assertEqual(result["status"], "timeout")
        self.assertTrue(result["observations"]["source_saved"])

    def test_metadata_stored_and_usage_recorded(self):
        client = FakeClient([{"title": "Apple pie", "topic": "Cooking", "description": "Recipe",
                              "tags": ["apple", "pie", "cinnamon"]}])
        service = Service(self.archive, "Junkie", client)
        output = service.ingest({"path": "apple.txt", "source_type": "file"}, "u", "2026-10-24T12:00:00+03:00", "new")
        self.assertEqual(output["metadata"]["title"], "Apple pie")
        self.assertEqual(self.archive.documents["new"]["metadata"]["title"], "Apple pie")
        self.assertEqual(len(output["llm_usage"]["calls"]), 1)
        self.assertNotIn("SECRET_PRIVATE_CONTENT", json.dumps(client.messages))

    def test_model_failure_not_fabricated_success(self):
        output = self.query(Service(self.archive, "Junkie", FakeClient([ModelError("model_unavailable")])))
        self.assertEqual(output["status"], "error")
        self.assertEqual(output["result_doc_ids"], [])
        self.assertEqual(len(output["llm_usage"]["calls"]), 1)


class ClientTests(unittest.TestCase):
    def stream(self, data, reason="stop", usage=None):
        choices = [SimpleNamespace(delta=SimpleNamespace(content=data), finish_reason=reason)]
        return nullcontext([SimpleNamespace(usage=None, choices=choices, id="gen1", model="test"),
                            SimpleNamespace(usage=usage, choices=[], id="gen1", model="test")])

    def test_gemini_reasoning_included_in_output_usage(self):
        client = OpenRouterClient("google/gemini-3.5-flash-lite", 1, 2, api_key="secret")
        usage = SimpleNamespace(prompt_tokens=10, completion_tokens=120,
                                completion_tokens_details=SimpleNamespace(reasoning_tokens=100), cost=.000303)
        response = self.stream('{"decision":{"action":"refuse"}}', usage=usage)
        with patch.object(client.sdk.chat.completions, "create", return_value=response) as network:
            value = client.complete_json([{"role": "user", "content": "hello"}], max_tokens=900)
        body = network.call_args.kwargs
        self.assertEqual(value, {"action": "refuse"})
        self.assertEqual(body["extra_body"]["reasoning"], {"effort": "minimal"})
        self.assertEqual(body["max_tokens"], 900)
        self.assertEqual(body["response_format"]["type"], "json_schema")
        self.assertFalse(body["extra_body"]["provider"]["allow_fallbacks"])
        self.assertEqual(client.sdk.max_retries, 0)
        self.assertIsNotNone(client.calls[0]["ttft_ms"])
        self.assertEqual(client.calls[0]["output_tokens"], 120)
        self.assertEqual(client.calls[0]["reasoning_tokens"], 100)
        self.assertEqual(client.calls[0]["finish_reason"], "stop")
        self.assertAlmostEqual(client.accounted_spend_usd, .000303)

    def test_budget_checked_before_network(self):
        client = OpenRouterClient("test", budget_usd=.00001, max_calls=2, api_key="secret")
        with patch.object(client.sdk.chat.completions, "create") as network, self.assertRaisesRegex(ModelError, "cost_budget"):
            client.complete_json([{"role": "user", "content": "hello"}])
        network.assert_not_called()
        self.assertEqual(client.calls, [])

    def test_invalid_or_truncated_preserves_cost_and_no_secret_in_ledger(self):
        for reason, data in [("stop", "not json"), ("length", '{"ok":true}'), (None, '{"ok":true}')]:
            client = OpenRouterClient("test", 1, 2, api_key="do-not-log", structured=False)
            response = self.stream(data, reason, SimpleNamespace(cost=.001))
            with patch.object(client.sdk.chat.completions, "create", return_value=response), self.assertRaises(ModelError):
                client.complete_json([{"role": "user", "content": "hello"}])
            self.assertEqual(client.calls[0]["cost_usd"], .001)
            self.assertAlmostEqual(client.accounted_spend_usd, .001)
            self.assertNotIn("do-not-log", json.dumps(client.calls))

    def test_unknown_bill_keeps_reservation(self):
        client = OpenRouterClient("test", 1, 1, api_key="secret", structured=False)
        with patch.object(client.sdk.chat.completions, "create", return_value=self.stream('{"ok":true}')) as network:
            self.assertEqual(client.complete_json([{"role": "user", "content": "hello"}]), {"ok": True})
        self.assertEqual(network.call_args.kwargs["extra_body"]["provider"]["max_price"]["completion"], 2.50)
        self.assertIsNone(client.calls[0]["cost_usd"])
        self.assertGreater(client.accounted_spend_usd, 0)
        with self.assertRaisesRegex(ModelError, "model_call_budget"):
            client.complete_json([{"role": "user", "content": "again"}])


if __name__ == "__main__":
    unittest.main()
