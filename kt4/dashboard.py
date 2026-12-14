"""Local Rich dashboard. Read OTEL JSONL and join evaluation rows strictly by trace ID."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
from statistics import fmean, pstdev
from zipfile import ZipFile

from rich.console import Console
from rich.table import Table

from eval.kt3.common import read_jsonl
from eval.kt3.telemetry import percentile

DATASETS = ("all", "search", "dev", "holdout", "clean", "ingestion", "scenarios")


def traces(path):
    groups = defaultdict(list)
    if path.is_file():
        with ZipFile(path) as archive:
            rows = [json.loads(line) for line in archive.open("spans.jsonl")]
    else:
        rows = read_jsonl(path / "spans.jsonl")
    for row in rows:
        groups[row["trace_id"]].append(row)
    result = {}
    for key, group in groups.items():
        roots = [s for s in group if s["parent_id"] is None]
        if len(roots) != 1:
            raise ValueError(f"{key}: expected one root")
        root = roots[0]
        ids = {s["span_id"] for s in group}
        if len(ids) != len(group) or any(s["parent_id"] and s["parent_id"] not in ids for s in group):
            raise ValueError(f"{key}: broken span tree")
        result[key] = root, sorted(group, key=lambda x: x["start_ns"])
    return result


def responses(directory):
    for dataset in ("search", "clean", "ingestion", "scenarios"):
        for row in read_jsonl(directory / f"{dataset}.jsonl"):
            for step in (row["steps"] if dataset == "scenarios" else [row]):
                yield dataset, step


def observations(path):
    groups = traces(path)
    if path.is_file():
        with ZipFile(path) as archive:
            for row in json.loads(archive.read("observations.json")):
                root, spans = groups.pop(row["id"])
                yield {**root["attributes"], **row, "spans": spans}
        if groups:
            raise ValueError("Unmatched trace IDs in snapshot")
        return
    protocol = json.loads((path / "protocol.json").read_text())
    for arm in protocol["arms"]:
        for repeat in range(1, protocol["repeat"] + 1):
            series = f"{arm}-{repeat:02d}"
            directory = path / series
            cases = {c["id"]: c for c in read_jsonl(directory / "cases.jsonl")}
            report = json.loads((directory / "report.json").read_text())["cases"]
            for dataset, row in responses(directory):
                root, spans = groups.pop(row["trace_id"])
                fields = root["attributes"]
                if (fields["case"], fields["dataset"], fields["series"]) != (row["id"], dataset, series):
                    raise ValueError("Mismatched trace and evaluation output")
                case = cases.get(row["id"]) if dataset == "search" else None
                scores = report.get(row["id"], {}) if case else {}
                gold = case["expected"] if case else {}
                applicable = set(gold.get("relevant_doc_ids", []) + gold.get("clarify_candidates", []))
                contexts = [s["input"]["context"] for s in row.get("trace", {}).get("model_steps", [])
                            if s["purpose"] == "query" and "input" in s]
                docs = {d for turns in contexts for turn in turns if turn["role"] == "assistant"
                        for d in turn.get("result_doc_ids", [])}
                yield {**fields, "arm": arm, "repeat": repeat, "id": row["trace_id"], "spans": spans,
                       "split": ("holdout" if case["id"].startswith("H") else "dev") if case else dataset,
                       "irrelevant": bool(docs - applicable) if docs and applicable else None,
                       "metrics": scores.get("metrics", {})}
    if groups:
        raise ValueError("Orphaned traces in evaluation")


def mean(items):
    values = [v for v in items if v is not None]
    return fmean(values) if values else None


def aggregate(rows):
    tools, steps, ttft, prices, e2e, hits, noise = [], [], [], [], [], [], []
    for row in rows:
        models = [s for s in row["spans"] if s["name"].startswith("model.") and s["attributes"]["attempted"]]
        attempts = [s for s in row["spans"] if s["name"].startswith("tool.")]
        tools.extend(s["status"] == "ERROR" for s in attempts)
        steps.append(len(attempts) + len(models))
        prices.extend(s["attributes"].get("cost_usd") for s in models)
        if models and "ttft_ms" in models[0]["attributes"]:
            ttft.append((models[0]["start_ns"] - row["spans"][0]["start_ns"]) / 1e6 +
                        models[0]["attributes"]["ttft_ms"])
        if row["outcome"] == "ok" and row.get("action") != "reject":
            e2e.append(row["e2e_ms"])
        hits.extend(s["attributes"]["hit"] for s in row["spans"] if s["name"] == "state.context")
        if row["irrelevant"] is not None:
            noise.append(row["irrelevant"])
    n = len(rows)
    result = {"n": n, "ttft_n": len(ttft), "e2e_n": len(e2e), "tool_n": len(tools),
              "context_n": len(hits), "noise_n": len(noise), "missing_prices": prices.count(None),
              "cost_usd": sum(prices) / n if n and None not in prices else None,
              "refusal": mean(r.get("action") == "refuse" for r in rows),
              "escalation": mean(r["escalated"] for r in rows),
              "errors": mean(r["outcome"] != "ok" for r in rows),
              "tool_errors": mean(tools), "steps_mean": mean(steps), "steps_max": max(steps, default=None),
              "archive_peak": max((r["archive_bytes"] for r in rows), default=None),
              "growth_bytes": sum(r["growth_bytes"] for r in rows), "history_hit": mean(hits),
              "irrelevant": mean(noise), "evictions": sum(bool(s["attributes"]["evicted"]) for r in rows
                                  for s in r["spans"] if s["name"] == "state.context")}
    for label, sample in (("ttft", ttft), ("e2e", e2e), ("steps", steps)):
        for pct in (50, 95):
            result[f"{label}_p{pct}"] = percentile(sample, pct / 100)
    for name in ("HitRate@5", "MRR@5", "Recall@5", "ActionAccuracy"):
        scores = [r["metrics"].get(name, {}).get("value") for r in rows]
        result[name] = mean(scores)
        result[name + "_n"] = len(scores) - scores.count(None)
    return result


def selected(row, dataset):
    return dataset == "all" or dataset in {row["dataset"], row["split"]}


def summarize(path):
    rows = list(observations(path))
    summary = {}
    for arm in sorted({r["arm"] for r in rows}):
        repeats = sorted({r["repeat"] for r in rows if r["arm"] == arm})
        summary[arm] = {}
        for dataset in DATASETS:
            cohort = [r for r in rows if r["arm"] == arm and selected(r, dataset)]
            if not cohort:
                continue
            trials = [aggregate([r for r in cohort if r["repeat"] == i]) for i in repeats]
            variation = {}
            for key in ("HitRate@5", "MRR@5", "Recall@5", "ActionAccuracy", "e2e_p95", "ttft_p95", "cost_usd"):
                vals = [trial[key] for trial in trials]
                if None not in vals:
                    variation[key] = {"mean": fmean(vals), "sd": pstdev(vals), "min": min(vals), "max": max(vals)}
            summary[arm][dataset] = {"pooled": aggregate(cohort), "trials": trials, "variation": variation}
    return summary


def fmt(value, pattern=".2f"):
    return "—" if value is None else format(value, pattern)


def render(rows, console, dataset):
    data = defaultdict(list)
    for r in rows:
        if selected(r, dataset):
            data[r["arm"]].append(r)
    if not data:
        console.print("Нет наблюдений в этом срезе.")
        return
    totals = {arm: aggregate(sample) for arm, sample in sorted(data.items())}
    console.print(f"[bold cyan]Junkie  /  {dataset}[/]    {sum(d['n'] for d in totals.values())} запросов")
    table = Table("Показатель", *totals, header_style="bold cyan", border_style="dim", min_width=60)
    for name, keys, pattern in [
        ("Запросы", "n", "d"), ("HitRate@5", "HitRate@5", ".1%"),
        ("MRR@5 / Recall@5", "MRR@5 Recall@5", ".3f"),
        ("Действие верно", "ActionAccuracy", ".1%"),
        ("TTFT P50 / P95, мс", "ttft_p50 ttft_p95", ".1f"),
        ("E2E P50 / P95, мс", "e2e_p50 e2e_p95", ".1f"),
        ("Замеры TTFT / E2E", "ttft_n e2e_n", "d"),
        ("USD за запрос", "cost_usd", ".6f"),
        ("Отказ / эскалация", "refusal escalation", ".1%"), ("Сбои", "errors", ".1%"),
        ("Ошибки инструментов", "tool_errors", ".1%"), ("Попытки инструментов", "tool_n", "d"),
        ("Шаги, среднее / P95", "steps_mean steps_p95", ".1f"), ("Максимум шагов", "steps_max", "d"),
        ("Пик архива, байт", "archive_peak", ",d"), ("Прирост, байт", "growth_bytes", ",d"),
        ("История в контексте", "history_hit", ".1%"), ("Лишний ID в контексте", "irrelevant", ".1%"),
        ("Чтения / контексты с gold", "context_n noise_n", "d"), ("Вытеснения", "evictions", "d")]:
        table.add_row(name, *[" / ".join(fmt(v[k], pattern) for k in keys.split()) for v in totals.values()])
    console.print(table)
    console.print("[dim]— нет данных · TTFT до первого текста модели · E2E до готового ответа[/]")
    console.print("[bold]P95 E2E по повторам, мс[/]")
    points = [(arm, i, aggregate([r for r in sample if r["repeat"] == i])["e2e_p95"])
              for arm, sample in sorted(data.items()) for i in sorted({r["repeat"] for r in sample})]
    scale = max((v or 0 for _, _, v in points), default=0) or 1
    for arm, i, value in points:
        width = round(28 * (value or 0) / scale)
        color = "yellow" if dataset in {"search", "dev", "holdout"} and (value or 0) > 6000 else "cyan"
        console.print(f"{arm:>9}  {i:02}  [{color}]{'━' * width}[/] {fmt(value, '.1f')}")
    console.print("[bold]Самые долгие запросы[/]")
    ordered = sorted((r for sample in data.values() for r in sample), key=lambda r: -r["e2e_ms"])
    for r in ordered[:5]:
        console.print(f"{r['series']:>12}  {r['case']:>6}  {r['e2e_ms']:8.1f} мс  {r['id']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--dataset", choices=DATASETS, default="all")
    parser.add_argument("--arm")
    parser.add_argument("--repeat", type=int)
    parser.add_argument("--trace")
    parser.add_argument("--details", action="store_true", help="Include private local evaluation inputs and outputs")
    args = parser.parse_args()
    console = Console()
    if args.trace:
        group = traces(args.path).get(args.trace)
        if not group:
            parser.error("Unknown trace ID")
        console.print_json(data=group[1])
        if args.details and args.path.is_file():
            parser.error("Private data is unavailable in a dashboard snapshot")
        if args.details:
            directory = args.path / group[0]["attributes"]["series"]
            private = next(r for _, r in responses(directory) if r["trace_id"] == args.trace)
            console.print_json(data=private["trace"])
            if "metadata" in private:
                console.print_json(data=private["metadata"])
        return
    if args.details:
        parser.error("--details requires --trace")
    rows = [r for r in observations(args.path) if (not args.arm or args.arm == r["arm"])
            and (not args.repeat or args.repeat == r["repeat"])]
    render(rows, console, args.dataset)


if __name__ == "__main__":
    main()
