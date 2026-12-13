"""Generate the tables for design doc sections 3, 6 and 7 from a completed suite."""
from .dashboard import fmt


def markdown(summary, protocol):
    lines = ["# Junkie · КТ4", "",
             f"Код `{protocol['git']}`, модель `{protocol['model'] or 'без LLM'}`, повторов на вариант — {protocol['repeat']}.",
             "Выборка включает holdout 1.2.0 на общем корпусе." if protocol["split"] == "full"
             else "Только открытая выборка. Для итоговой оценки нужен holdout.", "",
             "## Качество и бюджеты", "",
             "Значения по повторам даны как среднее ± стандартное отклонение. "
             "Квантили рассчитаны внутри каждого повтора. Цена включает генерации сервиса, судья учитывается отдельно.", "",
             "| Вариант | Срез | Запросов за повтор | HitRate@5 | MRR@5 | TTFT P95, мс | E2E P95, мс | USD/запрос |",
             "|---|---|---:|---:|---:|---:|---:|---:|"]
    for arm, datasets in summary.items():
        for split in ("search", "dev", "holdout", "ingestion"):
            if split not in datasets or (split == "dev" and "holdout" not in datasets):
                continue
            data = datasets[split]
            values = []
            for name, pattern in [("HitRate@5", ".2%"), ("MRR@5", ".4f"), ("ttft_p95", ".1f"),
                                  ("e2e_p95", ".1f"), ("cost_usd", ".7f")]:
                stat = data["variation"].get(name)
                values.append(f"{fmt(stat['mean'], pattern)} ± {fmt(stat['sd'], pattern)}" if stat else "—")
            lines.append(f"| {arm} | {split} | {data['trials'][0]['n']} | " + " | ".join(values) + " |")
    lines += ["", "## Состояние и отказы", "",
              "Доли по всем повторам. Прирост суммирует изменения в независимых копиях архива.", "",
              "| Вариант | Прирост, байт | Попадание истории | Лишние ID | Вытеснения | Отказы | Эскалации | Ошибки инструментов |",
              "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for arm, datasets in summary.items():
        stats = datasets["all"]["pooled"]
        values = [fmt(stats[k], ".2%") for k in ("history_hit", "irrelevant", "refusal", "escalation", "tool_errors")]
        values.insert(2, str(stats["evictions"]))
        lines.append(f"| {arm} | {stats['growth_bytes']} | " + " | ".join(values) + " |")
    lines += ["", "Прочерк означает отсутствие применимых наблюдений или неполный учёт.", ""]
    if "Junkie" in summary:
        lines += ["## Сравнение по HitRate@5", ""]
        for split in ("search", "holdout"):
            if split not in summary["Junkie"]:
                continue
            values = {arm: data[split]["variation"]["HitRate@5"]["mean"] for arm, data in summary.items()
                      if "HitRate@5" in data[split]["variation"]}
            if not {"B0", "B1", "Junkie"}.issubset(values):
                continue
            best = max(("B0", "B1"), key=values.get)
            delta = values["Junkie"] - values[best]
            lines.append(f"- {split} — разница Junkie с лучшим baseline ({best}) составляет {100 * delta:+.2f} п.п.")
        search = summary["Junkie"]["search"]["variation"]
        if "HitRate@5" in search and "e2e_p95" in search:
            passed = search["HitRate@5"]["min"] >= .90 and search["e2e_p95"]["max"] <= 6000
            lines.append("- Обе цели поиска по HitRate и P95 достигнуты в каждом повторе." if passed
                         else "- Хотя бы в одном повторе нарушена цель поиска по HitRate или P95.")
    if all(key in summary for key in ("p0-s0", "p0-s1", "p1-s0", "p1-s1")):
        lines += ["## Парные разницы HitRate@5 на dev", ""]
        for before, after in (("p0-s0", "p1-s0"), ("p0-s1", "p1-s1"), ("p0-s0", "p0-s1"), ("p1-s0", "p1-s1")):
            pairs = zip(summary[before]["dev"]["trials"], summary[after]["dev"]["trials"], strict=True)
            changes = [f"{100 * (b['HitRate@5'] - a['HitRate@5']):+.2f}" for a, b in pairs]
            lines.append(f"- {before} → {after}, п.п. по повторам — " + ", ".join(changes))
    return "\n".join(lines) + "\n"
