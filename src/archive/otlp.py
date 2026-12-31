"""Turn LiteLLM's OpenTelemetry spans into calls worth archiving.

LiteLLM (OTel callback v1) emits several spans per request. Only `litellm_request` carries the
messages as parsed attributes; `raw_gen_ai_request` repeats them in the provider's own format.
"""
from __future__ import annotations

import ast
import json
import logging
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from fnmatch import fnmatch
from typing import Any

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from archive.mask import mask
from archive.store import Message, clean_role, clean_text

log = logging.getLogger("archive.otlp")

CHAT_CALLS = {
    "completion", "acompletion", "text_completion", "atext_completion",
    "anthropic_messages", "responses", "aresponses",
    "generate_content", "agenerate_content", "generate_content_stream", "agenerate_content_stream",
}
# Headers that carry a client's own conversation id, most specific first.
SESSION_HEADERS = ("x-litellm-session-id", "x-claude-code-session-id", "x-session-id", "x-litellm-trace-id")
STATUS_ERROR = 2


@dataclass(frozen=True)
class Call:
    call_id: str
    source: str
    session_id: str | None
    model: str | None
    provider: str | None
    status: str
    started_at: datetime
    ended_at: datetime
    tokens_in: int | None
    tokens_out: int | None
    cost_usd: float | None
    history: tuple[Message, ...]
    answer: tuple[Message, ...]
    tags: tuple[str, ...] = ()


def calls(request: ExportTraceServiceRequest, skip_sources: Sequence[str]) -> Iterator[Call]:
    """Every archivable call in one export. A span that cannot be read is logged and passed over."""
    for resource in request.resource_spans:
        for scope in resource.scope_spans:
            for span in scope.spans:
                if span.name != "litellm_request":
                    continue
                try:
                    call = _call(span, skip_sources)
                except (ValueError, TypeError, KeyError, AttributeError) as exc:
                    log.error("unreadable span: %s", type(exc).__name__)  # never the content
                    continue
                if call:
                    yield call


def _call(span: Any, skip_sources: Sequence[str]) -> Call | None:
    a = {kv.key: _value(kv.value) for kv in span.attributes}
    source = a.get("metadata.user_api_key_alias") or ""
    kind = a.get("gen_ai.operation.name") or a.get("llm.request.type")
    if any(fnmatch(source, pattern) for pattern in skip_sources):
        return None
    if kind not in CHAT_CALLS:
        log.info("skipped call type %s", kind)
        return None
    call_id = a.get("litellm.call_id")
    if not call_id:
        log.error("litellm_request span without a call id")
        return None
    call_id = mask(call_id)  # clients can choose it, and it is logged
    started, ended = _time(span.start_time_unix_nano), _time(span.end_time_unix_nano)
    model = mask(a.get("gen_ai.request.model") or "") or None
    history = _messages(a.get("gen_ai.input.messages"), started)
    if not history:
        # Either redaction is on in LiteLLM again or attributes were dropped. Both lose the archive.
        log.error("call %s arrived without messages", call_id)
        return None
    answer = _messages(
        a.get("gen_ai.output.messages"), ended, model=model, tokens=a.get("gen_ai.usage.output_tokens")
    )
    return Call(
        call_id=call_id,
        source=source,
        session_id=_session_id(a),
        model=model,
        provider=a.get("gen_ai.system") or None,
        status="error" if span.status.code == STATUS_ERROR else "ok",
        started_at=started,
        ended_at=ended,
        tokens_in=a.get("gen_ai.usage.input_tokens"),
        tokens_out=a.get("gen_ai.usage.output_tokens"),
        cost_usd=a.get("gen_ai.cost.total_cost"),
        history=tuple(history),
        answer=tuple(answer),
        tags=_tags(a),
    )


def _value(value: Any) -> Any:
    kind = value.WhichOneof("value")
    return getattr(value, kind) if kind else None


def _time(nanos: int) -> datetime:
    return datetime.fromtimestamp(nanos / 1e9, UTC)


def _headers(a: dict[str, Any]) -> dict[str, Any]:
    return {str(k).lower(): v for k, v in _dict(a.get("metadata.requester_custom_headers")).items()}


def _tags(a: dict[str, Any]) -> tuple[str, ...]:
    """The request's own tags: the header x-litellm-tags, or `tags` in its metadata."""
    listed = _dict(a.get("metadata.requester_metadata")).get("tags")
    return (*str(_headers(a).get("x-litellm-tags") or "").split(","),
            *(str(tag) for tag in (listed if isinstance(listed, list) else [])))


def _session_id(a: dict[str, Any]) -> str | None:
    found = _dict(a.get("metadata.requester_metadata")).get("session_id")
    if not found:
        headers = _headers(a)
        found = next((headers[h] for h in SESSION_HEADERS if headers.get(h)), None)
    return mask(clean_text(str(found))) if found else None


def _dict(raw: Any) -> dict[str, Any]:
    """LiteLLM writes these attributes as str(dict)."""
    try:
        value = ast.literal_eval(raw) if raw else {}
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _messages(
    raw: str | None, when: datetime, model: str | None = None, tokens: int | None = None
) -> list[Message]:
    out = []
    for item in json.loads(raw) if raw else []:
        parts = item.get("parts") or []
        texts = [t for t in (_part(p) for p in parts) if t]
        texts += [_tool_call(c.get("function") or {}) for c in item.get("tool_calls") or []]
        text = clean_text("\n".join(texts))
        if not text.strip():
            continue
        role = clean_role(str(item.get("role") or "user"))
        if role == "user" and parts and all(_kind(p) == "tool_result" for p in parts):
            role = "tool"  # Anthropic sends tool output as a user message
        out.append(Message(role=role, text=text, created_at=when, model=model, tokens=tokens))
    return out


def _kind(part: Any) -> str:
    return str(part.get("type") or "") if isinstance(part, dict) else "text"


def _part(part: Any) -> str:
    if isinstance(part, str):
        return part
    kind = _kind(part)
    if kind in ("thinking", "redacted_thinking", "reasoning"):
        return ""
    if kind in ("tool_use", "tool_call"):
        return _tool_call({"name": part.get("name"), "arguments": part.get("input", part.get("arguments"))})
    body = next((part[k] for k in ("text", "content", "result", "response") if part.get(k)), None)
    if isinstance(body, str):
        return body
    if isinstance(body, list):
        return "\n".join(t for t in map(_part, body) if t)
    return f"[{kind or 'attachment'}]"  # images and files: never the bytes


def _tool_call(function: dict[str, Any]) -> str:
    arguments = function.get("arguments")
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments, ensure_ascii=False) if arguments else ""
    return f"[tool call: {function.get('name') or 'unknown'}] {arguments}".rstrip()
