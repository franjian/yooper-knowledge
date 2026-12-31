"""Write conversations without ever doubling a message. Every importer goes through save()."""
from __future__ import annotations

import hashlib
import os
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import NamedTuple

import psycopg
from psycopg import sql

from archive.marks import by_hand
from archive.mask import mask

ROLES = {"system", "user", "assistant", "tool"}
_ROLE_ALIASES = {"developer": "system", "function": "tool", "model": "assistant", "human": "user"}


@dataclass(frozen=True)
class Message:
    role: str
    text: str
    created_at: datetime
    model: str | None = None
    tokens: int | None = None
    source_id: str | None = None  # the source's own id, only if no two messages anywhere share one


def clean_role(role: str) -> str:
    role = _ROLE_ALIASES.get(role, role)
    return role if role in ROLES else "user"


def clean_text(text: str) -> str:
    """Postgres text cannot hold NUL, and a lone surrogate cannot be encoded."""
    return text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


def hashes(messages: Iterable[Message]) -> list[bytes]:
    """One hash per message: role, text, and how many identical ones came before it.

    The count keeps a second "yes" in a conversation, while a client that re-sends the whole
    history on each turn produces the same hashes again. Clients trim answers before sending them
    back, so outer whitespace does not count.
    """
    seen: Counter[tuple[str, str]] = Counter()
    out = []
    for m in messages:
        text = m.text.strip()
        key = (m.role, text)
        out.append(hashlib.sha256(f"{m.role}\x00{seen[key]}\x00{text}".encode()).digest())
        seen[key] += 1
    return out


def masked(messages: Iterable[Message]) -> list[Message]:
    return [replace(m, text=mask(m.text)) for m in messages]


class Saved(NamedTuple):
    id: int | None  # None when the chat was decided on before and has nothing new
    new: int
    schema: str = "public"  # or "waiting"


def tagging_since() -> datetime | None:
    """Chats that start from here on wait for their tags. None, the default: every chat goes into the archive."""
    if not (setting := os.environ.get("TAGGING_SINCE", "").strip()):
        return None
    try:
        since = datetime.fromisoformat(setting)
    except ValueError:
        raise SystemExit("TAGGING_SINCE must be empty or a date, like 2030-01-31 or 2030-01-31T00:00-05:00") from None
    return since if since.tzinfo else since.replace(tzinfo=UTC)


def is_known(conn: psycopg.Connection, engine: str, source_id: str) -> bool:
    """Whether this chat is in the archive or the waiting room."""
    key = (engine, mask(source_id))
    return conn.execute(
        """SELECT EXISTS (SELECT 1 FROM conversation WHERE (engine, source_id) = (%s, %s))
               OR EXISTS (SELECT 1 FROM waiting.conversation WHERE (engine, source_id) = (%s, %s))""",
        (*key, *key)).fetchone()[0]


def find_continued(
    conn: psycopg.Connection, engine: str, source: str, messages: Sequence[Message]
) -> str | None:
    """The conversation a re-sent history belongs to: the newest one from the same caller that
    holds both the last assistant message and the first user message of that history."""
    messages = masked(messages)  # what was stored
    digests = hashes(messages)
    answers = [h for m, h in zip(messages, digests, strict=True) if m.role == "assistant"]
    questions = [h for m, h in zip(messages, digests, strict=True) if m.role == "user"]
    if not answers or not questions:
        return None
    asked = {"engine": engine, "source": source, "answer": answers[-1], "question": questions[0]}
    row = conn.execute(
        """SELECT c.source_id, c.last_at FROM conversation c
           WHERE c.engine = %(engine)s AND c.source = %(source)s
             AND EXISTS (SELECT 1 FROM message m WHERE m.conversation_id = c.id AND m.hash = %(answer)s)
             AND EXISTS (SELECT 1 FROM message m WHERE m.conversation_id = c.id AND m.hash = %(question)s)
           UNION ALL
           SELECT c.source_id, c.last_at FROM waiting.conversation c
           WHERE c.engine = %(engine)s AND c.source = %(source)s
             AND EXISTS (SELECT 1 FROM waiting.message m WHERE m.conversation_id = c.id AND m.hash = %(answer)s)
             AND EXISTS (SELECT 1 FROM waiting.message m WHERE m.conversation_id = c.id AND m.hash = %(question)s)
           ORDER BY last_at DESC LIMIT 1""", asked).fetchone()
    return row[0] if row else None


