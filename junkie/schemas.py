"""One contract for provider schemas and untrusted model responses."""
from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, model_validator

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Interval(Strict):
    gte: str | None = None
    lt: str | None = None

    @model_validator(mode="after")
    def check_dates(self):
        for bound in (self.gte, self.lt):
            if bound is not None and date.fromisoformat(bound).isoformat() != bound:
                raise ValueError("Expected YYYY-MM-DD")
        if not (self.gte or self.lt) or (self.gte and self.lt and self.gte >= self.lt):
            raise ValueError("Empty date interval")
        return self


class ContentDate(Interval):
    event: Text | None = None


class Filters(Strict):
    format: Text | None = None
    source_type: Text | None = None
    doc_type: Text | None = None
    filename: Text | None = None
    uploaded_at: Interval | None = None
    content_date: ContentDate | None = None


class Search(Strict):
    action: Literal["search"]
    query: str
    translation: str | None = None
    verify_item: bool = False
    filters: Filters = Field(default_factory=Filters)
    order_by: Literal["relevance", "uploaded_at_asc", "uploaded_at_desc"] = "relevance"
    open_first: bool = False


class Clarify(Strict):
    action: Literal["clarify"]
    question: Text


class Refuse(Strict):
    action: Literal["refuse"]
    reason: Text | None = None


class GetDocument(Strict):
    action: Literal["get_document"]
    doc_id: Text


class Open(Strict):
    action: Literal["open"]
    doc_id: Text


class NoResult(Strict):
    action: Literal["no_result"]


class Metadata(Strict):
    title: Text
    description: Text
    topic: Text
    tags: list[Text]


class Check(Strict):
    passed: bool
    reason: Text


class Checks(Strict):
    mentions_more: Check | None = None
    suggests_narrowing: Check | None = None
    clarification_useful: Check | None = None


class Judgment(Strict):
    checks: Checks


Plan = Annotated[Search | GetDocument | Clarify | Refuse, Field(discriminator="action")]
Choice = Annotated[Open | Clarify | NoResult, Field(discriminator="action")]
ADAPTERS = {name: TypeAdapter(model) for name, model in
            {"query": Plan, "choose": Choice, "metadata": Metadata, "judge": Judgment}.items()}


def response_format(purpose):
    # Structured Outputs requires a root object and all keys required.
    # Nullable fields stand for absent filters. The business union stays discriminated.
    def convert(node):
        if isinstance(node, list):
            return [convert(v) for v in node]
        if not isinstance(node, dict):
            return node
        result = {("anyOf" if k == "oneOf" else k): convert(v)
                  for k, v in node.items() if k not in {"discriminator", "default", "title"} or
                  (k == "title" and isinstance(v, dict))}
        if "properties" in result:
            result["required"] = list(result["properties"])
        return result

    schema = convert(ADAPTERS[purpose].json_schema())
    if "anyOf" in schema:
        schema = {"type": "object", "$defs": schema["$defs"], "additionalProperties": False,
                  "properties": {"decision": {"anyOf": schema["anyOf"]}}, "required": ["decision"]}
    return {"type": "json_schema", "json_schema": {"name": purpose, "strict": True, "schema": schema}}
