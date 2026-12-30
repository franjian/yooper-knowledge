"""Write conversations without ever doubling a message. Every importer goes through save()."""
from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime

import psycopg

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
    row = conn.execute(
        """SELECT c.source_id FROM conversation c
           WHERE c.engine = %s AND c.source = %s
             AND EXISTS (SELECT 1 FROM message m WHERE m.conversation_id = c.id AND m.hash = %s)
             AND EXISTS (SELECT 1 FROM message m WHERE m.conversation_id = c.id AND m.hash = %s)
           ORDER BY c.last_at DESC LIMIT 1""",
        (engine, source, answers[-1], questions[0]),
    ).fetchone()
    return row[0] if row else None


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
) -> tuple[int, int]:
    """Store a conversation, masked. Returns its id and how many messages were new.

    The title is only set on a new conversation, so one changed in the archive stays changed.
    A message whose source_id is already stored, in any conversation, is not stored again.
    Raises mask.Unavailable, before anything is written, when secrets cannot be recognised.
    """
    source_id, messages = mask(source_id), masked(messages)
    title = mask(clean_text(title)) if title else None
    conversation_id = conn.execute(
        """INSERT INTO conversation AS c (engine, source_id, source, model, title, started_at, last_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (engine, source_id) DO UPDATE
             SET last_at = greatest(c.last_at, excluded.last_at),
                 started_at = least(c.started_at, excluded.started_at)
           RETURNING id""",
        (engine, source_id, source, model, title, started_at, last_at),
    ).fetchone()[0]
    new = 0
    for m, digest in zip(messages, hashes(messages), strict=True):
        new += conn.execute(
            """INSERT INTO message (conversation_id, hash, role, text, model, created_at, tokens, source_id)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
            (conversation_id, digest, m.role, m.text, m.model, m.created_at, m.tokens, m.source_id),
        ).rowcount
    return conversation_id, new
