"""The waiting room: where a new chat goes, how it gets into the archive, and what is deleted."""
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from conftest import INGEST, OWNER, edit
from test_claude_code import Transcript, importer, root, write  # noqa: F401  (fixtures)
from test_receiver import CHAT, FAILED, count, messages, rows, send

from archive.store import Message, save, tagging_since

TAGGER = OWNER.replace("//archive_owner:test@", "//archive_tagger:test@")
SINCE = datetime(2026, 1, 1, tzinfo=UTC)
NOW = datetime.now(UTC)


@pytest.fixture
def started(monkeypatch):
    monkeypatch.setenv("TAGGING_SINCE", "2026-01-01")


def put(*texts, source_id="c1", at=SINCE, engine="open-webui", ids=None):
    found = [Message("assistant" if n % 2 else "user", t, at + timedelta(minutes=n), source_id=ids and ids[n])
             for n, t in enumerate(texts)]
    with psycopg.connect(INGEST, autocommit=True) as conn, conn.transaction():
        return save(conn, engine=engine, source_id=source_id, source=engine, model="m", title="A title",
                    messages=found, started_at=at, last_at=found[-1].created_at)


def decide(db, verdict, source_id="c1", engine="open-webui", tags=(), set_by="model"):
    db.execute(
        """INSERT INTO waiting.verdict (engine, source_id, tags, set_by, verdict, last_at)
           SELECT engine, source_id, %s, %s, %s, last_at FROM waiting.conversation WHERE (engine, source_id) = (%s, %s)
           ON CONFLICT (engine, source_id) DO UPDATE SET tags = excluded.tags, set_by = excluded.set_by,
               verdict = excluded.verdict, last_at = excluded.last_at""",
        (list(tags), set_by, verdict, engine, source_id))


def tagger(statement, *values):
    with psycopg.connect(TAGGER, autocommit=True) as conn:
        return conn.execute(statement, values).fetchone()[0]


def land(source_id="c1", engine="open-webui"):
    return tagger("SELECT waiting.land(%s, %s)", engine, source_id)


def clean_up():
    return tagger("SELECT waiting.clean_up()")


def counts(db):
    return tuple(count(db, t) for t in ("conversation", "message", "waiting.conversation", "waiting.message"))


# --- where a chat goes

def test_without_a_date_every_chat_goes_into_the_archive(db):
    assert tagging_since() is None
    assert put("hi", "hello").schema == "public"
    assert counts(db) == (1, 2, 0, 0)


def test_with_a_date_only_a_chat_that_started_after_it_waits(db, started):
    assert put("old", source_id="old", at=SINCE - timedelta(seconds=1)).schema == "public"
    assert put("new", source_id="new").schema == "waiting"
    assert put("new", source_id="new").new == 0
    assert counts(db) == (1, 1, 1, 1)


def test_an_archived_chat_keeps_growing_in_the_archive(db, monkeypatch):
    put("hi")
    monkeypatch.setenv("TAGGING_SINCE", "2026-01-01")
    assert put("hi", "hello", "more").new == 2
    assert counts(db) == (1, 3, 0, 0)


@pytest.mark.parametrize("setting, expected", [
    ("", None), (" ", None), ("2030-01-31", datetime(2030, 1, 31, tzinfo=UTC)),
    ("2030-01-31T00:00-05:00", datetime(2030, 1, 31, 5, tzinfo=UTC))])
def test_the_setting(monkeypatch, setting, expected):
    monkeypatch.setenv("TAGGING_SINCE", setting)
    assert tagging_since() == expected


def test_a_date_that_cannot_be_read_stops_the_start(monkeypatch):
    monkeypatch.setenv("TAGGING_SINCE", "tomorrow")
    with pytest.raises(SystemExit):
        tagging_since()


# --- live calls

def turn(client, captured, call_id, *history, answer="ok", **more):
    body = edit(captured, CHAT, litellm__call_id=call_id, gen_ai__input__messages=messages(*history),
                gen_ai__output__messages=messages(("assistant", answer)), **more)
    assert send(client, body).status_code == 200


