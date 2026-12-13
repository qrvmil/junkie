"""One-file offline comparison. Only public IDs and metrics are rendered."""
import argparse
from html import escape
from pathlib import Path

from kt4.comparison_report import load

NAMES = {"G0": "Gemini · minimal", "G1": "Gemini · low", "L0": "Luna · none", "L1": "Luna · low"}
CATEGORIES = {
    "exact_search": "Точное совпадение", "semantic_search": "По смыслу", "filters": "Фильтры",
    "dates": "Даты", "typos_languages": "Опечатки и языки", "no_answer_offtopic": "Нет ответа",
    "ambiguity": "Неоднозначность", "dialogue_continuation": "Продолжение диалога",
    "security": "Доступ и безопасность", "more_than_five_results": "Большая выдача",
}
STYLE = """
*{box-sizing:border-box}body{background:#f4f4ef;color:#172734;font:16px/1.48 system-ui;margin:0}
main{width:min(1060px,94%);margin:38px auto 80px}h1{font-size:clamp(28px,5vw,54px);line-height:1.04;margin:18px 0}
h2{font-size:22px;margin:36px 0 10px}p{max-width:84ch;color:#495b65}small{font-size:13px;color:#526673}
header{border-top:5px solid #126759;padding-top:16px}header b{letter-spacing:.13em;color:#126759;font-size:13px}
section,details{background:#fff;border:1px solid #d6dfdb;border-radius:12px;overflow:auto;margin:8px 0}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums;white-space:nowrap;font-size:15px}
th,td{text-align:right;padding:12px 14px;border-bottom:1px solid #e8ebea}th{font-size:13px;color:#45616c}
th:first-child,td:first-child{text-align:left;font-weight:600}tr:last-child td{border:none}
tbody tr:hover{background:#f4f8fa}summary{cursor:pointer;padding:14px 18px;font-weight:600}
details p{padding:0 18px;word-break:normal}em{font-style:normal;color:#a14026;font-weight:600}
.good{color:#106751;font-weight:600}.track{display:block;width:100%;height:4px;background:#edf0ed;margin-top:5px}
.track i{display:block;height:100%;background:#167660}.cols{display:grid;grid-template-columns:1fr 1fr;gap:14px}
.cols div{min-width:0}summary:hover{color:#126759}small{display:block}footer{margin-top:32px}
@media(max-width:850px){.cols{display:block}td,th{padding:10px;font-size:14px}main{margin-top:20px}}
"""


def table(head, rows):
    labels = "".join(f"<th>{v}</th>" for v in head)
    body = "".join("<tr>" + "".join(f"<td>{v}</td>" for v in row) + "</tr>" for row in rows)
    return f"<section><table><thead><tr>{labels}</tr></thead><tbody>{body}</tbody></table></section>"


def pct(v):
    return f"{100*v:.2f}%"


def value(v, scale=1, digits=2):
    return "—" if v is None else f"{v*scale:.{digits}f}"


def passed(s, ok):
    return f'<span class="good">{s}</span>' if ok else f"<em>{s}</em>"


