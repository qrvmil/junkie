import unittest
from unittest.mock import patch
import base64
import hashlib
import json
import zlib

from kt4 import heldout_compare as runner


class HoldoutTests(unittest.TestCase):
    def test_strip_gold_before_transfer(self):
        case = dict.fromkeys(runner.FIELDS, "test")
        case.update(context=[], expected={"action": "search"}, gold_steps=["secret"])
        plain = json.dumps([{k: case[k] for k in runner.FIELDS}], sort_keys=True, ensure_ascii=False).encode()
        with patch.object(runner, "verify_snapshot", return_value=[case]), \
                patch.object(runner, "INPUT_HASH", hashlib.sha256(plain).hexdigest()):
            packed = runner.pack(None)
            self.assertEqual(set(runner.unpack(packed)[0]), set(runner.FIELDS))
            with self.assertRaises(ValueError):
                runner.unpack(base64.b64encode(zlib.compress(plain+b" ")))

    def test_rotation(self):
        self.assertEqual(runner.ORDER[:12], list(runner.schedule(3)))
        self.assertEqual(len(set(runner.ORDER)), 18)
        self.assertEqual([x for x in runner.ORDER if x[0]=="B0"],[("B0",1),("B0",2),("B0",3)])


class HoldoutScoreTests(unittest.TestCase):
    def test_exact_thresholds_and_unjudged_cases(self):
        from kt4.heldout_report import metrics
        values = dict(n=30, ttft_p50=200,
                      ttft_p95=300, e2e_p50=500, e2e_p95=6000, cost_usd=.0002,
                      errors=0, e2e_n=30, ttft_n=30, ActionAccuracy=.9)
        values.update({"HitRate@5_n":22, "HitRate@5":20/22, "MRR@5":.75, "Recall@5":.8})
        total = dict(hits=20, searches=22, requests=30, with_useful_clarifications=27)
        with patch("kt4.heldout_report.aggregate", return_value=values):
            self.assertTrue(metrics([],total)["passed"])
            for kw in (dict(hits=19), dict(with_useful_clarifications=26)):
                self.assertFalse(metrics([],dict(total,**kw))["passed"])
            with self.assertRaises(ValueError):
                metrics([], dict(total,with_useful_clarifications=None))
            with self.assertRaises(ValueError):
                metrics([], dict(total,searches=21))

    def test_holdout_requires_explicit_source(self):
        from kt4.astra import collect
        from pathlib import Path
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path/"protocol.json").write_text('{"split":"holdout"}')
            with self.assertRaises(ValueError):
                collect(path)