def test_a_live_call_continues_its_chat_where_that_is(client, db, captured, monkeypatch):
    turn(client, captured, "a1", ("user", "archived"), answer="one")
    monkeypatch.setenv("TAGGING_SINCE", "2020-01-01")
    turn(client, captured, "a2", ("user", "archived"), ("assistant", "one"), ("user", "go on"), answer="two")
    assert (count(db, "conversation"), count(db, "message"), count(db, "call")) == (1, 4, 2)
    turn(client, captured, "w1", ("user", "waits"), answer="three")
    turn(client, captured, "w2", ("user", "waits"), ("assistant", "three"), ("user", "go on"), answer="four")
    assert counts(db) == (1, 4, 1, 4)
    assert (count(db, "call"), count(db, "waiting.call")) == (2, 2)
    turn(client, captured, "w2", ("user", "waits"))  # LiteLLM sends a batch again
    assert count(db, "waiting.call") == 2

    decide(db, "archive", db.execute("SELECT source_id FROM waiting.conversation").fetchone()[0], "litellm")
    received = db.execute("SELECT max(received_at) FROM waiting.call").fetchone()
    assert land(db.execute("SELECT source_id FROM waiting.conversation").fetchone()[0], "litellm")
    assert counts(db) == (2, 8, 0, 0)
    assert (count(db, "call"), count(db, "waiting.call")) == (4, 0)
    assert db.execute("SELECT max(received_at) FROM call").fetchone() == received
    turn(client, captured, "w3", ("user", "waits"), ("assistant", "four"), ("user", "bye"), answer="five")
    assert counts(db)[0] == 2 and counts(db)[2:] == (0, 0)


def test_a_retry_replaces_a_failed_call_that_waits(client, db, captured, started):
    send(client, edit(captured, FAILED))
    turn(client, captured, FAILED, ("user", "What is six times seven?"))
    assert db.execute("SELECT status FROM waiting.call").fetchall() == [("ok",)]
    assert counts(db)[2:] == (1, 2)


# --- into the archive

def test_only_an_archive_verdict_moves_a_chat_and_only_once(db, started):
    put("hi", "hello")
    assert land() is None
    for verdict in ("left out", "undecided"):
        decide(db, verdict)
        assert land() is None
    decide(db, "archive", tags=["one", "two"])
    before = db.execute("SELECT hash, role, text, model, created_at FROM waiting.message ORDER BY id").fetchall()
    assert land() is not None
    assert land() is None
    assert counts(db) == (1, 2, 0, 0)
    assert db.execute("SELECT hash, role, text, model, created_at FROM message ORDER BY id").fetchall() == before
    assert db.execute("SELECT title, model, started_at FROM conversation").fetchone() == ("A title", "m", SINCE)
    assert db.execute("SELECT tags, verdict FROM waiting.verdict").fetchone() == (["one", "two"], "archive")
    assert put("hi", "hello", "more").new == 1  # the next import goes on in the archive
    assert counts(db) == (1, 3, 0, 0)


def test_a_chat_that_is_in_both_places_is_merged_without_doubles(db, started, monkeypatch):
    put("hi", "hello")
    monkeypatch.setenv("TAGGING_SINCE", "")  # the way back
    put("hi", "hello", "more")
    decide(db, "archive")
    assert land() == db.execute("SELECT id FROM conversation").fetchone()[0]
    assert counts(db) == (1, 3, 0, 0)


def fork(root):  # noqa: F811
    first = Transcript("first").user("question").claude("answer")
    second = Transcript("second")
    second.rows = [dict(r) for r in first.rows]
    write(root, first, second)
    return second


def test_a_fork_is_whole_when_its_original_is_left_out(db, importer, root, started):  # noqa: F811
    second = fork(root)
    second.start = 10
    write(root, second.user("another question").claude("another answer"))
    importer()
    assert counts(db) == (0, 0, 2, 6)
    decide(db, "left out", "first", "claude-code")
    decide(db, "archive", "second", "claude-code")
    assert land("second", "claude-code")
    assert [t for _, t in rows(db)] == ["question", "answer", "another question", "another answer"]


