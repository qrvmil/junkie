from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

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

    def upload(self, name="рецепт.txt", body=TEXT):
        return self.client.post("/api/upload", data={"file": (BytesIO(body), name)}, headers=HEADERS)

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
