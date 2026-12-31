"""Give every question and answer its vectors, so that search can find it by meaning. Run it again for what is new."""
from __future__ import annotations

import hashlib
import logging
import os
import sys

import psycopg

from archive.embedding import Embedder, ModelError, TooLong, from_env

PIECE = 1500  # characters, about 400 tokens: small enough to be about one thing
SHORTEST = 100  # a piece the model still refuses at this length is a fault, not a long text
MESSAGES, BATCH = 64, 16  # stored together; sent together

log = logging.getLogger("archive.embed")


def pieces(text: str) -> list[tuple[int, str]]:
    """The text in order, cut where a paragraph, line, sentence or word ends, with where each piece begins."""
    out, start = [], 0
    while start < len(text):
        end = start + PIECE
        if end < len(text):
            for mark in ("\n\n", "\n", ". ", " "):
                if (at := text.rfind(mark, start + PIECE // 2, end)) >= 0:
                    end = at + len(mark)
                    break
        if text[start:end].strip():
            out.append((start, text[start:end]))
        start = end
    return out or [(0, text)]  # so that no message is looked at for ever


def halves(start: int, text: str, model: Embedder) -> list[tuple[int, str]]:
    """(start, vector) for one piece, halved until the model takes it. Few pieces need that: symbols are many tokens."""
    try:
        return [(start, model([text])[0])]
    except TooLong:
        if len(text) <= SHORTEST:
            raise
        half = len(text) // 2
        return halves(start, text[:half], model) + halves(start + half, text[half:], model)


def vectors(found: list[tuple[int, int, str]], model: Embedder) -> list[tuple[int, int, str]]:
    """(message, start, vector) for every (message, start, text)."""
    try:
        return [(m, start, v) for (m, start, _), v in zip(found, model([text for *_, text in found]), strict=True)]
    except TooLong:
        return [(m, at, v) for m, start, text in found for at, v in halves(start, text, model)]


def run(conn: psycopg.Connection, model: Embedder) -> tuple[int, int]:
    """Newest first. Returns how many messages were done and how many vectors that took."""
    if not conn.execute("SELECT pg_try_advisory_lock(727403)").fetchone()[0]:
        raise SystemExit("another run is still busy")
    done = made = 0
    while True:
        todo = conn.execute(
            """SELECT m.id, m.text FROM message m WHERE m.role IN ('user', 'assistant')
                 AND NOT EXISTS (SELECT 1 FROM message_embedding e WHERE e.message_id = m.id)
               ORDER BY m.id DESC LIMIT %s""", (MESSAGES,)).fetchall()
        if not todo:
            log.info("%d messages done, %d vectors", done, made)
            return done, made
        found = [(message, start, piece) for message, text in todo for start, piece in pieces(text)]
        rows = [row for at in range(0, len(found), BATCH) for row in vectors(found[at:at + BATCH], model)]
        # All pieces of a message or none. A text that was changed or deleted meanwhile keeps no vector of the old one.
        digests = {message: hashlib.md5(text.encode(), usedforsecurity=False).hexdigest() for message, text in todo}
        with conn.transaction(), conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO message_embedding (message_id, start, embedding)
                   SELECT m.id, %s, %s::vector FROM message m WHERE m.id = %s AND md5(m.text) = %s""",
                [(start, vector, message, digests[message]) for message, start, vector in rows])
        done, made = done + len(todo), made + len(rows)
        if done % (MESSAGES * 20) == 0:
            log.info("%d messages so far", done)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    try:
        with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, connect_timeout=5) as conn:
            run(conn, from_env())
        return 0
    except psycopg.Error as exc:  # its text can quote a row
        log.error("database: %s", exc.sqlstate or type(exc).__name__)
    except ModelError as exc:
        log.error("the embedding model failed: %s", exc)
    return 1


if __name__ == "__main__":
    sys.exit(main())
