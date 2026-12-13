import unittest
from unittest.mock import patch

from kt4.compare import ARMS, CAPS, ComparisonClient, LIMITS, schedule
from junkie.openrouter import OpenRouterClient


class ComparisonTests(unittest.TestCase):
    def test_schedule(self):
        order = list(schedule(3))
        self.assertEqual(len(order), 12)
        for i in range(3):
            block = order[4*i:4*i+4]
            self.assertEqual({a for a, _ in block}, set(ARMS))
            self.assertEqual({r for _, r in block}, {i+1})
        self.assertEqual(len({a for a, _ in order[::4]}), 3)
        self.assertLessEqual(sum(CAPS.values()), 2.50)

    def test_limit_applies_to_worker(self):
        client = ComparisonClient("test", .1, 100, api_key="").for_request()
        with patch.object(OpenRouterClient, "complete_json") as complete:
            for purpose, limit in LIMITS.items():
                client.complete_json([], 10, purpose)
                complete.assert_called_with([], limit, purpose)


class AstraTests(unittest.TestCase):
    def test_judge_gets_no_reference_labels(self):
        import json
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from kt4.astra import calibrate

        def fake(tasks):
            self.assertEqual(len(tasks), 12)
            for task in tasks:
                self.assertEqual(set(task), {"query", "context", "response", "clarify_attribute",
                                             "clarify_candidates", "requested_checks"})
            return [{k: {"passed": False, "reason": "test"} for k in t["requested_checks"]}
                    for t in tasks], {}

        with TemporaryDirectory() as tmp, patch("kt4.astra.assess", fake), patch("kt4.astra.identity", dict):
            path = Path(tmp, "calibration.json")
            calibrate(path)
            self.assertEqual(json.loads(path.read_text())["total"], 18)

    def test_shared_response_keeps_individual_output_hashes(self):
        import json
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from kt4.astra import judge
        from eval.kt3.judge import digest
        data = {"query": "q", "requested_checks": ["clarification_useful"]}
        key = digest(data)
        tasks = {a: [dict(id="E22", kind="messages", judge_input=data, judge_input_sha256=key,
                          output_sha256=a)] for a in ("G0", "L1")}
        with TemporaryDirectory() as tmp, patch("kt4.astra.identity", dict), \
                patch("kt4.astra.collect", return_value=(tasks, {key: data})), \
                patch("kt4.astra.assess", return_value=([{"clarification_useful":
                      {"passed": True, "reason": "test"}}], {})) as assess:
            folder = Path(tmp)
            controls = folder / "test.json"
            controls.write_text('{"correct":18,"total":18}')
            for _ in range(2):
                judge(None, folder, controls)
            assess.assert_called_once_with([data])
            for a in tasks:
                self.assertEqual(json.loads((folder / f"{a}.jsonl").read_text())["output_sha256"], a)


class RoutingTests(unittest.TestCase):
    def test_strict_luna_route_omits_temperature(self):
        from kt4.compare import LUNA
        from junkie.openrouter import ModelError
        client = ComparisonClient(LUNA, .1, 100, api_key="test")
        client.reasoning_effort = "none"
        with patch.object(client.sdk.chat.completions, "create") as create:
            with self.assertRaises(ModelError):
                client.complete_json([{"role": "user", "content": "test"}], 10, "query")
        body = create.call_args.kwargs
        self.assertNotIn("temperature", body)
        self.assertEqual(body["extra_body"]["reasoning"], {"effort": "none"})
        self.assertEqual(body["max_tokens"], 4096)


class InferenceTests(unittest.TestCase):
    def test_pairs_stay_grouped_and_have_equal_case_weights(self):
        from kt4.comparison_report import paired
        cases = [{"id": k, "group_id": g} for k, g in zip("abc", "xxy")]
        result = paired(cases, {"a": 1, "b": -1, "c": 1})
        self.assertAlmostEqual(result["delta"], 1/3)
        self.assertEqual(result["ci95"], [0, 1])
        self.assertEqual(result["regressed"], ["b"])

    def test_strict_action_pending_is_not_a_pass(self):
        from kt4.comparison_report import scores
        row = dict(metrics={"HitRate@5": {"value": None}, "ActionAccuracy": {"value": 1}},
                   checks={"ClarificationUseful": {"status": "pending", "value": None}})
        with self.assertRaises(ValueError):
            scores(row)
        row["checks"]["ClarificationUseful"].update(status="ok", value=0)
        self.assertEqual(scores(row), {"action": 0, "hit": None})
