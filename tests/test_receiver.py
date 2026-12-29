import gzip
import json
import logging

import psycopg
import pytest
from conftest import INGEST, edit

from archive import migrate

CHAT = "10e206a2-8b3f-4ace-afec-805b1141884e"
STREAM = "73017753-8f5c-487f-86b9-43298d58ed04"
FAILED = "c32cf952-c963-4699-9664-f132082568b6"
PROTOBUF = {"content-type": "application/x-protobuf"}


def send(client, body, **headers):
    return client.post("/v1/traces", content=body, headers={**PROTOBUF, **headers})


def messages(*pairs):
    return json.dumps([{"role": r, "parts": [{"type": "text", "content": t}]} for r, t in pairs])


def rows(db):
    return db.execute("SELECT role, text FROM message ORDER BY id").fetchall()


def count(db, table):
    return db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_real_export_is_stored_once(client, db, captured):
    for _ in range(3):
        assert send(client, captured).status_code == 200
    # chat, streamed chat, /v1/messages, /v1/responses and the failure; not the embedding
    assert count(db, "call") == 5
    assert count(db, "conversation") == 5
    got = db.execute(
        "SELECT m.role, m.text FROM message m JOIN call k USING (conversation_id)"
        " WHERE k.call_id = %s ORDER BY m.id", (CHAT,)
    ).fetchall()
    assert got == [
        ("system", "Be brief."),
        ("user", "What is six times seven?"),
        ("assistant", "The answer is forty-two."),
    ]


def test_tools_images_and_session_id(client, db, captured):
    send(client, edit(captured, STREAM))
    assert rows(db) == [
        ("user", "What is six times seven?"),
        ("assistant", '[tool call: t] {"a":1}'),
        ("tool", "tool says hi"),
        ("user", "and this?\n[image_url]"),
        ("assistant", "The answer is forty-two."),
    ]
    assert db.execute("SELECT source_id FROM conversation").fetchone() == ('["", "sess-1"]',)


def test_failure_keeps_the_question_and_a_later_success_replaces_it(client, db, captured):
    send(client, edit(captured, FAILED))
    assert db.execute("SELECT status FROM call").fetchone() == ("error",)
    assert rows(db) == [("user", "What is six times seven?")]
    ok = edit(captured, CHAT, litellm__call_id=FAILED,
              gen_ai__input__messages=messages(("user", "What is six times seven?")))
    send(client, ok)
    send(client, edit(captured, FAILED))  # a late failure does not undo it
    assert db.execute("SELECT status FROM call").fetchone() == ("ok",)
    assert count(db, "conversation") == 1
    assert [r[0] for r in rows(db)] == ["user", "assistant"]


def test_resent_history_continues_the_conversation(client, db, captured):
    turns = [("user", "hi"), ("assistant", "yes?\n"), ("user", "yes"), ("assistant", "yes?"), ("user", "yes")]
    for n in (1, 3, 5):
        history = [(r, t.strip()) for r, t in turns[:n]]
        answer = turns[n] if n < 5 else ("assistant", "bye")
        send(client, edit(captured, CHAT, litellm__call_id=f"c{n}",
                          gen_ai__input__messages=messages(*history),
                          gen_ai__output__messages=messages(answer)))
    assert count(db, "conversation") == 1
    assert [(r, t.strip()) for r, t in rows(db)] == [(r, t.strip()) for r, t in turns] + [("assistant", "bye")]


def test_same_question_twice_is_two_conversations(client, db, captured):
    for n in range(2):
        send(client, edit(captured, CHAT, litellm__call_id=f"c{n}"))
    assert count(db, "conversation") == 2


def test_another_callers_history_is_not_joined(client, db, captured):
    first = messages(("user", "hi"))
    second = messages(("user", "hi"), ("assistant", "hello"), ("user", "more"))
    send(client, edit(captured, CHAT, litellm__call_id="a", metadata__user_api_key_alias="one",
                      gen_ai__input__messages=first, gen_ai__output__messages=messages(("assistant", "hello"))))
    send(client, edit(captured, CHAT, litellm__call_id="b", metadata__user_api_key_alias="two",
                      gen_ai__input__messages=second))
    assert count(db, "conversation") == 2


