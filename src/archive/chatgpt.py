"""ChatGPT's data export: conversations.json, or conversations-000.json and so on in a large one.

A chat is a tree, because an edited question or a regenerated answer starts a branch. Only the branch that
ChatGPT shows is kept, from `current_node` back to the root.
"""
from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from archive import mask
from archive.export_types import Chat
from archive.store import Message, clean_text

ENGINE = "chatgpt"

_FILE = re.compile(r"(?:.*/)?conversations(?:-\d+)?\.json")
_OWN = re.compile(r"(?:.*/)?(?:chat\.html|user\.json)")  # Claude's export has a conversations.json too, but not these

# Marks around sources: private-use characters now, 【...】 before. ChatGPT turns them into links.
_CITED = re.compile("\ue200[^\ue201]*\ue201|【[^】]*†[^】]*】")
_LEFT_OVER = re.compile("[\ue200-\ue206]")


def files(names: list[str]) -> list[str]:
    return sorted(n for n in names if _FILE.fullmatch(n)) if any(_OWN.fullmatch(n) for n in names) else []


def chat(item: dict[str, Any]) -> Chat | None:
    started = datetime.fromtimestamp(item["create_time"], UTC)
    messages: list[Message] = []
    last = None
    for m in _branch(item):
        if not (found := _read(m)):
            continue
        role, text = found
        when = datetime.fromtimestamp(m["create_time"], UTC) if m.get("create_time") else last or started
        # Some answers carry an earlier time than their question. The archive sorts by time, so keep the order.
        last = max(when, last or when)
        model = (m.get("metadata") or {}).get("model_slug") if role == "assistant" else None
        messages.append(Message(role=role, text=text, created_at=last, model=mask.mask(str(model)) if model else None))
    if not messages:
        return None
    return Chat(str(item.get("conversation_id") or item["id"]), item.get("title"), started, messages)


def _branch(item: dict[str, Any]) -> list[dict[str, Any]]:
    nodes, at = item["mapping"], item["current_node"]
    out, seen = [], set()
    while at is not None:
        if at in seen:
            raise ValueError("a loop")
        seen.add(at)
        if m := nodes[at].get("message"):
            out.append(m)
        at = nodes[at].get("parent")
    return out[::-1]


def _read(m: dict[str, Any]) -> tuple[str, str] | None:
    """Role and text of a message ChatGPT shows. Thinking, tool calls, tool output and hidden ones are not."""
    role, content, extra = m["author"]["role"], m["content"], m.get("metadata") or {}
    if (extra.get("is_visually_hidden_from_conversation") or m.get("recipient", "all") != "all"
            or m.get("channel") not in (None, "final")
            or content.get("content_type") not in ("text", "multimodal_text")):
        return None
    names = {str(a.get("id")): a.get("name") for a in extra.get("attachments") or []}
    words, images = [], []
    for part in content.get("parts") or []:
        if isinstance(part, str):
            words.append(part)
        elif part.get("content_type") == "audio_transcription":
            words.append(part.get("text") or "")
        elif part.get("content_type") == "image_asset_pointer":
            images.append(_label("image", names.pop(str(part.get("asset_pointer")).rpartition("://")[2], None)))
    if role == "tool":  # a picture ChatGPT made arrives as a tool's output; it is the answer
        return ("assistant", "\n".join(images)) if images else None
    if role not in ("user", "assistant"):
        return None
    text = "\n".join(words)
    if role == "assistant":
        text = _sources(text, extra.get("content_references") or [])
    # Attachments by name, never the bytes.
    text = clean_text("\n".join([text.strip(), *images, *(_label("file", n) for n in names.values())])).strip()
    return (role, text) if text else None


def _label(kind: str, name: str | None) -> str:
    return f"[{kind}: {name}]" if name else f"[{kind}]"


def _sources(text: str, references: list[dict[str, Any]]) -> str:
    """The answer as ChatGPT shows it: marks become links to the source, or go."""
    for r in references:
        mark = r.get("matched_text") or ""
        if _CITED.fullmatch(mark.strip()):
            link = r.get("alt") or (f" ([{r.get('title') or r['url']}]({r['url']}))" if r.get("url") else "")
            text = text.replace(mark, link, 1)
    return _LEFT_OVER.sub("", _CITED.sub("", text))