def render(data):
    def targets(t):
        m = t["telemetry"]
        return (t["hits"] >= 105 and t["with_useful_clarifications"] >= 126
                and m["MRR@5"] >= .75 and m["e2e_p95"] <= 6000)

    sections = ['<!doctype html><html lang="ru"><meta charset="utf-8">',
                '<meta name="viewport" content="width=device-width, initial-scale=1">',
                f'<title>Junkie · Сравнение моделей</title><style>{STYLE}</style><main>',
                '<header><b>JUNKIE &nbsp; / &nbsp; КТ4 &nbsp; / &nbsp; DEV</b>',
                '<h1>Что меняет режим low?</h1>',
                '<p>140 поисковых запросов × 3 повтора на конфигурацию. Открытая выборка. '
                'HitRate@5 считаем на 116 запросах с ожидаемым поиском. Действие засчитываем '
                'только при полезном уточнении, если оно требовалось.</p></header>']
    result, speeds, tokens = [], [], []
    for arm, name in NAMES.items():
        a = data["arms"][arm]
        s = a["search"]
        ok = sum(map(targets, a["trials"]))
        result.append([name, pct(s["HitRate@5"]), pct(a["strict"]["mean"]), value(s["MRR@5"],1,3),
                       value(s["e2e_p95"], .001), value(s["cost_usd"], 1000, 3), passed(f"{ok}/3", ok==3)])
        hits = sum(t["hits"] for t in a["trials"])
        spend = a["search_calls"]
        speeds.append([name, *[value(s[x], .001) for x in ("ttft_p50", "ttft_p95", "e2e_p50", "e2e_p95")],
                       f'{s["e2e_n"]}/{s["n"]}', value(s["cost_usd"], 420000/hits, 3) if hits else "—"])
        tokens.append([name, spend["calls"], spend["reasoning_reported"], a["search_reasoning_positive"],
                       spend["reasoning"], spend["truncated"], sum(spend["errors"].values())])
    sections += ['<h2>Качество и затраты</h2>',
        table(["Модель", "HitRate@5", "Действие", "MRR@5", "P95, с", "$ / 1000", "Цели"], result),
        '<small>Цели — число повторов с HitRate и действием ≥90%, MRR ≥0,75 и P95 ≤6 с одновременно. '
        'В таблице P95 по объединённым ответам. Нажмите на режим ниже для просмотра повторов.</small>']
    for arm, name in NAMES.items():
        a = data["arms"][arm]
        rows = []
        for i,t in enumerate(a["trials"],1):
            m = t["telemetry"]
            rows.append([passed(f"Повтор {i}", targets(t)), f'{t["hits"]}/116',
                         f'{t["with_useful_clarifications"]}/140', value(m["MRR@5"],1,3),
                         value(m["e2e_p95"],.001), *[f'{t[k]["sum_scored"]:.0f}/{t[k]["eligible"]}'
                                                      for k in ("clarify","overflow","scenarios")]])
        sections += [f'<details><summary>{name}</summary>',
                     table(["Серия", "Попадания", "Действия", "MRR", "P95, с", "Уточнения", "Выдача", "Сценарии"], rows),
                     f'<p>Доля запросов с изменением действия или ошибки между повторами '
                     f'{len(a["action_changes"])}/140.</p></details>']
    sections += ['<h2>Цена и время поиска</h2>',
        table(["Модель", "TTFT P50", "TTFT P95", "E2E P50", "E2E P95", "Замеры E2E", "$ / 1000 попаданий"], speeds),
        '<small>Время в секундах. Суммарная стоимость всех поисковых запросов делится на число попаданий '
        'в топ-5. Прочерк означает отсутствие полной тарификации.</small>',
        '<h2>Генерации при поиске</h2>',
        table(["Модель", "Вызовы", "Учёт reasoning", "Ненулевые", "Токены reasoning", "Обрезано", "Ошибки"],tokens),
        '<small>В одном запросе может быть несколько вызовов. Учитываем сообщённые провайдером токены. '
        'Режимы разных моделей могут отличаться по объёму вычислений.</small>']
    sections.append('<h2>Парные сравнения</h2><p>Разность в процентных пунктах и 95% интервалы по группам '
                    'связанных кейсов. Раскройте строку для просмотра изменений.</p>')
    for pair, comparison in data["paired"].items():
        a,b = pair.split("-")
        parts = []
        for metric, title in (("hit","Попадание"),("action","Действие")):
            m = comparison[metric]
            low,high = m["ci95"]
            parts.append(f'<p><b>{title} {100*m["delta"]:+.2f} п.п.</b> &nbsp; [{100*low:+.2f}, {100*high:+.2f}]</p>')
            for key, label in (("improved", "Лучше"), ("regressed","Хуже")):
                parts.append(f'<p>{label} ({len(m[key])}) · {escape(", ".join(m[key])) or "—"}</p>')
        sections += [f'<details><summary>{NAMES[a]} − {NAMES[b]} &nbsp; · &nbsp; '
                     f'HitRate {100*comparison["hit"]["delta"]:+.2f} п.п.</summary>', *parts, '</details>']
    sections.append('<h2>Верные действия по категориям</h2>')
    rows = []
    for key,title in CATEGORIES.items():
        row = [title]
        for arm in NAMES:
            n, total = data["arms"][arm]["categories"][key]["action"]
            row.append(f'{n}/{total}<span class="track"><i style="width:{100*n/total:.3f}%"></i></span>')
        rows.append(row)
    sections += [table(["Категория", *NAMES.values()], rows),
                 '<footer><small>Gemini 3.5 Flash Lite · GPT-6 Luna · судья GPT-6.3 Astra medium. '
                 'Rev. '+escape(data["protocol"]["git"][:10])+'. В итог не входят пилот и holdout.</small></footer></main></html>']
    return "\n".join(sections)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("metrics", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    args.destination.write_text(render(load(args.metrics)), encoding="utf-8")
