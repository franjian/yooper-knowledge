"""Store the sessions that claude_code_filter.py picked out, read from standard input.

    python -m archive.claude_code <source> < sessions        # source: a name for the machine they come from

Running it again adds only what is new.
"""
from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import Iterable
from datetime import datetime
from typing import Any

import psycopg

from archive import mask
from archive.store import Message, clean_text, save

ENGINE = "claude-code"

log = logging.getLogger("archive.claude_code")


def _message(m: dict[str, Any]) -> Message:
    if m["role"] not in ("user", "assistant"):
        raise ValueError("unexpected role")
    at = datetime.fromisoformat(m["at"])
    if at.tzinfo is None:
        raise ValueError("a time without a zone")
    return Message(role=m["role"], text=clean_text(m["text"]), created_at=at, model=m["model"], source_id=m["id"])


def _store(conn: psycopg.Connection, chat: dict[str, Any], source: str) -> tuple[bool, int]:
    """Returns whether the session is new, and how many of its messages are."""
    messages = [_message(m) for m in chat["messages"]]
    with conn.transaction():
        known = conn.execute("SELECT 1 FROM conversation WHERE engine = %s AND source_id = %s",
                             (ENGINE, mask.mask(chat["id"]))).fetchone()
        added = save(
            conn,
            engine=ENGINE,
            source_id=chat["id"],
            source=source,
            model=next((m.model for m in reversed(messages) if m.model), None),
            title=chat["title"],
            messages=messages,
            started_at=messages[0].created_at,
            last_at=messages[-1].created_at,
        )[1]
        if not known and not added:  # a copy of another session, with nothing of its own yet
            raise psycopg.Rollback
    return not known and added > 0, added


def run(lines: Iterable[str], source: str, conn: psycopg.Connection) -> int:
    """Store every session, one transaction each. Returns how many failed; a cut-off list counts as one."""
    read = new = added = failed = 0
    summary = None
    for line in lines:
        if summary is not None:
            raise ValueError("text after the counts")
        read += 1
        try:
            chat = json.loads(line)
            if "summary" in chat:
                summary = chat["summary"]
                read -= 1
                continue
            is_new, messages = _store(conn, chat, source)
            new += is_new
            added += messages
        except psycopg.OperationalError:
            raise
        except psycopg.Error as exc:  # its text quotes the row, so log only the code
            failed += 1
            log.error("session %d refused: %s", read, exc.sqlstate)
        except (ValueError, TypeError, AttributeError, KeyError, IndexError) as exc:
            failed += 1
            log.error("session %d unreadable: %s", read, type(exc).__name__)
    log.info("%s: %d sessions: %d new, %d new messages, %d failed", source, read, new, added, failed)
    if summary is None:
        log.error("%s: the list was cut off; the next run takes the rest", source)
        return failed + 1
    log.info("%s: on the machine: %s", source, ", ".join(f"{k} {v}" for k, v in summary.items()))
    return failed + int(summary.get("failed", 0))


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    (source,) = sys.argv[1:]
    try:
        with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, connect_timeout=5) as conn:
            return 1 if run(sys.stdin, source, conn) else 0
    except psycopg.OperationalError as exc:
        log.error("database unavailable: %s", exc.sqlstate or type(exc).__name__)
    except mask.Unavailable as exc:
        log.error("nothing stored: %s", exc)
    return 1


if __name__ == "__main__":
    sys.exit(main())
