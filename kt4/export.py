"""Portable dashboard snapshot with no raw prompts, responses, files or gold."""
import argparse
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from .dashboard import observations


def export(path, destination):
    protocol = json.loads((path / "protocol.json").read_text())
    if protocol["split"] != "dev":
        raise ValueError("Only open-set traces can be exported")
    summaries = []
    for row in observations(path):
        values = {name: row[name] for name in ("id", "arm", "repeat", "split", "irrelevant")}
        values["metrics"] = {name: {"value": row["metrics"][name]["value"]}
                             for name in ("HitRate@5", "MRR@5", "Recall@5", "ActionAccuracy")
                             if name in row["metrics"]}
        summaries.append(values)
    with ZipFile(destination, "x", ZIP_DEFLATED) as archive:
        for name in ("protocol.json", "spans.jsonl", "summary.json", "report.md"):
            archive.write(path / name, name)
        archive.writestr("observations.json", json.dumps(summaries, separators=(",", ":")))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    export(args.path, args.destination)


if __name__ == "__main__":
    main()
