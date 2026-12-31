"""What an approval page may see and search, and the three things it may do.

This service holds the login that can read every chat, so the page (a blog, for example) never needs it.
It hands over checked chats that hold no credential, and passes on the owner's yes or no. It decides nothing.
Of the chats that were left out of the archive it shows a line each, and can bring one back.
"""
from __future__ import annotations

import hmac
import logging
import os
from typing import Annotated

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from archive import embedding, mask, review

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
log = logging.getLogger("archive.handover")

TOKEN = os.environ["HANDOVER_TOKEN"]
if len(TOKEN) < 20:
    raise SystemExit("HANDOVER_TOKEN is missing or too short")

# Someone waits for the answer, so a model that is slow counts as away.
model = embedding.from_env(timeout=5) if os.environ.get("EMBED_URL") else None


class Approval(BaseModel):
    digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]  # the version that was on the screen
    override: bool = False  # the owner's second confirmation, for a chat that is held back


class Search(BaseModel):
    words: Annotated[str, Field(min_length=1, max_length=200)]  # as in a web search: "a phrase", or, -without
    meaning: bool = False  # words is a question in plain language: the chats closest to it, whatever words they use
    questions: bool = False  # look only in what the owner wrote
    engine: Annotated[str, Field(max_length=50)] | None = None
    year: Annotated[int, Field(ge=2000, le=2100)] | None = None


def authorized(authorization: Annotated[str, Header()] = "") -> None:
    if not hmac.compare_digest(authorization.encode(), f"Bearer {TOKEN}".encode()):
        raise HTTPException(401)


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


def connect() -> psycopg.Connection:
    return psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, connect_timeout=5)


def offered(conn: psycopg.Connection, only: int | None = None) -> tuple[list[dict], list[int]]:
    """The chats to hand over, and the ids of those that changed and wait for the filter.

    A chat in neither list must not be shown: it may hold a credential, is never to be published, or is gone.
    """
    chats, waiting = [], []
    # One statement, so the digest belongs to exactly this text.
    for chat, digest, current, title, started, state, reasons, decision, roles, texts in conn.execute(
            """SELECT c.id, r.digest, r.digest = conversation_digest(c.id), coalesce(c.title, ''), c.started_at,
                      r.state, r.reasons, r.decision,
                      ARRAY(SELECT m.role FROM message m WHERE m.conversation_id = c.id ORDER BY m.created_at, m.id),
                      ARRAY(SELECT m.text FROM message m WHERE m.conversation_id = c.id ORDER BY m.created_at, m.id)
               FROM review r JOIN conversation c ON c.id = r.conversation_id
               WHERE NOT r.secret AND (%(only)s::bigint IS NULL OR c.id = %(only)s)
                 AND NOT EXISTS (SELECT 1 FROM never_publish n WHERE (n.engine, n.source_id) = (c.engine, c.source_id))
               ORDER BY c.id""", {"only": only}):
        # The filter looked once. A password that joined the vault since then is found here.
        if review.secrets("\n\n".join([title, *texts])):
            log.warning("chat %d is not handed over: it may hold a credential", chat)
        elif not current:
            waiting.append(chat)
        else:
            chats.append({
                "id": chat, "digest": digest.hex(), "title": title, "started_at": started.isoformat(),
                "state": state, "reasons": reasons, "decision": decision,
                "messages": [{"role": r, "text": t} for r, t in zip(roles, texts, strict=True)
                             if r in ("user", "assistant")],
            })
    return chats, waiting


@app.get("/chats", dependencies=[Depends(authorized)])
def chats() -> dict:
    with connect() as conn:
        found, waiting = offered(conn)
    return {"chats": found, "waiting": waiting}


def searchable(conn: psycopg.Connection, wanted: Search) -> list[int]:
    """The chats that may be handed over, and of those only the ones asked for."""
    return [chat for chat, in conn.execute(
        """SELECT c.id FROM conversation c JOIN review r ON r.conversation_id = c.id
           WHERE NOT r.secret
             AND NOT EXISTS (SELECT 1 FROM never_publish n WHERE (n.engine, n.source_id) = (c.engine, c.source_id))
             AND (%(engine)s::text IS NULL OR c.engine = %(engine)s)
             AND (%(year)s::int IS NULL OR extract(year FROM c.started_at) = %(year)s)""", wanted.model_dump())]


def by_words(conn: psycopg.Connection, asked: dict) -> list[int]:
    return [chat for chat, in conn.execute(
            """WITH q AS (SELECT websearch_to_tsquery('english', %(words)s) AS q),
                    hit AS (SELECT m.conversation_id, max(ts_rank_cd(m.search_tsv, q, 1)) AS rank
                            FROM message m, q WHERE m.search_tsv @@ q AND m.role = ANY(%(roles)s) GROUP BY 1),
                    chat AS (SELECT c.*,
                                    NOT %(questions)s AND to_tsvector('english', coalesce(c.title, '')) @@ q AS titled
                             FROM conversation c, q WHERE c.id = ANY(%(chats)s))
               SELECT c.id FROM chat c LEFT JOIN hit ON hit.conversation_id = c.id
               WHERE c.titled OR hit.rank IS NOT NULL
               ORDER BY c.titled DESC, hit.rank DESC NULLS LAST, c.last_at DESC, c.id LIMIT 500""", asked)]


