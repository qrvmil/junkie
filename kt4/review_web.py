"""Local blind review of individual metadata values. The scorer still consumes full forms."""
import argparse
from contextlib import closing
from copy import deepcopy
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZIP_DEFLATED

from flask import Flask, abort, jsonify, request, send_file

from eval.ingestion.source_text import units
from eval.kt3.common import aggregate_cases, output_hash, read_jsonl
from eval.kt3.ingestion import manual_review_template, score_ingestion
from junkie.run import ROOT, write_jsonl, write_json
from kt4.review import export, kt3_outputs, prepare

EVAL = ROOT / "eval"
UI = Path(__file__).with_name("review_ui")


def load_runs(experiment):
    runs = kt3_outputs()
    protocol = json.loads((experiment / "protocol.json").read_text())
    if protocol["split"] != "dev":
        raise ValueError("Only open ingestion outputs can be reviewed")
    for arm in protocol["arms"]:
        for repeat in range(1, protocol["repeat"] + 1):
            name = f"{arm}-{repeat:02d}"
            if not name.replace("-", "").isalnum() or name in runs:
                raise ValueError("Invalid run name")
            runs[name] = read_jsonl(experiment / name / "ingestion.jsonl")
    return runs


def items(form):
    for field in form["fields"]:
        yield field, form["metadata"][field]
    for tag in form["tags"]:
        yield "tags", tag["tag"]


def item_key(form, field, value):
    return output_hash([form["gold_sha256"], field, value])


def expand(form, answers):
    row = deepcopy(form)
    reviewers = []
    for field, decision in row["fields"].items():
        answer = answers[item_key(row, field, row["metadata"][field])]
        decision.update(passed=answer["passed"], reason=answer["reason"])
        reviewers.append(answer["reviewer"])
    for tag in row["tags"]:
        answer = answers[item_key(row, "tags", tag["tag"])]
        tag.update(supported=answer["passed"], reason=answer["reason"], concept_id=answer["concept"])
        reviewers.append(answer["reviewer"])
    row.update(status="ok", reviewer=", ".join(dict.fromkeys(reviewers)))
    return row


def bundle(folder, forms, answers, runs, gold):
    # Stage a complete snapshot before publishing it, including reruns after edits.
    with TemporaryDirectory(dir=folder) as temp:
        stage = Path(temp)
        for file in ("blind.jsonl", "mapping.json"):
            shutil.copyfile(folder / file, stage / file)
        write_jsonl(stage / "decisions.jsonl", [expand(f, answers) for f in forms])
        export(stage)
        cases = read_jsonl(EVAL / "queries/ingestion.jsonl")
        scores = {}
        for name, outputs in runs.items():
            reviews = read_jsonl(stage / name / "metadata-review.jsonl")
            rows = score_ingestion(cases, outputs, gold, reviews, 120)
            scores[name] = aggregate_cases(rows)["metrics"]
        write_json(stage / "scores.json", scores)
        write_json(stage / "reviewers.json", answers)
        with ZipFile(stage / "results.zip", "x", ZIP_DEFLATED) as archive:
            for file in [stage / "scores.json", stage / "reviewers.json", stage / "decisions.jsonl",
                         *stage.glob("*/metadata-review.jsonl")]:
                archive.write(file, file.relative_to(stage))
        (stage / "results.zip").replace(folder / "results.zip")