def test_a_fork_shares_its_beginning_with_an_archived_original(db, importer, root, started):  # noqa: F811
    second = fork(root)
    second.start = 10
    write(root, second.user("another question"))
    importer()
    for name in ("first", "second"):
        decide(db, "archive", name, "claude-code")
        assert land(name, "claude-code")
    assert count(db, "conversation") == 2
    assert [t for _, t in rows(db)] == ["question", "answer", "another question"]


def test_a_copy_with_nothing_of_its_own_adds_no_empty_chat(db, importer, root, started):  # noqa: F811
    fork(root)
    importer()
    for name in ("first", "second"):
        decide(db, "archive", name, "claude-code")
        land(name, "claude-code")
    assert counts(db) == (1, 2, 0, 0)
    importer()  # and it is not offered again every night
    assert counts(db) == (1, 2, 0, 0)


# --- left out

def test_new_messages_undo_a_verdict_unless_it_was_set_by_hand(db, started):
    put("hi")
    decide(db, "left out")
    put("hi", "hello")
    assert db.execute("SELECT verdict FROM waiting.chat").fetchone() == ("undecided",)
    decide(db, "left out", set_by="hand")
    put("hi", "hello", "more")
    assert db.execute("SELECT verdict FROM waiting.chat").fetchone() == ("left out",)


def test_clean_up_deletes_only_old_chats_that_were_left_out(db, monkeypatch):
    old, recent = NOW - timedelta(days=91), NOW - timedelta(days=89)
    put("archived", source_id="archived", at=old)
    monkeypatch.setenv("TAGGING_SINCE", "2020-01-01")
    for name, at, verdict in [("old", old, "left out"), ("recent", recent, "left out"), ("undecided", old, None),
                              ("said undecided", old, "undecided"), ("to land", old, "archive"),
                              ("grown", old, "left out"), ("by hand", old, "left out")]:
        put("text", source_id=name, at=at)
        if verdict:
            decide(db, verdict, name, set_by="hand" if name == "by hand" else "model")
    put("text", "more", source_id="grown", at=old)
    put("text", "more", source_id="by hand", at=old)
    assert clean_up() == 2
    assert {r[0] for r in db.execute("SELECT source_id FROM waiting.conversation")} == {
        "recent", "undecided", "said undecided", "to land", "grown"}
    assert count(db, "conversation") == 1
    assert count(db, "waiting.verdict") == 6

    # The importers offer the same chats again every night.
    put("text", source_id="old", at=old)
    put("text", "more", source_id="by hand", at=old)
    assert count(db, "waiting.conversation") == 5
    put("text", "a new message", source_id="old", at=old)
    assert db.execute("SELECT verdict FROM waiting.chat WHERE source_id = 'old'").fetchone() == ("undecided",)
    assert count(db, "waiting.message") == 8


# --- who may do what

@pytest.mark.parametrize("role", ["archive_filter", "archive_embed", "archive_app", "archive_public"])
def test_readers_of_the_archive_cannot_see_the_waiting_room(db, role):
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db.transaction():
        db.execute(f"SET LOCAL ROLE {role}")
        db.execute("SELECT id FROM waiting.conversation")


@pytest.mark.parametrize("statement", [
    "SELECT id FROM public.conversation", "SELECT text FROM public.message", "DELETE FROM public.conversation",
    "DELETE FROM waiting.conversation", "INSERT INTO public.message (role) VALUES ('user')"])
def test_the_tagging_role_can_only_move_and_clean_up(db, statement):
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db.transaction():
        db.execute("SET LOCAL ROLE archive_tagger")
        db.execute(statement)


@pytest.mark.parametrize("statement", [
    "SELECT text FROM waiting.message", "SELECT title FROM waiting.conversation", "DELETE FROM waiting.conversation",
    "SELECT waiting.land('open-webui', 'c1')", "SELECT waiting.clean_up()"])
def test_ingest_cannot_read_text_delete_or_move(db, statement):
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db.transaction():
        db.execute("SET LOCAL ROLE archive_ingest")
        db.execute(statement)
