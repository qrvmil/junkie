"""One explicit Actions request for dev only, with disjoint spending limits."""
import argparse
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys

from junkie.openrouter import local_key


def commands(request):
    if request["mode"] not in {"probe", "dev", "ablation", "both"}:
        raise ValueError("Unsupported mode")
    runs = [name for name in ("dev", "ablation") if request["mode"] in (name, "both")]
    budgets = {name: Decimal(str(request[name + "_usd"])) for name in runs}
    cap = Decimal(str(request["cap_usd"]))
    if (any(not amount.is_finite() or amount <= 0 for amount in budgets.values())
            or not cap.is_finite() or not sum(budgets.values(), Decimal(".04")) <= cap <= 3):
        raise ValueError("Invalid budget including $0.04 probe")
    flags = ["--json-mode"] if request.get("json_mode") else []
    yield ["kt4.smoke", "--output", "runs/smoke.json", *flags]
    for name in runs:
        yield ["kt4.experiment", "--" + name, "--output", "runs/" + name, "--repeat", "3",
               "--workers", "6", "--budget-usd", str(budgets[name]), *flags]
        yield ["kt4.export", "runs/" + name, "runs/" + name + ".zip"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    args = parser.parse_args()
    jobs = list(commands(json.loads(args.request.read_text())))
    if not local_key():
        parser.error("Configure OPENROUTER_API_KEY first")
    for job in jobs:
        print("Starting", *job, flush=True)
        subprocess.run([sys.executable, "-m", *job], check=True)
        if job[0] == "kt4.export":
            root = Path(job[1])
            print((root / "report.md").read_text())
            for path in sorted(root.glob("*/report.json")):
                report = json.loads(path.read_text())
                print("Series", path.parent.name, json.dumps({
                    key: report[section].get(key, {}).get("value")
                    for section, key in [("metrics", "HitRate@5"), ("metrics", "MRR@5"),
                                         ("metrics", "ActionAccuracy"), ("checks", "ScenarioSuccess"),
                                         ("checks", "ClarificationUseful"), ("metrics", "IngestionSuccessRate")]}))
            ledger = json.loads((root / "ledger.json").read_text())
            print("Ledger USD", ledger["accounted_usd"], "calls", len(ledger["calls"]), flush=True)


if __name__ == "__main__":
    main()