def create_app(folder, runs):
    folder = Path(folder).resolve()
    if not folder.exists():
        prepare(folder, runs)
    forms = read_jsonl(folder / "blind.jsonl")
    gold = read_jsonl(EVAL / "ingestion/gold.jsonl")
    references = {r["id"]: r for r in gold}
    mapping = json.loads((folder / "mapping.json").read_text())
    cases = read_jsonl(EVAL / "queries/ingestion.jsonl")
    expected = {}
    for name, outputs in runs.items():
        rows = manual_review_template(cases, outputs, gold)
        expected[name] = [[output_hash([row["gold_sha256"], row["metadata"]]), row["output_sha256"]]
                          for row in rows]
    if expected != mapping or {f["key"] for f in forms} != {k for group in expected.values() for k, _ in group}:
        raise ValueError("Review set differs from saved runs. Use a new --folder.")
    tasks, sources, paths = {}, {}, {}
    for form in forms:
        ident = form["id"]
        ref = references[ident]
        if (output_hash(ref) != form["gold_sha256"] or
                form["key"] != output_hash([form["gold_sha256"], form["metadata"]])):
            raise ValueError("Changed rubric or metadata")
        if ident not in sources:
            path = (EVAL / ref["source"]["path"]).resolve()
            if not path.is_relative_to(EVAL) or hashlib.sha256(path.read_bytes()).hexdigest() != ref["source"]["sha256"]:
                raise ValueError("Source mismatch")
            paths[ident] = path
            sources[ident] = dict(file=path.name, fragments=ref["fragments"],
                                  criteria=ref["metadata"], tags=ref["tags"])
        for field, value in items(form):
            key = item_key(form, field, value)
            tasks[key] = dict(key=key, source=ident, field=field, value=value)
    fields = ("title", "description", "topic", "tags")
    ordered = sorted(tasks.values(), key=lambda t: (t["source"], fields.index(t["field"]), t["key"]))
    db = folder / "progress.sqlite3"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS reviews(key TEXT PRIMARY KEY, rev INTEGER, data TEXT)")
    app = Flask(__name__, static_folder=str(UI), static_url_path="/ui")
    app.config.update(TRUSTED_HOSTS=["127.0.0.1", "localhost"], MAX_CONTENT_LENGTH=16384)

    def state(conn):
        return {key: dict(json.loads(data), rev=rev) for key, rev, data in
                conn.execute("SELECT key,rev,data FROM reviews") if key in tasks}

    @app.after_request
    def headers(response):
        response.headers["Content-Security-Policy"] = ("default-src 'self'; frame-ancestors 'none'; "
                                                       "object-src 'none'; base-uri 'none'; form-action 'none'")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.before_request
    def guard():
        if request.method == "POST" and request.headers.get("X-Junkie") != "local":
            abort(403)

    @app.get("/")
    def index():
        return send_file(UI / "index.html")

    @app.get("/mark.svg")
    def logo():
        return send_file(UI.parent / "ui/mark.svg")

    @app.get("/api/tasks")
    def get_tasks():
        with closing(sqlite3.connect(db)) as conn:
            return jsonify(tasks=ordered, sources=sources, answers=state(conn), forms=len(forms))

    @lru_cache(maxsize=7)
    def extract(ident):
        path = paths[ident]
        if hashlib.sha256(path.read_bytes()).hexdigest() != references[ident]["source"]["sha256"]:
            abort(409)
        return list(units(path).items())

    @app.get("/api/source/<ident>")
    def source(ident):
        if ident not in paths:
            abort(404)
        if "download" in request.args:
            path = paths[ident]
            if hashlib.sha256(path.read_bytes()).hexdigest() != references[ident]["source"]["sha256"]:
                abort(409)
            return send_file(path, as_attachment=True, mimetype="application/octet-stream")
        return jsonify(extract(ident))

    @app.post("/api/review/<key>")
    def save(key):
        if key not in tasks:
            abort(404)
        body = request.get_json()
        if not isinstance(body, dict) or type(body.get("rev")) is not int or type(body.get("passed")) is not bool:
            abort(400)
        required = ["reviewer", "reason"]
        if tasks[key]["field"] == "tags":
            required.append("concept")
        if any(not isinstance(body.get(k), str) or not body[k].strip() for k in required):
            abort(400)
        answer = {k: body[k].strip() for k in required}
        answer["passed"] = body["passed"]
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT rev FROM reviews WHERE key=?", (key,)).fetchone()
            rev = row[0] if row else 0
            if rev != body["rev"]:
                return jsonify(error="Оценка уже изменена. Обновите данные и сравните с черновиком."), 409
            conn.execute("INSERT OR REPLACE INTO reviews VALUES(?,?,?)", (key, rev+1, json.dumps(answer)))
        return jsonify(dict(answer, rev=rev+1))

    @app.post("/api/export")
    def download():
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            answers = state(conn)
            if answers.keys() != tasks.keys():
                return jsonify(error="Сначала завершите все оценки."), 409
            bundle(folder, forms, answers, runs, gold)
            return send_file(folder / "results.zip", as_attachment=True, download_name="junkie-reviews.zip")

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--experiment", type=Path, default=ROOT / "runs/compare/dev")
    mode.add_argument("--kt3-only", action="store_true")
    parser.add_argument("--folder", type=Path)
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    os.umask(0o077)
    if not args.kt3_only and not (args.experiment / "protocol.json").is_file():
        parser.error("Нужен каталог dev с protocol.json. См. kt4/REVIEW.md или используйте --kt3-only.")
    folder = args.folder or ROOT / "runs" / ("metadata-kt3" if args.kt3_only else "metadata-review")
    runs = kt3_outputs() if args.kt3_only else load_runs(args.experiment)
    create_app(folder, runs).run(host="127.0.0.1", port=args.port)
