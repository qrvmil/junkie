"""Plan normalization and multilingual retrieval for the model-assisted search."""
import re

from .rules import normalize, parse_query, tokenize


_LINK = re.compile(r"\b(?:ссылк\w*|urls?|links?)\b")
_INVENTORY = re.compile(
    r"\b(?:ссылк\w*|urls?|links?|формат\w*|все|сохраненн\w*|только|файл\w*|документ\w*|из|в|на|"
    r"saved|only|all|files?|documents?|in|format|pdf|pptx|docx|html|txt|md|tex)\b")
_UPLOAD = re.compile(r"\b(?:добав(?:и|л)\w*|загруз\w*|сохрани\w*|uploaded|added)\b")
_CALENDAR = re.compile(
    r"\b(?:что|когда|я|за|числа|года?|\d{1,4}|январ\w*|феврал\w*|март[ае]?|апрел\w*|ма[йяе]|"
    r"июн[ьяе]|июл[ьяе]|август[ае]?|сентябр\w*|октябр\w*|ноябр\w*|декабр\w*)\b")


def normalize_upload_date(plan, request, now, timezone):
    """Keep an upload date out of the text query when the user asks for an inventory."""
    filters = plan["filters"]
    text = normalize(request)
    if "uploaded_at" not in filters or filters.get("filename") or not _UPLOAD.search(text):
        return
    bounds = filters["uploaded_at"]
    # Correct only an unqualified day/month with matching calendar days. Leave ranges,
    # explicit years and relative dates to the planner.
    if not re.search(r"\b(?:\d{4}|прошл\w*|предыдущ\w*|позапрошл\w*)\b", text):
        parsed = parse_query(request, now, timezone)["filters"].get("uploaded_at")
        if parsed and all(bounds.get(k, "")[4:] == v[4:] for k, v in parsed.items()):
            filters["uploaded_at"] = parsed
    remaining = _CALENDAR.sub(" ", _UPLOAD.sub(" ", _INVENTORY.sub(" ", text)))
    if not tokenize(remaining) and _CALENDAR.search(text):
        plan.update(query="", translation=None)


def normalize_search(plan, request, context):
    """Keep hard filters separate from topical words, including in follow-ups."""
    filters = plan["filters"]
    if filters.get("filename"):
        # A filename can contain a year, subject or type without implying a filter.
        return
    text = normalize(request)
    previous = next((normalize(turn["content"]) for turn in reversed(context)
                     if turn["role"] == "user"), "")
    refining = re.search(r"\b(?:только|оставь|из (?:них|этих)|only|of these)\b", text)
    words = normalize(plan["query"])
    if _LINK.search(text) or (refining and _LINK.search(previous)):
        if not re.search(r"\b(?:без|кроме|without|excluding)\b", text):
            filters.setdefault("source_type", "url")
        if filters.get("source_type") and not tokenize(_INVENTORY.sub(" ", words)):
            fmt = re.search(r"\b(pdf|pptx|docx|html|txt|md|tex)\b", text)
            if fmt:
                filters.setdefault("format", fmt[1])
            plan.update(query="", translation=None)
    if re.search(r"\b(?:заявлени\w*|application form)\b", text):
        if not filters.get("doc_type") or filters["doc_type"] in {"form", "application"}:
            filters["doc_type"] = "application_form"
    if re.search(r"\b(?:контрольн\w*|midterm)\b", text) and filters.get("doc_type") in {None, "exam", "test", "midterm"}:
        filters["doc_type"] = "midterm"


def translation_for(plan):
    """Translations apply to topical relevance queries only, never to inventory or filenames."""
    alternate = (plan.get("translation") or "").strip()
    if (not alternate or not plan["query"].strip() or plan["filters"].get("filename")
            or plan["order_by"] != "relevance" or set(tokenize(alternate)) <= set(tokenize(plan["query"]))):
        return None
    return alternate


def merge_rankings(primary, alternate, limit):
    """Interleave the two ranked lists so scores from different languages need no calibration."""
    results = {}
    for i in range(limit):
        for page in (primary, alternate):
            if i < len(page["results"]):
                card = page["results"][i]
                results.setdefault(card["doc_id"], card)
    return list(results.values())[:limit], len(results) > limit or primary["has_more"] or alternate["has_more"]
