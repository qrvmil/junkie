"""Local session store. Original files stay under the archive root, pinned by SHA-256."""
import json
from pathlib import Path
import sqlite3

from .archive import SOURCE_FIELDS, build_archive


class Session:
    def __init__(self, path, session_id):
        self.session_id = session_id
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(mode=0o600, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS documents(
                owner TEXT, id TEXT, source TEXT NOT NULL, metadata TEXT NOT NULL,
                PRIMARY KEY(owner,id));
            CREATE TABLE IF NOT EXISTS history(
                owner TEXT, session TEXT, turns TEXT NOT NULL,
                PRIMARY KEY(owner,session));
        """)

    def history(self, owner):
        row = self.db.execute("SELECT turns FROM history WHERE owner=? AND session=?",
                              (owner, self.session_id)).fetchone()
        return json.loads(row[0]) if row else []

    def restore(self, root, owner, replacing=None):
        rows = self.db.execute("SELECT source,metadata FROM documents WHERE owner=? ORDER BY id", (owner,)).fetchall()
        if replacing:
            target = (Path(root) / replacing).resolve()
            rows = [(source, meta) for source, meta in rows
                    if (Path(root) / json.loads(source)["path"]).resolve() != target]
        sources = [json.loads(source) for source, _ in rows]
        if any(source["owner_id"] != owner for source in sources):
            raise ValueError("Invalid archive owner")
        archive = build_archive(root, sources)
        if archive.preparation["errors"]:
            raise ValueError("Archive source unavailable or changed")
        for source, (_, metadata) in zip(sources, rows, strict=True):
            doc = archive.documents[source["doc_id"]]
            doc["metadata"] = json.loads(metadata)
            if "content_events" in doc["metadata"]:
                doc["metadata"]["content_events"] = doc["content_events"]
        return archive

    def save(self, archive, owner, query, result):
        with self.db:
            doc_id = result.get("document_id")
            if doc_id and result.get("observations", {}).get("source_saved"):
                record = archive.documents[doc_id]
                if record["owner_id"] != owner:
                    raise ValueError("Invalid archive owner")
                source = {k: record[k] for k in SOURCE_FIELDS}
                self.db.execute("INSERT OR REPLACE INTO documents VALUES(?,?,?,?)",
                                (owner, doc_id, json.dumps(source), json.dumps(record["metadata"])))
            turns = self.history(owner)
            if query is not None:
                turns.append({"role": "user", "content": query})
            turns.append({"role": "assistant", "content": result.get("response", ""),
                          "result_doc_ids": result.get("result_doc_ids", [])})
            self.db.execute("INSERT OR REPLACE INTO history VALUES(?,?,?)",
                            (owner, self.session_id, json.dumps(turns[-7:])))

    def close(self):
        self.db.close()
