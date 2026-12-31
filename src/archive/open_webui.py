"""Import one account's Open WebUI chats from a snapshot (snapshot.py). Running it again adds only what is new."""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg

from archive import mask
from archive.marks import ARCHIVE, LEFT_OUT, by_hand
from archive.store import Message, clean_role, clean_text, is_known, save

ENGINE = "open-webui"
STILL_WRITING = timedelta(hours=1)

log = logging.getLogger("archive.open_webui")

# Thinking and tool output, which Open WebUI folds into the answer's text.
_FOLDED = re.compile(r'<details\s+type="(?:reasoning|tool_calls|code_interpreter)"[^>]*>.*?</details>\s*', re.S)


def messages(chat: dict[str, Any], now: datetime) -> list[Message]:
    """Every question and answer in a chat, oldest first, edited and regenerated ones included."""
    found = ((chat.get("history") or {}).get("messages") or {}).values()
    out = []
    for m in sorted(found, key=lambda m: m.get("timestamp") or 0):
        role = clean_role(str(m.get("role") or "user"))
        when = datetime.fromtimestamp(m.get("timestamp") or 0, UTC)
        if role == "assistant" and not m.get("done") and now - when < STILL_WRITING:
            continue  # half an answer would be stored next to the whole one; the next run takes it
        text = _text(m, role)
        if not text:
            continue
        usage = m.get("usage") or {}
        out.append(Message(
            role=role,
            text=text,
            created_at=when,
            model=mask.mask(str(m.get("model") or "")) or None,
            tokens=usage.get("completion_tokens") or usage.get("output_tokens"),
        ))
    return out


def _text(m: dict[str, Any], role: str) -> str:
    content = m.get("content") or ""
    if isinstance(content, list):
        content = "\n".join(p.get("text") or "" for p in content if isinstance(p, dict))
    if role == "assistant":
        content = _FOLDED.sub("", content)
    # Attachments by kind and name, never the bytes.
    files = [f"[{f.get('type') or 'file'}{': ' + f['name'] if f.get('name') else ''}]" for f in m.get("files") or []]
    return clean_text("\n".join([content.strip(), *files])).strip()


def _read(raw: str, rows: list[sqlite3.Row]) -> dict[str, Any]:
    """A chat as Open WebUI hands it out. From 0.14 on its messages are not in the chat itself but in rows."""
    chat = json.loads(raw)
    if not rows or isinstance((chat.get("history") or {}).get("messages"), dict):
        return chat
    parents = {row["id"]: f"{row['chat_id']}-{row['parent_id']}" for row in rows}

    def depth(key: str) -> int:
        above = set()
        while (key := parents.get(key)) and key not in above:
            above.add(key)
        return len(above)

    found = {}
    # A question and its answer can have the same second: the question first.
    for row in sorted(rows, key=lambda row: (depth(row["id"]), row["n"])):
        columns = {key: json.loads(row[key]) if row[key] else None for key in ("content", "files", "usage")}
        # `data` holds what the columns cannot, such as a time in another form, and overrules them.
        found[row["id"]] = {"role": row["role"], "model": row["model_id"], "done": row["done"],
                            "timestamp": row["created_at"], **columns, **(json.loads(row["data"] or "null") or {})}
    return {**chat, "history": {"messages": found}}


def _tags(raw: str | None) -> list[str]:
    """The chat's own tags. Open WebUI's tag generator, when it is on, replaces them after each answer."""
    found = json.loads(raw) if raw else []
    return [str(tag) for tag in found] if isinstance(found, list) else []


def _chats(snapshot: Path, user_id: str) -> tuple[list[tuple[str, str, str, str | None]], dict[str, list], int]:
    """(id, title, chat, tags) of every chat of the account, the messages kept in rows by chat, and how many chats
    other accounts have."""
    source = sqlite3.connect(f"{snapshot.resolve().as_uri()}?mode=ro", uri=True)
    try:
        if not source.execute("SELECT 1 FROM user WHERE id = ?", (user_id,)).fetchone():
            raise SystemExit("OPEN_WEBUI_USER_ID is not an account in this Open WebUI")
        # No ORDER BY: SQLite would sort these large rows through a file, and the container is read-only.
        chats = source.execute("SELECT id, title, chat, tags FROM chat WHERE user_id = ?", (user_id,)).fetchall()
        others = source.execute("SELECT count(*) FROM chat WHERE user_id <> ?", (user_id,)).fetchone()[0]
        rows = defaultdict(list)
        if source.execute("SELECT 1 FROM sqlite_master WHERE name = 'chat_message'").fetchone():
            source.row_factory = sqlite3.Row
            for row in source.execute("""SELECT * FROM chat_message WHERE chat_id IN
                                         (SELECT id FROM chat WHERE user_id = ?)""", (user_id,)):
                rows[row["chat_id"]].append(row)
    finally:
        source.close()
    return chats, rows, others