def _waits(conn: psycopg.Connection, engine: str, source_id: str, started_at: datetime) -> bool:
    """Whether a chat goes to the waiting room: it started after the switch-on and is not archived already."""
    since = tagging_since()
    if since is None or started_at < since:
        return False
    # Until the end of the transaction, so that it cannot be moved to the archive meanwhile.
    conn.execute("SELECT waiting.lock_chat(%s, %s)", (engine, source_id))
    return not conn.execute("SELECT 1 FROM conversation WHERE engine = %s AND source_id = %s",
                            (engine, source_id)).fetchone()


def save(
    conn: psycopg.Connection,
    *,
    engine: str,
    source_id: str,
    source: str,
    model: str | None,
    messages: Sequence[Message],
    started_at: datetime,
    last_at: datetime,
    title: str | None = None,
    tags: Sequence[str] = (),
) -> Saved:
    """Store a conversation, masked, in the archive or the waiting room. Call it inside a transaction.

    A chat that waits gets its verdict at once if a person marked it: see marks.py. `tags` are the source's own.

    The title is only set on a new conversation, so one changed in the archive stays changed.
    In the archive, a message whose source_id is already stored, in any conversation, is not stored again.
    Raises mask.Unavailable, before anything is written, when secrets cannot be recognised.
    """
    source_id, messages = mask(source_id), masked(messages)
    title = mask(clean_text(title)) if title else None
    schema = "waiting" if _waits(conn, engine, source_id, started_at) else "public"
    marked = schema == "waiting" and by_hand((m.text for m in messages if m.role == "user"), title, tags)
    if marked:
        # A mark that is new or was changed counts, also for a chat whose text was deleted meanwhile.
        conn.execute(
            """INSERT INTO waiting.verdict AS v (engine, source_id, set_by, verdict, last_at)
               VALUES (%s, %s, 'hand', %s, 'epoch')
               ON CONFLICT (engine, source_id) DO UPDATE
                 SET tags = '{}', set_by = 'hand', verdict = excluded.verdict, last_at = 'epoch', set_at = now()
                 WHERE (v.set_by, v.verdict) <> ('hand', excluded.verdict)""", (engine, source_id, marked))
    if schema == "waiting" and conn.execute(
            """SELECT 1 FROM waiting.verdict v WHERE v.engine = %s AND v.source_id = %s AND v.last_at >= %s
                 AND NOT EXISTS (SELECT 1 FROM waiting.conversation c
                                 WHERE (c.engine, c.source_id) = (v.engine, v.source_id))""",
            (engine, source_id, last_at)).fetchone():
        return Saved(None, 0, schema)  # its text was deleted, or it is a copy with nothing of its own
    conversation_id = conn.execute(
        sql.SQL("""INSERT INTO {}.conversation AS c (engine, source_id, source, model, title, started_at, last_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (engine, source_id) DO UPDATE
             SET last_at = greatest(c.last_at, excluded.last_at),
                 started_at = least(c.started_at, excluded.started_at)
           RETURNING id""").format(sql.Identifier(schema)),
        (engine, source_id, source, model, title, started_at, last_at),
    ).fetchone()[0]
    add = sql.SQL("""INSERT INTO {}.message (conversation_id, hash, role, text, model, created_at, tokens, source_id)
                     VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""").format(sql.Identifier(schema))
    new = 0
    for m, digest in zip(messages, hashes(messages), strict=True):
        new += conn.execute(
            add, (conversation_id, digest, m.role, m.text, m.model, m.created_at, m.tokens, m.source_id)).rowcount
    return Saved(conversation_id, new, schema)
