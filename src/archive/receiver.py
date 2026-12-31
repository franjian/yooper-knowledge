"""OTLP/HTTP endpoint for LiteLLM. It can add to the archive and cannot read message text back."""
from __future__ import annotations

import json
import logging
import os
import zlib

import psycopg
from fastapi import FastAPI, Request, Response
from fastapi.concurrency import run_in_threadpool
from google.protobuf.message import DecodeError
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)
from psycopg import sql

from archive import mask
from archive.otlp import Call, calls
from archive.store import find_continued, save, tagging_since

ENGINE = "litellm"
MAX_BODY = 64 * 1024 * 1024
PROTOBUF = "application/x-protobuf"

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
log = logging.getLogger("archive.receiver")
tagging_since()  # a date that cannot be read stops the start, not each call
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


def scoped(source: str, client_id: str) -> str:
    """Clients choose their session and call ids, so one key must never reach another key's rows."""
    return json.dumps([source, client_id], ensure_ascii=False)


def store_call(conn: psycopg.Connection, call: Call) -> bool:
    """One call, one transaction. Returns False when this call was already stored."""
    with conn.transaction():
        # A retry can overlap the first delivery; the second one waits here and then sees the row.
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (scoped(call.source, call.call_id),))
        known = conn.execute(
            """SELECT k.status, c.source_id FROM call k JOIN conversation c ON c.id = k.conversation_id
               WHERE k.source = %s AND k.call_id = %s
               UNION ALL
               SELECT k.status, c.source_id
               FROM waiting.call k JOIN waiting.conversation c ON c.id = k.conversation_id
               WHERE k.source = %s AND k.call_id = %s""",
            (call.source, call.call_id) * 2,
        ).fetchone()
        if known and (known[0] == "ok" or call.status == "error"):
            return False
        source_id = (
            (known[1] if known else None)
            or (scoped(call.source, call.session_id) if call.session_id else None)
            or find_continued(conn, ENGINE, call.source, call.history)
            or scoped(call.source, call.call_id)
        )
        saved = save(
            conn,
            engine=ENGINE,
            source_id=source_id,
            source=call.source,
            model=call.model,
            messages=[*call.history, *call.answer],
            started_at=call.started_at,
            last_at=call.ended_at,
            tags=call.tags,
        )
        conn.execute(
            sql.SQL("""INSERT INTO {}.call (call_id, conversation_id, source, model, provider, status,
                                 started_at, ended_at, tokens_in, tokens_out, cost_usd)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (source, call_id) DO UPDATE
                 SET status = excluded.status, ended_at = excluded.ended_at,
                     tokens_in = excluded.tokens_in, tokens_out = excluded.tokens_out,
                     cost_usd = excluded.cost_usd, model = excluded.model, provider = excluded.provider""").format(
                         sql.Identifier(saved.schema)),
            (call.call_id, saved.id, call.source, call.model, call.provider, call.status,
             call.started_at, call.ended_at, call.tokens_in, call.tokens_out, call.cost_usd),
        )
        return True


def ingest(request: ExportTraceServiceRequest) -> int:
    """Store every call in an export. Returns how many the database refused for good."""
    skip = [p.strip() for p in os.environ.get("SKIP_SOURCES", "").split(",") if p.strip()]
    found = list(calls(request, skip))
    stored = refused = 0
    if found:
        with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, connect_timeout=5) as conn:
            for call in found:
                try:
                    stored += store_call(conn, call)
                except psycopg.OperationalError:
                    raise  # the database is away: let LiteLLM send the batch again
                except psycopg.Error as exc:
                    refused += 1  # Postgres error text quotes the row, so log only the code
                    log.error("call %s refused: %s", call.call_id, exc.sqlstate)
        log.info("stored %d, already had %d, refused %d", stored, len(found) - stored - refused, refused)
    return refused


async def _body(request: Request) -> bytes | None:
    """The decompressed body, or None when it is larger than MAX_BODY."""
    gzipped = request.headers.get("content-encoding", "").lower() == "gzip"
    inflate = zlib.decompressobj(wbits=31) if gzipped else None
    body = bytearray()
    async for chunk in request.stream():
        body += inflate.decompress(chunk, MAX_BODY + 1 - len(body)) if inflate else chunk
        if len(body) > MAX_BODY:
            return None
    return bytes(body)


@app.post("/v1/traces")
async def traces(request: Request) -> Response:
    if request.headers.get("content-type", "").split(";")[0].strip() != PROTOBUF:
        return Response(status_code=415)
    try:
        body = await _body(request)
        if body is None:
            log.error("export larger than %d bytes refused", MAX_BODY)
            return Response(status_code=413)
        export = ExportTraceServiceRequest.FromString(body)
    except (DecodeError, zlib.error):
        return Response(status_code=400)
    try:
        refused = await run_in_threadpool(ingest, export)
    except psycopg.OperationalError as exc:
        log.error("database unavailable: %s", exc.sqlstate or type(exc).__name__)
        return Response(status_code=503)
    except mask.Unavailable as exc:
        log.error("nothing stored: %s", exc)  # LiteLLM sends the batch again for a while, then drops it
        return Response(status_code=503)
    reply = ExportTraceServiceResponse()
    if refused:
        reply.partial_success.rejected_spans = refused
    return Response(reply.SerializeToString(), media_type=PROTOBUF)


@app.get("/healthz")
def healthz() -> Response:
    try:
        with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=3) as conn:
            conn.execute("SELECT call_id FROM call LIMIT 1")
    except psycopg.Error:
        return Response("database unavailable", status_code=503)
    if problem := mask.problem():
        return Response(problem, status_code=503)
    return Response("ok")
