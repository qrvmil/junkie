"""Persistent single-user CLI. Search and upload over the same archive across processes."""
import argparse
from datetime import datetime
import os
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from junkie.memory import Session
from junkie.openrouter import OpenRouterClient
from junkie.service import Service
from junkie.telemetry import recording


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="Local archive of originals")
    parser.add_argument("--store", type=Path, default=Path("runs/local"))
    parser.add_argument("--session", default="default")
    parser.add_argument("--model", help="Optional OpenRouter model. Default is local B1")
    parser.add_argument("--hybrid", action="store_true", help="Add local E5 embeddings")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--add", help="File relative to archive root")
    action.add_argument("--query")
    args = parser.parse_args()
    if args.model and not os.getenv("OPENROUTER_API_KEY"):
        parser.error("OPENROUTER_API_KEY is required for --model")
    os.umask(0o077)
    user = "local"
    session = Session(args.store / "archive.sqlite3", args.session)
    try:
        archive = session.restore(args.root, user, replacing=args.add)
        client = OpenRouterClient(args.model, .10, 4) if args.model else None
        encoder = None
        if args.hybrid:
            from junkie.embeddings import Embeddings
            encoder = Embeddings(args.store / "vectors")
            encoder.warm(archive, user)
        service = Service(archive, "Junkie" if client else "B1", client, session=session, embeddings=encoder)
        now = datetime.now(ZoneInfo("Europe/Moscow")).isoformat()
        with recording(args.store / f"{uuid4().hex}.jsonl"):
            if args.add:
                result = service.ingest({"path": args.add}, user, now)
            else:
                result = service.query(args.query, user, now, "Europe/Moscow")
        print(result.get("response") or result.get("error_code") or result.get("reason") or result.get("document_id"))
        print("trace_id", result["trace_id"])
        if result["status"] != "ok":
            raise SystemExit(1)
    finally:
        session.close()


if __name__ == "__main__":
    main()
