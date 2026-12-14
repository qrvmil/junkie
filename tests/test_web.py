from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from junkie.openrouter import DEFAULT_MODEL, OpenRouterClient
from junkie.service import QUERY_PROMPT, CHOOSE_PROMPT, METADATA_PROMPT
from kt4.web import create_app

HEADERS = {"X-Junkie": "local"}
TEXT = "Рецепт яблочного пирога с корицей".encode()


class LibraryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name)
        self.encoder = Mock()
        self.client = create_app(self.store, encoder=self.encoder).test_client()

    def upload(self, name="рецепт.txt", body=TEXT, **kw):
        return self.client.post("/api/upload", data={"file": (BytesIO(body), name), **kw}, headers=HEADERS)

    def search(self, query, mode="bm25", **kw):
        return self.client.post("/api/search", json=dict(query=query, mode=mode, **kw), headers=HEADERS)

    def test_library_upload_preview_download_and_restart(self):
        self.assertEqual(self.client.get("/api/library").json["documents"], [])
        response = self.upload()
        self.assertEqual(response.status_code, 201)
        key = response.json["id"]
        self.encoder.prepare.assert_called_once()
        self.assertEqual(self.client.get("/api/doc/" + key).json["text"], TEXT.decode())
        with self.client.get("/api/file/" + key) as download:
            self.assertEqual(download.data, TEXT)
            self.assertIn("attachment", download.headers["Content-Disposition"])
        self.assertEqual(self.search("пирога").json["results"][0]["id"], key)
        self.encoder.rank.assert_not_called()
        for action in ("favorite", "open"):
            self.assertEqual(self.client.post(f"/api/doc/{key}/{action}", headers=HEADERS).status_code, 200)
        self.client = create_app(self.store).test_client()
        doc, = self.client.get("/api/library").json["documents"]
        self.assertTrue(doc["favorite"])
        self.assertGreater(doc["opened"], 0)
        self.assertEqual(self.search("пирога").json["results"][0]["id"], key)
        self.assertEqual(self.search("десерт", "hybrid").status_code, 409)

    def test_search_in_selection_limits_both_channels(self):
        key = self.upload().json["id"]
        self.upload("закуски.md", "Картофель".encode())
        self.encoder.rank.return_value = [(.94, key, 0)]
        result = self.search("десерт", "hybrid", ids=[key]).json
        self.assertTrue(result["dense"])
        self.assertTrue(result["results"][0]["semantic"])
        self.assertEqual(result["results"][0]["id"], key)
        self.assertEqual([doc["doc_id"] for doc in self.encoder.rank.call_args.args[1]], [key])
        self.assertEqual(self.search("пирога", ids=[]).json["results"], [])
        self.assertEqual(self.search("пирога", ids=["unknown"]).status_code, 404)

    def test_duplicates_invalid_files_and_access(self):
        self.assertEqual(self.upload().status_code, 201)
        self.assertEqual(self.upload("duplicate.md").status_code, 409)
        self.assertEqual(self.upload("bad.exe").status_code, 400)
        self.assertEqual(self.upload("empty.txt", b"").status_code, 422)
        self.assertEqual(len(list((self.store / "files/uploads").glob("*/*"))), 1)
        self.assertEqual(self.client.post("/api/upload").status_code, 403)
        self.assertEqual(self.client.get("/api/library", headers={"Host": "invalid.test"}).status_code, 400)
        self.assertEqual(self.client.get("/api/file/unknown").status_code, 404)
        self.assertEqual(self.search(" ").status_code, 400)

    def test_static_ui_and_report(self):
        for path in ("/", "/ui/style.css", "/ui/app.js", "/ui/mark.svg", "/ui/archive.svg"):
            with self.client.get(path) as response:
                self.assertEqual(response.status_code, 200)
                self.assertIn("default-src 'self'", response.headers["Content-Security-Policy"])
        self.assertEqual(set(self.client.get("/api/metrics").json["summary"]), {"current", "hybrid"})

    def enable_junkie(self, *answers):
        self.provider = Mock(model=DEFAULT_MODEL, budget_usd=.25, accounted_spend_usd=0, calls=[], max_calls=300)
        self.provider.for_request.return_value = self.provider
        self.provider.complete_json.side_effect = answers
        self.client = create_app(self.store, encoder=self.encoder, client=self.provider).test_client()

    def model_input(self, index):
        return json.loads(self.provider.complete_json.call_args_list[index].args[0][-1]["content"])

    def test_junkie_uses_eval_prompt_translation_and_conversation_for_open(self):
        item = self.upload().json
        self.enable_junkie({"action": "search", "query": "dessert", "translation": "пирога"},
                           {"action": "get_document", "doc_id": item["id"]},
                           {"action": "get_document", "doc_id": item["id"]})
        reply = self.search("find dessert", "junkie").json
        self.assertEqual(reply["mode"], "junkie")
        self.assertFalse(reply["dense"])
        self.assertEqual(reply["results"][0]["id"], item["id"])
        self.assertEqual(self.provider.complete_json.call_args_list[0].args[0][0]["content"], QUERY_PROMPT)
        self.assertEqual(self.model_input(0)["context"], [])
        self.assertNotIn(TEXT.decode(), str(self.model_input(0)))
        self.encoder.rank.assert_not_called()
        opened = self.search("Открой первый", "junkie", conversation=reply["conversation"]).json
        self.assertEqual(opened["opened"], item["id"])
        self.assertEqual(self.model_input(1)["context"][-1]["result_doc_ids"], [item["id"]])
        fresh = self.search("Открой первый", "junkie", context=self.model_input(1)["context"]).json
        self.assertEqual(self.model_input(2)["context"], [])
        self.assertEqual(fresh["action"], "refuse")
        self.assertIsNone(fresh["opened"])
        self.assertNotIn("trace_id", fresh)
        self.assertNotIn("model_steps", str(fresh))

    def test_selection_change_drops_history_and_choices_use_only_selected_cards(self):
        item = self.upload().json
        self.upload("other.txt", "Рецепт омлета".encode())
        self.enable_junkie({"action": "search", "query": "рецепт"},
                           {"action": "search", "query": "рецепт", "verify_item": True},
                           {"action": "clarify", "question": "С корицей?"},
                           {"action": "search", "query": "unmatched"})
        first = self.search("Рецепты", "junkie").json
        second = self.search("Какой рецепт?", "junkie", ids=[item["id"]], conversation=first["conversation"]).json
        self.assertEqual(self.model_input(1)["context"], [])
        self.assertEqual(self.provider.complete_json.call_args_list[2].args[0][0]["content"], CHOOSE_PROMPT)
        self.assertEqual([r["doc_id"] for r in self.model_input(2)["candidates"]], [item["id"]])
        self.assertEqual(second["action"], "clarify")
        self.assertEqual(second["response"], "С корицей?")
        last = self.search("Нет", "junkie", ids=[item["id"]], conversation=second["conversation"]).json
        self.assertEqual(self.model_input(3)["context"][-1]["content"], "С корицей?")
        self.assertEqual(last["action"], "no_result")

    def test_metadata_requires_explicit_request_and_survives_restart(self):
        meta = dict(title="Пирог", topic="Выпечка", tags=["яблоки", "корица"], description="Сладкий пирог")
        self.enable_junkie(meta)
        self.upload("other.txt", "Только локально".encode())
        self.search("Только локально", "bm25")
        self.provider.for_request.assert_not_called()
        answer = self.upload(mode="junkie")
        self.assertEqual(answer.status_code, 201)
        self.assertEqual(self.provider.complete_json.call_args.args[0][0]["content"], METADATA_PROMPT)
        self.assertEqual(self.model_input(0)["document_text"], TEXT.decode())
        restored = create_app(self.store).test_client().get("/api/doc/" + answer.json["id"]).json
        for key in meta:
            self.assertEqual(restored[key], meta[key])

    def test_no_secret_and_no_silent_fallback_on_budget_or_key_errors(self):
        self.assertEqual(self.search("пирог", "junkie").status_code, 409)
        self.assertEqual(self.upload(mode="junkie").status_code, 409)
        with patch("junkie.openrouter.sdk_client") as sdk:
            provider = OpenRouterClient(DEFAULT_MODEL, .000001, 3, api_key="private_test_value")
            self.client = create_app(self.store, client=provider).test_client()
            self.assertNotIn(b"private_test_value", self.client.get("/api/library").data)
            self.assertEqual(self.search("пирог", "junkie", conversation="bad").status_code, 400)
            for reply in [self.search("пирог", "junkie"), self.upload(mode="junkie")]:
                self.assertEqual(reply.status_code, 503)
                self.assertEqual(reply.json["code"], "cost_budget_exhausted")
                self.assertNotIn(b"private_test_value", reply.data)
            self.assertEqual(self.client.get("/api/library").json["documents"], [])
            sdk.return_value.chat.completions.create.assert_not_called()
