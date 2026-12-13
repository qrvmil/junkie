"""Loopback-only library. No OpenRouter key, remote assets or external document processing."""
import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import time
from uuid import uuid4
from zoneinfo import ZoneInfo

from flask import Flask, abort, jsonify, request, send_file

from eval.kt3.common import read_jsonl
from junkie.archive import MAX_BYTES, SUPPORTED, ToolError
from junkie.memory import Session
from junkie.run import ROOT
from junkie.service import Service
from junkie.telemetry import recording

UI = Path(__file__).with_name("ui")


def load_library(store, demo, owner):
    files = store / "files"
    files.mkdir(parents=True, mode=0o700, exist_ok=True)
    session = Session(store / "archive.sqlite3", "library")
    try:
        archive = session.restore(files, owner)
    finally:
        session.close()
    if demo:
        for record in read_jsonl(ROOT / "eval/documents.jsonl"):
            if not record["searchable"] or record["owner_id"] != owner:
                continue
            path = files / record["path"]
            if not path.resolve().is_relative_to(files.resolve()):
                raise ValueError("Invalid sample path")
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / "eval" / record["path"], path)
            archive._add(record)
        archive.warm_indexes()
    return archive


def create_app(store, demo=False, encoder=None):
    store = Path(store).resolve()
    owner = "user_a" if demo else "local"
    archive = load_library(store, demo, owner)
    if encoder:
        encoder.warm(archive, owner)
    db_path = store / "archive.sqlite3"
    db = sqlite3.connect(db_path)
    db.execute("CREATE TABLE IF NOT EXISTS library(id TEXT PRIMARY KEY, favorite INTEGER DEFAULT 0, opened REAL DEFAULT 0)")
    db.close()
    app = Flask(__name__, static_folder=str(UI), static_url_path="/ui")
    app.config.update(MAX_CONTENT_LENGTH=MAX_BYTES + 65536, TRUSTED_HOSTS=["127.0.0.1", "localhost"])

    @app.before_request
    def guard():
        if request.method == "POST" and request.headers.get("X-Junkie") != "local":
            abort(403)

    @app.after_request
    def headers(response):
        response.headers["Content-Security-Policy"] = ("default-src 'self'; connect-src 'self'; object-src 'none'; "
                                                       "base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(413)
    def too_large(_):
        return jsonify(error="Размер файла превышает 25 МБ"), 413

    def lookup(key):
        doc = archive.documents.get(key)
        if not doc or doc["owner_id"] != owner or not doc["searchable"]:
            abort(404)
        return doc

    def info(doc):
        return dict(id=doc["doc_id"], filename=Path(doc["path"]).name, format=doc["format"],
                    topic=doc.get("topic", "Прочее"), tags=doc.get("tags", []), source=doc["source_type"],
                    date=doc["uploaded_at"], size=(archive.root / doc["path"]).stat().st_size,
                    sample=demo and doc["doc_id"].startswith("doc_"))

    @app.get("/")
    def index():
        return send_file(UI / "index.html")

    @app.get("/api/library")
    def library():
        db = sqlite3.connect(db_path)
        try:
            flags = {key: (bool(fav), opened) for key, fav, opened in db.execute("SELECT id,favorite,opened FROM library")}
        finally:
            db.close()
        docs = []
        for doc in archive.documents.values():
            if doc["owner_id"] == owner and doc["searchable"]:
                fav, opened = flags.get(doc["doc_id"], (False, 0))
                docs.append(dict(info(doc), favorite=fav, opened=opened))
        return jsonify(documents=docs, hybrid=encoder is not None, demo=demo)

    @app.post("/api/search")
    def search():
        data = request.get_json()
        if not isinstance(data, dict):
            abort(400)
        query, mode, ids = data.get("query"), data.get("mode"), data.get("ids")
        if not isinstance(query, str) or not query.strip() or len(query) > 2000 or mode not in ("bm25", "hybrid"):
            abort(400)
        if mode == "hybrid" and encoder is None:
            return jsonify(error="Сначала установите локальную модель E5"), 409
        restricted = archive
        if ids is not None:
            if not isinstance(ids, list) or not all(isinstance(k, str) for k in ids):
                abort(400)
            if set(ids) != set(archive.documents):
                restricted = archive.clone()
                restricted.documents = {key: lookup(key) for key in ids}
                restricted._indexes.clear()
        service = Service(restricted, "B1", embeddings=encoder if mode == "hybrid" else None)
        now = datetime.now(ZoneInfo("Europe/Moscow")).isoformat()
        with recording(store / f"{uuid4().hex}.jsonl"):
            result = service.query(query.strip(), owner, now, "Europe/Moscow")
        if result["status"] != "ok":
            return jsonify(error="Поиск не завершился. Попробуйте ещё раз."), 503
        lexical = result.get("ranking", {}).get("lexical", result["result_doc_ids"])
        return jsonify(results=[dict(id=r["doc_id"], snippet=r["snippet"], semantic=r["doc_id"] not in lexical)
                                for r in result["results"]],
                       more=result.get("has_more", False), dense="ranking" in result,
                       elapsed=round(result["elapsed_ms"], 1), trace=result["trace_id"])

    @app.get("/api/doc/<key>")
    def document(key):
        doc = lookup(key)
        text = doc["text"]
        return jsonify(**info(doc), text=text[:80000], truncated=len(text) > 80000)

    @app.get("/api/file/<key>")
    def download(key):
        doc = lookup(key)
        try:
            path = archive.resolve_source("saved://" + key, owner)
        except ToolError:
            abort(404)
        if hashlib.sha256(path.read_bytes()).hexdigest() != doc["sha256"]:
            abort(409)
        return send_file(path, as_attachment=True, download_name=path.name, mimetype="application/octet-stream")

    @app.post("/api/doc/<key>/<action>")
    def state(key, action):
        lookup(key)
        if action not in ("favorite", "open"):
            abort(404)
        db = sqlite3.connect(db_path)
        try:
            with db:
                db.execute("INSERT OR IGNORE INTO library(id) VALUES (?)", (key,))
                if action == "favorite":
                    db.execute("UPDATE library SET favorite=1-favorite WHERE id=?", (key,))
                else:
                    db.execute("UPDATE library SET opened=? WHERE id=?", (time.time(), key))
                fav, opened = db.execute("SELECT favorite,opened FROM library WHERE id=?", (key,)).fetchone()
        finally:
            db.close()
        return jsonify(favorite=bool(fav), opened=opened)

    @app.post("/api/upload")
    def upload():
        item = request.files.get("file")
        name = Path((item.filename if item else "") or "").name
        if (not name or len(name.encode()) > 240 or any(ord(char) < 32 for char in name)
                or name.startswith(".") or Path(name).suffix[1:].lower() not in SUPPORTED):
            return jsonify(error="Неподдерживаемый тип или имя файла"), 400
        directory = archive.root / "uploads" / uuid4().hex
        directory.mkdir(mode=0o700, parents=True)
        path = directory / name
        session = Session(db_path, "library")
        try:
            item.save(path)
            if path.stat().st_size > MAX_BYTES:
                return too_large(None)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if any(doc["sha256"] == digest for doc in archive.documents.values()):
                return jsonify(error="Этот файл уже есть в архиве"), 409
            now = datetime.now(ZoneInfo("Europe/Moscow")).isoformat()
            staging = archive.clone()
            with recording(store / f"{uuid4().hex}.jsonl"):
                result = Service(staging, "B1").ingest({"path": str(path.relative_to(archive.root))}, owner, now)
            if result.get("action") != "ingest" or result["status"] != "ok":
                return jsonify(error="Не удалось извлечь текст. Проверьте формат и размер файла."), 422
            doc = staging.documents[result["document_id"]]
            if encoder:
                encoder.prepare(doc)
            session.save(staging, owner, None, result)
            archive.documents = staging.documents
            archive._indexes.clear()
            return jsonify(info(doc)), 201
        finally:
            session.close()
            if not any(d["path"] == str(path.relative_to(archive.root)) for d in archive.documents.values()):
                path.unlink(missing_ok=True)
                directory.rmdir()

    @app.get("/api/metrics")
    def metrics():
        return jsonify(json.loads((ROOT / "kt4/results/hybrid.json").read_text()))

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", action="store_true", help="Separate store seeded with public sample documents")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--bm25-only", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    encoder = None
    if not args.bm25_only:
        from junkie.embeddings import Embeddings
        encoder = Embeddings()
    app = create_app(ROOT / "runs" / ("web-demo" if args.demo else "web"), args.demo, encoder)
    app.run(host="127.0.0.1", port=args.port, threaded=False, use_reloader=False, debug=False)
