"""Offline instrumentation and replay checks use a synthetic, isolated archive."""
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from rich.console import Console
from eval.kt3.common import read_jsonl
from junkie.archive import build_archive
from junkie.memory import Session
from junkie.run import run_once, write_json, write_jsonl
from junkie.schemas import ADAPTERS, response_format
from junkie.service import Service
from junkie.telemetry import case_scope, recording, run_scope
from kt4.dashboard import aggregate, observations, render, summarize, traces
from kt4.experiment import arms, verify_snapshot
from kt4.replay import replay


class Model:
    def __init__(self, *answers):
        self.calls = []
        self.answers = iter(answers)
        self.inputs = []

    def complete_json(self, messages, **kwargs):
        self.inputs.append(json.loads(messages[-1]["content"]))
        self.calls.append({"model": "offline", "input_tokens": 10, "output_tokens": 2, "cost_usd": .125,
                           "ttft_ms": .01, "finish_reason": "stop"})
        return next(self.answers)


class Observability(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.root = self.path / "eval"
        for name in ("queries", "fixtures", "kt3"):
            (self.root / name).mkdir(parents=True)
        self.user = "PRIVATE_OWNER"
        self.now = "2026-03-01"
        (self.root / "private.txt").write_text("apple PRIVATE_TEXT")
        self.doc = {"owner_id": self.user, "doc_id": "id1", "path": "private.txt", "uploaded_at": self.now}
        self.case = {"id": "T1", "user_id": self.user, "now": self.now, "timezone": "UTC", "category": "exact",
                     "fixture_id": "base", "query": "PRIVATE_QUERY", "split": "dev",
                     "context": [{"role": "assistant", "content": "PRIVATE_HISTORY", "result_doc_ids": ["id2"]}],
                     "expected": {"action": "search", "relevant_doc_ids": ["id1"], "filters": {}}}
        write_jsonl(self.root / "documents.jsonl", [self.doc])
        write_jsonl(self.root / "queries/dev.jsonl", [self.case])
        write_json(self.root / "fixtures/environment.json", {"id": "test", "fixtures": {"base": {}}})
        self.archive = build_archive(self.root, [self.doc])

    def experiment(self):
        args = SimpleNamespace(variant="Junkie", model="offline", judge=False, eval_root=self.root,
                               ingestion_timeout_s=1, skip_ingestion=True, scenarios=False, case_ids=None,
                               limit=None, max_calls=5, budget_usd=1,
                               experiment={"filename_retry": True, "verify_choice": True})
        write_json(self.path / "protocol.json", {"arms": ["Junkie"], "repeat": 2})
        with recording(self.path / "spans.jsonl"):
            for i in (1, 2):
                series = f"Junkie-{i:02d}"
                with run_scope(series):
                    run_once(args, self.path / series, i, Model({"action": "search", "query": "apple"}))

    def test_trace_tree_redaction_and_summary(self):
        self.experiment()
        groups = traces(self.path)
        self.assertEqual(len(groups), 2)
        for root, spans in groups.values():
            by_name = {s["name"]: s for s in spans}
            self.assertEqual(by_name["model.query"]["parent_id"], by_name["plan"]["span_id"])
            self.assertEqual(by_name["tool.search_documents"]["parent_id"], root["span_id"])
            self.assertEqual(by_name["model.query"]["attributes"]["input_tokens"], 10)
            self.assertEqual(len(by_name["model.query"]["attributes"]["prompt_sha256"]), 64)
        self.assertNotIn("PRIVATE_", (self.path / "spans.jsonl").read_text())
        rows = list(observations(self.path))
        summary = summarize(self.path)["Junkie"]
        self.assertNotIn("holdout", summary)
        values = summary["search"]["pooled"]
        self.assertEqual(values["cost_usd"], .125)
        self.assertEqual(values["steps_p95"], 2)
        self.assertEqual(values["irrelevant"], 1)
        self.assertEqual(values["history_hit"], 1)
        self.assertEqual(values["ttft_n"], 2)
        self.assertEqual(summary["search"]["variation"]["HitRate@5"]["sd"], 0)
        stream = io.StringIO()
        render(rows, Console(file=stream, width=110), "search")
        self.assertIn("P95 E2E", stream.getvalue())
        self.assertNotIn("PRIVATE_", stream.getvalue())
        for s in rows[0]["spans"]:
            if s["name"] == "model.query":
                s["attributes"].pop("cost_usd")
        self.assertIsNone(aggregate(rows)["cost_usd"])

    def test_replay_does_not_call_api_and_catches_input_drift(self):
        self.experiment()
        directory = self.path / "Junkie-01"
        key = read_jsonl(directory / "search.jsonl")[0]["trace_id"]
        with patch("junkie.openrouter.OpenAI", side_effect=AssertionError("network")):
            self.assertTrue(replay(self.path, key, self.root)["matched"])
        self.case["query"] = "different"
        (directory / "cases.jsonl").write_text(json.dumps(self.case))
        with self.assertRaises(ValueError):
            replay(self.path, key, self.root)

    def test_error_attempts_are_visible_without_exception_text(self):
        with recording(self.path / "spans.jsonl"), case_scope("T1", "search"):
            service = Service(self.archive, "B1", max_tool_calls=2,
                              fault={"tool": "search_documents", "persistent": True})
            row = service.query("apple", self.user, self.now, "UTC")
        root, spans = traces(self.path)[row["trace_id"]]
        self.assertEqual(root["attributes"]["termination"], "budget_exhausted")
        self.assertEqual([s["status"] for s in spans if s["name"].startswith("tool.")], ["ERROR", "ERROR"])

    def test_restore_and_reindex_after_restart(self):
        path = self.path / "archive.sqlite3"
        session = Session(path, "s1")
        service = Service(session.restore(self.root, self.user), "B1", session=session)
        added = service.ingest({"path": "private.txt"}, self.user, self.now, "doc")
        self.assertEqual(added["status"], "ok")
        self.assertEqual(service.query("apple", self.user, self.now, "UTC")["result_doc_ids"], ["doc"])
        session.close()
        session = Session(path, "s1")
        self.addCleanup(session.close)
        other = Session(path, "s2")
        self.addCleanup(other.close)
        self.assertFalse(other.history(self.user))
        self.assertFalse(session.history("stranger"))
        self.assertFalse(session.restore(self.root, "stranger").documents)
        model = Model({"action": "get_document", "doc_id": "doc"})
        restored = Service(session.restore(self.root, self.user), "Junkie", model, session=session)
        self.assertEqual(restored.query("open", self.user, self.now, "UTC")["result_doc_ids"], ["doc"])
        self.assertEqual(model.inputs[0]["context"][-1]["result_doc_ids"], ["doc"])
        (self.root / "private.txt").write_text("orange")
        with self.assertRaisesRegex(ValueError, "changed"):
            session.restore(self.root, self.user)
        service = Service(restored.archive, "B1", session=session)
        service.ingest({"path": "private.txt"}, self.user, self.now, "doc")
        updated = session.restore(self.root, self.user)
        self.assertEqual(len(updated.documents), 1)
        self.assertEqual(updated.search("apple", {}, "relevance", 5, self.user)["results"], [])
        self.assertTrue(updated.search("orange", {}, "relevance", 5, self.user)["results"])

    def test_missing_or_damaged_snapshot_fails_closed(self):
        with self.assertRaises(FileNotFoundError):
            verify_snapshot(self.root, self.path / "missing")
        (self.root / "heldout").mkdir()
        fake = {"artifacts": {"ciphertext": {"path": "eval/private.txt", "sha256": "bad"}},
                "source_snapshot": {}, "fixture_snapshot": []}
        write_json(self.root / "heldout/manifest.json", fake)
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            verify_snapshot(self.root)

    def test_prompt_and_search_changes_are_crossed(self):
        versions = arms(True)
        self.assertEqual(len(versions), 4)
        self.assertEqual(versions["p0-s0"][1], versions["p0-s1"][1])
        self.assertNotEqual(versions["p0-s0"][1], versions["p1-s0"][1])
        self.assertNotEqual(versions["p1-s0"][2], versions["p1-s1"][2])

    def test_structured_contract_and_business_rules(self):
        for purpose in ADAPTERS:
            schema = response_format(purpose)["json_schema"]["schema"]
            self.assertFalse(schema["additionalProperties"])
            self.assertEqual(set(schema["required"]), set(schema["properties"]))
        for bad in [{"action": "search", "query": "a", "open_first": 1},
                    {"action": "refuse", "doc_id": "a"},
                    {"action": "search", "query": "a", "filters": {"uploaded_at": {"lt": "2026-02-31"}}}]:
            with self.assertRaises(ValueError):
                ADAPTERS["query"].validate_python(bad)

    def test_registered_ablation_and_full_run_from_synthetic_inputs(self):
        import os
        from kt4 import experiment
        from contextlib import redirect_stdout
        from unittest.mock import Mock
        (self.root / "ingestion").mkdir()
        write_jsonl(self.root / "queries/ingestion.jsonl", [])
        write_jsonl(self.root / "ingestion/gold.jsonl", [])
        write_json(self.root / "kt3/scenarios.json", {"scenarios": []})
        heldout = dict(self.case, id="H1", split="holdout")
        for mode, splits in [(["--full", str(self.root / "queries/dev.jsonl")], [heldout]),
                             (["--ablation"], [])]:
            output = self.path / mode[0][2:]
            client = Model(*[{"action": "search", "query": "apple"}] * 10)
            client.model = "offline"
            client.structured = True
            client.accounted_spend_usd = 0
            argv = ["kt4.experiment", *mode, "--output", str(output), "--budget-usd", "1", "--repeat", "2"]
            previous = os.umask(0o077)
            self.addCleanup(os.umask, previous)
            with (patch("sys.argv", argv), patch.dict("os.environ", {"OPENROUTER_API_KEY": "fake"}),
                  patch.object(experiment, "EVAL", self.root),
                  patch.object(experiment, "verify_snapshot", return_value=splits),
                  patch.object(experiment, "OpenRouterClient", return_value=client),
                  patch.object(experiment.subprocess, "check_output", Mock(side_effect=lambda cmd, **kw:
                               "" if "status" in cmd else "fake-commit")),
                  redirect_stdout(io.StringIO())):
                experiment.main()
            summary = json.loads((output / "summary.json").read_text())
            if splits:
                self.assertEqual(summary["Junkie"]["holdout"]["pooled"]["n"], 2)
                self.assertIn("лучшим baseline", (output / "report.md").read_text())
            else:
                self.assertEqual(len(summary), 4)
                self.assertIn("Парные разницы", (output / "report.md").read_text())

    def test_ingestion_and_dialogue_replay(self):
        from junkie.run import run_scenario, ingestion_rows
        folder = self.path / "Junkie-01"
        folder.mkdir()
        upload = {"id": "T2", "input": {"path": "private.txt"}, "user_id": self.user, "now": self.now}
        scenario = {"id": "S1", "fixture_id": "base", "user_id": self.user, "now": self.now,
                    "timezone": "UTC", "max_steps": 5,
                    "turns": [{"user": "apple"}, {"user": "open"}]}
        write_json(self.root / "kt3/scenarios.json", {"scenarios": [scenario]})
        write_jsonl(self.root / "queries/ingestion.jsonl", [upload])
        write_json(folder / "run.json", {"variant": "Junkie", "prompts": [],
                   "config": {"ingestion_timeout_s": 1, "filename_retry": True, "verify_choice": True,
                              "search_version": 2}})
        with recording(self.path / "spans.jsonl"), run_scope("Junkie-01"):
            model = Model({"title": "fruit", "description": "food", "topic": "food", "tags": ["apple"]},
                          {"action": "search", "query": "apple"}, {"action": "get_document", "doc_id": "id1"})
            uploads = list(ingestion_rows([upload], {"base": self.archive}, Service, "Junkie", model,
                                          ingestion_timeout_s=1))
            scenario_output = run_scenario(scenario, self.archive, Service, "Junkie", model, ingestion_timeout_s=1)
        write_jsonl(folder / "ingestion.jsonl", uploads)
        write_jsonl(folder / "scenarios.jsonl", [scenario_output])
        self.assertNotIn("PRIVATE_", (self.path / "spans.jsonl").read_text())
        self.assertTrue(replay(self.path, uploads[0]["trace_id"], self.root)["matched"])
        self.assertEqual(replay(self.path, scenario_output["steps"][1]["trace_id"], self.root)["requests"], 2)

    def test_review_mapping_rejects_missing_human_decisions(self):
        from kt4.review import export
        from eval.kt3.common import output_hash
        key = output_hash(["g", {"title": "x"}])
        row = dict(key=key, reviewer="test-reviewer", gold_sha256="g", metadata={"title": "x"},
                   fields={"title": {"passed": None, "reason": ""}}, tags=[], status="ok")
        write_json(self.path / "mapping.json", {"A": [[key, "sha1"]], "B": [[key, "sha2"]]})
        write_jsonl(self.path / "blind.jsonl", [row])
        write_jsonl(self.path / "decisions.jsonl", [row])
        with self.assertRaises(ValueError):
            export(self.path)
        row["fields"]["title"].update(passed=False, reason="synthetic test")
        (self.path / "decisions.jsonl").write_text(json.dumps(row))
        export(self.path)
        for label, digest in [("A", "sha1"), ("B", "sha2")]:
            self.assertEqual(read_jsonl(self.path / label / "metadata-review.jsonl")[0]["output_sha256"], digest)

    def test_concurrent_requests_have_separate_calls_and_one_ceiling(self):
        from concurrent.futures import ThreadPoolExecutor
        from contextlib import nullcontext
        from junkie.openrouter import ModelError, OpenRouterClient
        client = OpenRouterClient("test", 1, 3, api_key="unused", structured=False)
        chunk = SimpleNamespace(usage=SimpleNamespace(cost=.01), id="x", model="test",
                                choices=[SimpleNamespace(delta=SimpleNamespace(content='{}'), finish_reason="stop")])

        def send(i):
            worker = client.for_request()
            try:
                worker.complete_json([{"role": "user", "content": str(i)}])
                return len(worker.calls)
            except ModelError as error:
                self.assertEqual(error.code, "model_call_budget_exhausted")
                return 0
        with patch.object(client.sdk.chat.completions, "create", side_effect=lambda **kw: nullcontext([chunk])):
            with ThreadPoolExecutor(4) as executor:
                self.assertEqual(sorted(executor.map(send, range(4))), [0, 1, 1, 1])
        self.assertAlmostEqual(client.accounted_spend_usd, .03)
        self.assertEqual(len(client.calls), 3)

    def test_batch_cap_covers_every_paid_stage(self):
        from kt4.batch import commands
        request = {"cap_usd": 3, "mode": "both", "dev_usd": .7, "ablation_usd": 2.26}
        jobs = list(commands(request))
        self.assertEqual(len([j for j in jobs if j[0] == "kt4.experiment"]), 2)
        for key, value in [("ablation_usd", 2.27), ("cap_usd", 4), ("dev_usd", -1), ("mode", "full")]:
            with self.assertRaises(ValueError):
                list(commands(dict(request, **{key: value})))

    def test_action_target_needs_a_useful_clarification(self):
        from kt4.targets import targets
        folder = self.path / "Junkie-01"
        folder.mkdir()
        write_json(self.path / "protocol.json", {"arms": ["Junkie"], "repeat": 1, "split": "dev", "git": "test"})
        cases = {}
        for i in range(10):
            cases[str(i)] = {
                "dataset": "search",
                "metrics": {"ActionAccuracy": {"value": int(i != 0)},
                            "HitRate@5": {"status": "ok", "value": int(i != 1)}},
                "checks": {"ClarificationUseful": {"status": "not_applicable", "value": None}},
            }
        cases["9"]["metrics"]["HitRate@5"] = {"status": "not_applicable", "value": None}
        report = {"run": {"git_commit": "test"}, "cases": cases,
                  "metrics": {"HitRate@5": {"eligible": 9}, "ActionAccuracy": {"eligible": 10}}}
        for status, value, passed in [("pending", None, None), ("ok", 0, False), ("ok", 1, True)]:
            cases["9"]["checks"]["ClarificationUseful"] = {"status": status, "value": value}
            (folder / "report.json").write_text(json.dumps(report))
            result = targets(self.path)["trials"]["Junkie-01"]
            self.assertFalse(result["hit_target"])
            self.assertEqual(result["correct_actions"], 9)
            self.assertIs(result["action_target"], passed)

    def test_langfuse_sdk_exports_sanitized_spans_with_pinned_version(self):
        import os
        from langfuse import Langfuse
        from opentelemetry.sdk.trace.export import SpanExportResult
        from junkie.service import QUERY_PROMPT
        from junkie.telemetry import prompt
        exported = []

        def collect(spans):
            exported.extend(spans)
            return SpanExportResult.SUCCESS

        with (patch.dict(os.environ, {"LANGFUSE_BASE_URL": "https://example.invalid",
                                     "LANGFUSE_PUBLIC_KEY": "pk-lf-synthetic-only",
                                     "LANGFUSE_SECRET_KEY": "sk-lf-synthetic-only",
                                     "LANGFUSE_TRACING_ENABLED": "true"}),
              patch("opentelemetry.exporter.otlp.proto.http.trace_exporter.OTLPSpanExporter.export",
                    side_effect=collect),
              patch.object(Langfuse, "get_prompt",
                           return_value=SimpleNamespace(prompt=QUERY_PROMPT, version=7)) as fetch):
            with recording(self.path / "spans.jsonl", langfuse=True, versions={"query": 7}):
                self.assertEqual(prompt("query", QUERY_PROMPT), QUERY_PROMPT)
                with self.assertRaises(ValueError):
                    prompt("query", "different")
                service = Service(self.archive, "Junkie", Model({"action": "search", "query": "apple"}))
                result = service.query("PRIVATE_QUERY", self.user, self.now, "UTC")
            fetch.assert_called_once_with("junkie-query", version=7)
        generation = next(span for span in exported if span.name == "model.query")
        self.assertEqual(generation.attributes["langfuse.observation.prompt.version"], 7)
        self.assertEqual(f"{generation.context.trace_id:032x}", result["trace_id"])
        self.assertNotIn("PRIVATE_", str([s.attributes for s in exported]))
