import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from eval.kt3.common import output_hash
from kt4.review_web import create_app, kt3_outputs

HEADERS = {"X-Junkie": "local"}
VALID = dict(rev=0, passed=True, reviewer="test", reason="evidence", concept="test concept")


class ReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "blind"
        self.runs = kt3_outputs()
        self.client = create_app(self.folder, self.runs).test_client()
        self.data = self.client.get("/api/tasks").get_json()

    def test_blind_dedup_and_local_sources(self):
        self.assertNotIn("full-01", json.dumps(self.data))
        self.assertEqual(self.data["forms"], 21)
        tasks = self.data["tasks"]
        cells = {(t["source"],t["field"],t["value"]) for t in tasks}
        self.assertEqual(len(cells), len(tasks))
        for ident in self.data["sources"]:
            response = self.client.get("/api/source/"+ident)
            self.assertTrue(response.get_json())
            with self.client.get("/api/source/"+ident+"?download") as download:
                self.assertIn("attachment", download.headers["Content-Disposition"])
        self.assertEqual(self.client.get("/api/source/nope").status_code, 404)
        self.assertEqual(self.client.get("/api/tasks", headers={"Host":"evil.example"}).status_code, 400)

    def test_validation_conflict_and_restart(self):
        tag = next(t for t in self.data["tasks"] if t["field"] == "tags")
        url = "/api/review/"+tag["key"]
        self.assertEqual(self.client.post(url, json=VALID).status_code, 403)
        for k, v in (("concept"," "), ("reason",""), ("reviewer",""), ("passed",1)):
            self.assertEqual(self.client.post(url, json={**VALID,k:v}, headers=HEADERS).status_code, 400)
        self.assertEqual(self.client.post("/api/export", headers=HEADERS).status_code, 409)
        self.assertEqual(self.client.post(url, json=VALID, headers=HEADERS).status_code, 200)
        stale = self.client.post(url, json=dict(VALID,passed=False), headers=HEADERS)
        self.assertEqual(stale.status_code,409)
        again = create_app(self.folder, self.runs).test_client()
        saved = again.get("/api/tasks").json["answers"][tag["key"]]
        self.assertTrue(saved["passed"])
        self.assertEqual(saved["rev"],1)
        self.assertEqual(again.post(url, json=dict(VALID,rev=1,passed=False), headers=HEADERS).status_code,200)

    def test_complete_repeated_export_and_hashes(self):
        for task in self.data["tasks"]:
            self.assertEqual(self.client.post("/api/review/"+task["key"],json=VALID,headers=HEADERS).status_code,200)
        for _ in range(2):
            with self.client.post("/api/export", headers=HEADERS) as response:
                self.assertEqual(response.status_code,200)
                with ZipFile(io.BytesIO(response.data)) as archive:
                    scores = json.loads(archive.read("scores.json"))
                    for name, outputs in self.runs.items():
                        records = list(map(json.loads,archive.read(name+"/metadata-review.jsonl").splitlines()))
                        self.assertEqual(len(records), 7)
                        expected = {r["id"]:output_hash(r) for r in outputs}
                        for record in records:
                            self.assertEqual(record["output_sha256"],expected[record["id"]])
                        self.assertEqual(scores[name]["TagRelevance"]["status"],"ok")
