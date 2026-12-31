"""Marks set by hand. The source's own shape is tested through each importer."""
import psycopg
import pytest
from conftest import INGEST, edit
from test_claude_code import Transcript, importer, root, write  # noqa: F401  (fixtures)
from test_exports import chat as export_chat
from test_exports import export, load  # noqa: F401  (fixtures)
from test_exports import msg as export_msg
from test_receiver import CHAT, messages, send
from test_waiting import SINCE, land, put, started  # noqa: F401  (started is a fixture)

from archive.marks import by_hand, caller_tags, mark
from archive.store import Message, save


@pytest.mark.parametrize("text, expected", [
    ("#archive", "archive"), ("keep this #Archive \n", "archive"), ("no\n#skip", "left out"),
    ("look #skip\n[image: a photo.jpg]\n[file]", "left out"),
    ("#skip this one", None), ("#skipping", None), ("a#skip", None), ("##skip", None), ("skip", None), ("#skip.", None),
    ("what does this do?\n```\nrun #skip\n```", None), ("```\n#archive\n```\nthanks", None), ("", None)])
def test_a_mark_is_a_word_by_itself_at_the_end(text, expected):
    assert mark(text) == expected


def test_typed_beats_the_name_and_the_name_beats_the_tags():
    assert by_hand(["a #skip", "b #archive", "c"], "name #skip", ["skip"]) == "archive"
    assert by_hand(["a"], "name #skip", ["archive"]) == "left out"
    assert by_hand(["a"], "name", ["Archive", "skip"]) == "archive"
    assert by_hand(["a"], None, ["cooking"]) is None


def test_a_caller_can_have_fixed_tags():
    setting = "script-*=One+Two two, app=One,"
    assert caller_tags(setting, "script-a") == ["One", "Two two"]
    assert caller_tags(setting, "app") == ["One"]
    assert caller_tags(setting, "someone") == caller_tags("", "app") == []
    for wrong in ("app", "=One", "app=", "app=One+"):
        with pytest.raises(SystemExit):
            caller_tags(wrong, "app")


def verdicts(db):
    return {r[0]: r[1:] for r in db.execute("SELECT source_id, set_by, verdict FROM waiting.verdict")}


def test_claude_code(db, importer, root, started):  # noqa: F811
    write(root, Transcript("typed").user("hello #skip").claude("fine #archive"),
          Transcript("named").row("custom-title", customTitle="my session #archive").user("hello"),
          Transcript("answer").user("hello").claude("fine #skip"))
    importer()
    assert verdicts(db) == {"typed": ("hand", "left out"), "named": ("hand", "archive")}


def test_a_live_call(client, db, captured, started):  # noqa: F811
    for call, *turns in [("a", ("system", "be brief #skip"), ("user", "hi")),
                         ("b", ("user", "hi #skip"), ("assistant", "why?"), ("user", "changed my mind #archive"))]:
        send(client, edit(captured, CHAT, litellm__call_id=call, gen_ai__input__messages=messages(*turns)))
    assert list(verdicts(db).values()) == [("hand", "archive")]


@pytest.mark.parametrize("where, value, expected", [
    ("metadata__requester_custom_headers", "{'X-LiteLLM-Tags': 'cooking, skip'}", "left out"),
    ("metadata__requester_metadata", "{'tags': ['cooking', 'archive']}", "archive"),
    ("metadata__requester_metadata", "{'tags': 'archive'}", None)])
def test_a_requests_own_tags(client, db, captured, started, where, value, expected):  # noqa: F811
    send(client, edit(captured, CHAT, **{where: value}))
    assert list(verdicts(db).values()) == ([("hand", expected)] if expected else [])


def test_an_export(db, load, started, monkeypatch):  # noqa: F811
    monkeypatch.setenv("TAGGING_SINCE", "2020-01-01")
    load(export_chat("typed", export_msg("user", "hi #skip"), export_msg("assistant", "ok")),
         export_chat("named", export_msg("user", "hi"), title="Something #archive"),
         export_chat("plain", export_msg("user", "hi")))
    assert verdicts(db) == {"typed": ("hand", "left out"), "named": ("hand", "archive")}


def test_a_mark_is_remembered_and_can_be_changed(db, started):  # noqa: F811
    put("hi #skip", "ok")
    put("hi #skip", "ok", "more", "ok")  # new messages without a mark
    assert db.execute("SELECT verdict FROM waiting.chat").fetchone() == ("left out",)
    db.execute("UPDATE waiting.verdict SET set_by = 'model', verdict = 'archive', tags = '{x}'")
    put("hi #skip", "ok")
    assert verdicts(db) == {"c1": ("hand", "left out")}
    put("hi #skip", "ok", "more", "ok", "yes #archive")
    assert land() is not None
    put("hi #skip", "ok", "more", "ok", "yes #archive", "ok", "#skip")  # archived chats stay where they are
    assert db.execute("SELECT count(*) FROM waiting.conversation").fetchone() == (0,)


def test_a_mark_brings_back_a_chat_whose_text_was_deleted(db, started):  # noqa: F811
    put("hi", "ok")
    db.execute("""INSERT INTO waiting.verdict (engine, source_id, set_by, verdict, last_at)
                  SELECT engine, source_id, 'model', 'left out', last_at FROM waiting.conversation""")
    db.execute("DELETE FROM waiting.conversation")
    put("hi", "ok")
    assert db.execute("SELECT count(*) FROM waiting.conversation").fetchone() == (0,)
    with psycopg.connect(INGEST) as conn:  # the same chat, now with a tag in its source
        save(conn, engine="open-webui", source_id="c1", source="open-webui", model=None, title="A title",
             messages=[Message("user", "hi", SINCE)], started_at=SINCE, last_at=SINCE, tags=["archive"])
    assert land() is not None


def test_without_a_date_a_mark_changes_nothing(db):
    assert put("hi #skip").schema == "public"
    assert verdicts(db) == {}


def test_ingest_writes_only_verdicts_set_by_hand(db):
    for who in ("model", "caller"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), db.transaction():
            db.execute("SET LOCAL ROLE archive_ingest")
            db.execute("INSERT INTO waiting.verdict VALUES ('e', 's', '{}', %s, 'archive', now())", (who,))