@pytest.mark.parametrize("call_ids", [("a", "b"), ("same", "same")])
def test_ids_chosen_by_one_caller_do_not_reach_another(client, db, captured, call_ids):
    for alias, call_id in zip(("one", "two"), call_ids, strict=True):
        send(client, edit(captured, STREAM, litellm__call_id=call_id, metadata__user_api_key_alias=alias))
    assert db.execute("SELECT source FROM conversation ORDER BY id").fetchall() == [("one",), ("two",)]
    assert db.execute("SELECT count(DISTINCT conversation_id) FROM call").fetchone() == (2,)
    assert count(db, "message") == 10


def test_claude_code_header_is_the_session(client, db, captured):
    send(client, edit(captured, CHAT, metadata__requester_metadata="",
                      metadata__requester_custom_headers="{'x-claude-code-session-id': 'cc-1'}"))
    assert db.execute("SELECT source_id FROM conversation").fetchone() == ('["", "cc-1"]',)


def test_anthropic_tool_blocks(client, db, captured):
    parts = [
        {"role": "assistant", "parts": [{"type": "thinking", "thinking": "hmm"},
                                        {"type": "tool_use", "name": "Read", "input": {"p": "x"}}]},
        {"role": "user", "parts": [{"type": "tool_result", "content": [{"type": "text", "text": "file"}]}]},
    ]
    send(client, edit(captured, CHAT, gen_ai__input__messages=json.dumps(parts)))
    assert rows(db)[:2] == [("assistant", '[tool call: Read] {"p": "x"}'), ("tool", "file")]


@pytest.mark.parametrize("alias", ["bot-one", "bot-two", "health-check"])
def test_noise_is_skipped(client, db, captured, alias):
    assert send(client, edit(captured, CHAT, metadata__user_api_key_alias=alias)).status_code == 200
    assert count(db, "call") == 0


def test_redacted_messages_are_reported_not_stored(client, db, captured, caplog):
    with caplog.at_level(logging.ERROR):
        send(client, edit(captured, CHAT, gen_ai__input__messages=None))
    assert "arrived without messages" in caplog.text
    assert count(db, "call") == 0


def test_awkward_text(client, db, captured):
    huge = " ".join(f"w{i}é" for i in range(400_000))
    send(client, edit(captured, CHAT, gen_ai__input__messages=messages(("user", "nul\x00 \ud800"), ("user", huge))))
    assert rows(db)[0] == ("user", "nul ?")
    assert rows(db)[1][1] == huge


def test_word_search_uses_stemming(client, db, captured):
    send(client, edit(captured, CHAT, gen_ai__input__messages=messages(("user", "archiving questions"))))
    assert db.execute(
        "SELECT count(*) FROM message WHERE search_tsv @@ websearch_to_tsquery('english', 'archive question')"
    ).fetchone() == (1,)


def test_gzip_bad_bodies_and_limits(client, db, captured, monkeypatch):
    assert send(client, gzip.compress(edit(captured, CHAT)), **{"content-encoding": "gzip"}).status_code == 200
    assert count(db, "call") == 1
    assert send(client, b"\xff\xff").status_code == 400
    assert send(client, b"junk", **{"content-encoding": "gzip"}).status_code == 400
    assert client.post("/v1/traces", content=b"{}", headers={"content-type": "application/json"}).status_code == 415
    monkeypatch.setattr("archive.receiver.MAX_BODY", 1000)
    assert send(client, captured).status_code == 413
    bomb = gzip.compress(b"\0" * 10_000_000)
    assert send(client, bomb, **{"content-encoding": "gzip"}).status_code == 413


def test_database_away_asks_for_a_retry(client, db, captured, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
    assert send(client, captured).status_code == 503
    assert client.get("/healthz").status_code == 503


def test_no_message_text_in_the_logs(client, db, captured, caplog):
    with caplog.at_level(logging.DEBUG, logger="archive"):
        send(client, captured)
        send(client, edit(captured, CHAT, gen_ai__input__messages="[not json six times"))
    assert "unreadable span" in caplog.text
    assert "six times" not in caplog.text


def test_ingest_role_cannot_read_or_delete(client, db, captured):
    send(client, captured)
    assert client.get("/healthz").text == "ok"
    with psycopg.connect(INGEST, autocommit=True) as conn:
        for sql in ("SELECT text FROM message", "DELETE FROM message", "TRUNCATE call",
                    "UPDATE message SET text = ''", "CREATE TABLE x ()"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql)


def test_migrations_are_idempotent():
    import os

    assert migrate.run(os.environ["TEST_DATABASE_URL"], {"archive_ingest": "test"}) == []