def by_meaning(conn: psycopg.Connection, asked: dict, vector: str) -> dict[int, tuple[int, int]]:
    """The 50 closest chats, closest first. Each with its closest passage: which message, and where in it.

    Messages are counted from 0, the way /chats lists them. Something is always closest, however far away it is.
    """
    return {chat: (nth, start) for chat, nth, start in conn.execute(
            """SELECT b.chat, (SELECT count(*) FROM message e WHERE e.conversation_id = b.chat
                                AND e.role IN ('user', 'assistant') AND (e.created_at, e.id) < (b.created_at, b.id)),
                       b.start
                FROM (SELECT DISTINCT ON (m.conversation_id) m.conversation_id AS chat, m.id, m.created_at, v.start,
                             v.embedding <=> %(vector)s::vector AS distance
                      FROM message_embedding v JOIN message m ON m.id = v.message_id
                      WHERE m.conversation_id = ANY(%(chats)s) AND m.role = ANY(%(roles)s)
                      ORDER BY chat, distance, m.id, v.start) b
                ORDER BY b.distance, b.chat LIMIT 50""", asked | {"vector": vector})}


@app.post("/search", dependencies=[Depends(authorized)])
def search(wanted: Search) -> dict:
    """Ids only, best first. The page shows its own copy of a chat, so it can never show one it was not handed."""
    vector = None
    if wanted.meaning:
        try:
            if model is None:
                raise embedding.ModelError("EMBED_URL is not set")
            vector, = model([wanted.words], embedding.QUESTION)
        except embedding.ModelError as exc:
            log.warning("search by meaning is not available, searching for the words: %s", exc)
    with connect() as conn:
        asked = wanted.model_dump() | {"chats": searchable(conn, wanted),
                                       "roles": ["user"] if wanted.questions else ["user", "assistant"]}
        passages = by_meaning(conn, asked, vector) if vector else {}
        found = list(passages) if vector else by_words(conn, asked)
        engines = conn.execute("""SELECT DISTINCT c.engine FROM conversation c JOIN review r ON r.conversation_id = c.id
                                  WHERE NOT r.secret ORDER BY 1""").fetchall()
    return {"chats": found, "engines": [r[0] for r in engines], "by": "meaning" if vector else "words",
            "passages": passages}


@app.post("/chats/{chat}/approve", dependencies=[Depends(authorized)])
def approve(chat: int, approval: Approval) -> dict:
    with connect() as conn:
        found, waiting = offered(conn, chat)
        if not found:
            raise HTTPException(409, f"chat {chat} " + (
                "changed, it has to be checked and read again" if waiting else "is not up for approval"))
        try:
            conn.execute("SELECT publish_approve(%s, %s, %s)",
                         (chat, bytes.fromhex(approval.digest), approval.override))
        except psycopg.errors.RaiseException as exc:
            raise HTTPException(409, exc.diag.message_primary) from None
    log.info("chat %d approved%s", chat, " although it was held back" if found[0]["state"] == "held" else "")
    return {"approved": chat}


@app.post("/chats/{chat}/withdraw", dependencies=[Depends(authorized)])
def withdraw(chat: int) -> dict:
    with connect() as conn:
        conn.execute("SELECT publish_withdraw(%s)", (chat,))
    log.info("chat %d withdrawn", chat)
    return {"withdrawn": chat}


@app.get("/left-out", dependencies=[Depends(authorized)])
def left_out() -> dict:
    """The chats whose tags kept them out of the archive, newest first, for as long as their text is kept."""
    with connect() as conn:
        rows = conn.execute(
            """SELECT id, started_at, engine, source, coalesce(title, ''), tags, set_by,
                      greatest(0, ceil(extract(epoch FROM last_at + interval '90 days' - now()) / 86400))::int
               FROM waiting.chat WHERE verdict = 'left out' ORDER BY last_at DESC, id DESC""").fetchall()
    return {"chats": [
        {"id": chat, "started_at": started.isoformat(), "engine": engine, "source": source, "tags": tags,
         "set_by": set_by, "days_left": days, "title": None if review.secrets(title) else title}  # null: withheld
        for chat, started, engine, source, title, tags, set_by, days in rows]}


@app.post("/left-out/{chat}/archive", dependencies=[Depends(authorized)])
def bring_back(chat: int) -> dict:
    with connect() as conn:
        archived, = conn.execute("SELECT waiting.bring_back(%s)", (chat,)).fetchone()
    if archived is None:
        raise HTTPException(409, "this chat is not in the list any more")
    log.info("waiting chat %d brought back as chat %d", chat, archived)
    return {"archived": archived}


@app.exception_handler(psycopg.Error)
@app.exception_handler(mask.Unavailable)
def unavailable(request: Request, exc: Exception) -> JSONResponse:
    # Postgres error text can quote a row, so only the code is logged.
    log.error("%s failed: %s", request.url.path,
              exc if isinstance(exc, mask.Unavailable) else exc.sqlstate or type(exc).__name__)
    return JSONResponse({"detail": "the archive is not available"}, status_code=503)


@app.get("/healthz")
def healthz() -> Response:
    try:
        with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=3) as conn:
            conn.execute("SELECT 1 FROM review LIMIT 1")
    except psycopg.Error:
        return Response("database unavailable", status_code=503)
    if problem := mask.problem():
        return Response(problem, status_code=503)
    return Response("ok")
