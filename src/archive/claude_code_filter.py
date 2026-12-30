"""Pick what a person typed, and Claude's text answers, out of Claude Code's transcripts.

It runs on the machine that has the transcripts, so everything else in them stays there: tool calls and their
output, thinking, system prompts, reminders, messages from other sessions, summaries and subagents.
Standard library only, for Python 3.9 or newer, and it takes no input: an SSH key can be limited to it.

It prints one session per line as JSON, then one line with the counts. With --count, only the counts.
"""
from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

TRANSCRIPTS = Path.home() / ".claude" / "projects"

# Claude Code sets these on a message that carries text the person did not write.
_NOT_TYPED = ("textNotTyped", "hostSaysNotTyped", "isMeta", "isSidechain", "isCompactSummary",
              "isVisibleInTranscriptOnly")
_WHO_WROTE_IT = ("origin", "promptSource", "turnOrigin")  # older versions have none of them
_REMINDER = re.compile(r"<system-reminder>.*?(?:</system-reminder>|\Z)", re.S)
_COMMAND = re.compile(r"\s*<command-(?:name|message)>")
_COMMAND_NAME = re.compile(r"<command-name>(.*?)</command-name>", re.S)
_COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
_INTERRUPTED = "[Request interrupted by user"


def _text(content: Any) -> str | None:
    """The text of a message, with pictures and files by kind only. None when it holds a tool's output."""
    if isinstance(content, str):
        return content
    parts = []
    for block in content if isinstance(content, list) else []:
        kind = block.get("type")
        if kind == "text":
            parts.append(block["text"])
        elif kind in ("image", "document"):
            parts.append(f"[{kind}]")
        else:
            return None
    return "\n".join(parts)


def _typed(row: dict[str, Any], older: bool) -> str | None:
    """What the person typed in this row, if anything."""
    if any(row.get(flag) for flag in _NOT_TYPED) or str(row.get("entrypoint")).startswith("sdk"):
        return None
    if row["type"] == "attachment":  # typed while Claude was working: it is written down nowhere else
        message = row.get("attachment") or {}
        if (message.get("type") != "queued_command" or message.get("commandMode") != "prompt"
                or any(message.get(flag) for flag in _NOT_TYPED)):
            return None
        origin, content = message.get("origin"), message.get("prompt")
    else:
        origin, content = row.get("origin"), row["message"].get("content")
    text = _text(content)
    if text is None:
        return None
    if older:
        if text.lstrip().startswith(("<", _INTERRUPTED, "Caveat:")):
            return None
    elif not isinstance(origin, dict) or origin.get("kind") != "human":
        return None
    if _COMMAND.match(text):  # a slash command, wrapped in tags
        found = [m[1].strip() for m in (_COMMAND_NAME.search(text), _COMMAND_ARGS.search(text)) if m]
        return " ".join(found).strip() or None
    return _REMINDER.sub("", text).strip() or None


def _answer(row: dict[str, Any]) -> str | None:
    message = row["message"]
    if row.get("isSidechain") or row.get("isApiErrorMessage") or message.get("model") == "<synthetic>":
        return None
    blocks = message.get("content")
    if isinstance(blocks, str):
        return blocks.strip() or None
    return "\n".join(b["text"] for b in blocks or [] if b.get("type") == "text").strip() or None


def session(path: Path, counts: Counter[str]) -> dict[str, Any] | None:
    """One transcript as a chat. None when nobody typed anything in it, or it has no text at all."""
    rows, titles = [], {}
    with path.open(encoding="utf-8", errors="replace") as lines:
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:  # the last line may still be being written
                counts["unreadable lines"] += 1
                continue
            kind = row.get("type")
            if kind in ("ai-title", "custom-title"):
                titles[kind] = row.get("aiTitle") or row.get("customTitle")
            elif kind in ("user", "assistant", "attachment") and row.get("uuid") and row.get("timestamp"):
                rows.append(row)
    older = not any(key in row for row in rows for key in _WHO_WROTE_IT)
    messages, typed, prompts = [], 0, 0
    for row in rows:
        if row["type"] == "assistant":
            role, text = "assistant", _answer(row)
        else:
            role, text = "user", _typed(row, older)
            if text is None:
                continue
            prompts += 1
            # `claude --bg <prompt>` marks its prompt as typed, but a program such as a job launcher passed it.
            if prompts == 1 and row.get("sessionKind") == "bg" and row.get("promptSource") == "typed":
                continue
            typed += 1
        if text:
            messages.append({"id": row["uuid"], "role": role, "text": text, "at": row["timestamp"],
                             "model": row["message"].get("model") if role == "assistant" else None})
    if not typed:
        if any(m["role"] == "assistant" for m in messages):
            counts["left out: nobody typed in it"] += 1
        else:
            counts["left out: empty"] += 1
        return None
    messages.sort(key=lambda m: m["at"])  # all are UTC in one format; the sort keeps the file's order for ties
    return {"id": path.stem, "title": titles.get("custom-title") or titles.get("ai-title"), "messages": messages}


def main(out: Any = None, root: Path | None = None, count_only: bool = False) -> int:
    out = out or sys.stdout
    counts: Counter[str] = Counter()
    first = last = None
    # One level down only: a session's subagents and tool results are in folders below that.
    for path in sorted((root or TRANSCRIPTS).glob("*/*.jsonl")):
        counts["files"] += 1
        try:
            chat = session(path, counts)
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            counts["failed"] += 1
            continue
        if chat is None:
            continue
        counts["sessions"] += 1
        for message in chat["messages"]:
            counts["typed" if message["role"] == "user" else "answers"] += 1
        times = [m["at"] for m in chat["messages"]]
        first, last = min([first or times[0], times[0]]), max([last or times[-1], times[-1]])
        if not count_only:
            print(json.dumps(chat), file=out)  # ASCII, so no terminal or locale can change it
    print(json.dumps({"summary": {"first": first, "last": last, **counts}}), file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main(count_only="--count" in sys.argv[1:]))
