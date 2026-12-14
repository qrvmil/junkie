import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import numpy as np

from junkie.archive import build_archive
from junkie.embeddings import Embeddings, model_files
from junkie.service import Service
from kt4.hybrid import PLANS


class HybridTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        records = []
        for key, name, text, owner in [
            ("a", "apple.txt", "Apple pie", "u"),
            ("b", "baking.txt", "Recipe: cinnamon rolls", "u"),
            ("c", "notes.md", "Sourdough", "u"),
            ("d", "private.txt", "Other owner's recipe", "other"),
        ]:
            (self.root / name).write_text(text)
            records.append(dict(doc_id=key, path=name, owner_id=owner, uploaded_at="2026-10-24"))
        self.archive = build_archive(self.root, records)
        self.encoder = Mock()
        self.encoder.rank.return_value = [(.92, "b", 8), (.74, "a", 0)]

    def query(self, query, variant="B1", client=None):
        service = Service(self.archive, variant, client, embeddings=self.encoder)
        return service.query(query, "u", "2026-10-24T12:00:00+03:00", "Europe/Moscow")

    def test_dense_only_respects_filters_owner_threshold_and_source(self):
        result = self.query("десерт txt")
        self.assertEqual(result["status"], "ok")
        query, candidates = self.encoder.rank.call_args.args
        self.assertEqual(query, "десерт txt")
        self.assertEqual([doc["doc_id"] for doc in candidates], ["a", "b"])
        self.assertEqual(result["ranking"]["lexical"], [])
        self.assertEqual(result["result_doc_ids"], ["b"])
        self.assertEqual(result["results"][0]["snippet"], "cinnamon rolls")
        self.assertTrue(result["observations"]["source_checks"][0]["snippet_supported"])

    def test_fusion_combines_evidence_deduplicates_and_limits(self):
        self.encoder.rank.return_value = [(.95, "b", 8), (.9, "c", 0), (.82, "a", 0)]
        cards = [self.archive.get_document(k, "u")["result"] for k in ("a", "b")]
        result, more, ranking = self.archive.hybrid(self.encoder, "pie", "u", {}, cards, False, limit=2)
        self.assertEqual([c["doc_id"] for c in result], ["b", "a"])
        self.assertEqual(ranking["merged"], ["b", "a"])
        self.assertTrue(more)

    def test_skip_filenames_dates_lists_baseline_and_direct_open(self):
        for text, variant in [("apple.txt", "B1"), ("latest apple", "B1"), ("txt", "B1"), ("pie", "B0")]:
            with self.subTest(text=text):
                self.assertNotIn("ranking", self.query(text, variant))
        client = Mock(calls=[])
        client.complete_json.return_value = {"action": "search", "query": "apple", "filters": {}, "open_first": True}
        result = self.query("открой apple", "Junkie", client)
        self.assertEqual(result["result_doc_ids"], ["a"])
        self.encoder.rank.assert_not_called()

    def test_reject_unverified_model_files_without_network(self):
        (self.root / "model_quantized.onnx").write_bytes(b"bad")
        with patch("junkie.embeddings.httpx.stream") as request:
            with self.assertRaises(FileNotFoundError):
                model_files(self.root)
            request.assert_not_called()

    def test_masked_pooling_and_normalization(self):
        encoder = Embeddings.__new__(Embeddings)
        encoder.model = Mock()
        encoder.model.run.return_value = (np.array([[[3., 4.], [60., 80.]], [[1., 0.], [0., 1.]]]),)
        vectors = encoder._encode([[3], [3, 5]])
        np.testing.assert_allclose(vectors, [[.6, .8], [2**-.5, 2**-.5]])

    def test_published_comparison_matches_replay_inputs(self):
        report = json.loads(PLANS.with_name("hybrid.json").read_text())
        frozen = json.loads(gzip.decompress(PLANS.read_bytes()))
        self.assertEqual(hashlib.sha256(PLANS.read_bytes()).hexdigest(), report["plans_sha256"])
        self.assertEqual(frozen["source"], report["source"])
        for trial, plans in zip(report["trials"], frozen["trials"], strict=True):
            for method in ("current", "hybrid"):
                self.assertEqual(trial[method]["requests"], len(plans))
                self.assertEqual(trial[method]["model_steps"], sum(map(len, plans.values())))
            changes = trial["changes"]
            self.assertEqual(trial["hybrid"]["hits"] - trial["current"]["hits"],
                             len(changes["gained"]) - len(changes["lost"]))