def count(snapshot: Path, user_id: str) -> None:
    """Only say what is there. Stores nothing."""
    chats, rows, _ = _chats(snapshot, user_id)
    now, tagged, marks = datetime.now(UTC), 0, Counter()
    for chat_id, title, raw, tags in chats:
        tagged += bool(own := _tags(tags))
        typed = [m.text for m in messages(_read(raw, rows.get(chat_id, [])), now) if m.role == "user"]
        marks[by_hand(typed, title, own)] += 1
    log.info("%d chats, nothing stored; %d have tags; marked by hand: %d to archive, %d to leave out",
             len(chats), tagged, marks[ARCHIVE], marks[LEFT_OUT])


def run(snapshot: Path, user_id: str, conn: psycopg.Connection) -> int:
    """Store the account's chats, one transaction each. Returns how many failed, and at least 1 when most chats
    have suddenly lost their text."""
    chats, rows, others = _chats(snapshot, user_id)

    def stored() -> tuple[int, int]:
        """How many chats are in the archive and in the waiting room."""
        return conn.execute(
            """SELECT (SELECT count(*) FROM conversation WHERE engine = %s),
                      (SELECT count(*) FROM waiting.conversation WHERE engine = %s)""", (ENGINE, ENGINE)).fetchone()

    before, added, empty, lost, failed = sum(stored()), 0, 0, 0, 0
    now = datetime.now(UTC)
    for chat_id, title, raw, tags in chats:
        try:
            found = messages(_read(raw, rows.get(chat_id, [])), now)
            if not found:
                empty += 1
                lost += is_known(conn, ENGINE, chat_id)
                continue
            with conn.transaction():
                added += save(
                    conn,
                    engine=ENGINE,
                    source_id=chat_id,
                    source=ENGINE,
                    model=next((m.model for m in reversed(found) if m.model), None),
                    title=title,
                    tags=_tags(tags),
                    messages=found,
                    started_at=found[0].created_at,
                    last_at=found[-1].created_at,
                ).new
        except psycopg.OperationalError:
            raise
        except psycopg.Error as exc:  # its text quotes the row, so log only the code
            failed += 1
            log.error("chat %s refused: %s", chat_id, exc.sqlstate)
        except (ValueError, TypeError, AttributeError, KeyError) as exc:
            failed += 1
            log.error("chat %s unreadable: %s", chat_id, type(exc).__name__)
    archived, waiting = stored()
    log.info("%d chats: %d new, %d new messages, %d without text, %d failed; %d archived in all, %d waiting; "
             "%d chats of other accounts left out", len(chats), archived + waiting - before, added, empty, failed,
             archived, waiting, others)
    if lost and 2 * empty > len(chats):
        failed += 1
        log.error("%d of %d chats have no text, and %d of them had some before: "
                  "Open WebUI may store its messages in another way now", empty, len(chats), lost)
    return failed


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    count_only = "--count" in sys.argv[1:]
    (path,) = (a for a in sys.argv[1:] if a != "--count")
    if count_only:
        count(Path(path), os.environ["OPEN_WEBUI_USER_ID"])
        return 0
    try:
        with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, connect_timeout=5) as conn:
            return 1 if run(Path(path), os.environ["OPEN_WEBUI_USER_ID"], conn) else 0
    except psycopg.OperationalError as exc:
        log.error("database unavailable: %s", exc.sqlstate or type(exc).__name__)
    except mask.Unavailable as exc:
        log.error("nothing stored: %s", exc)
    return 1


if __name__ == "__main__":
    sys.exit(main())
