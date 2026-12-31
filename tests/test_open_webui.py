"""Made-up chats in the shape Open WebUI 0.13 stores them."""
import json
import sqlite3
from datetime import UTC, datetime

import psycopg
import pytest
from conftest import INGEST, write_fingerprints
from test_receiver import count, rows

from archive import mask, open_webui
from archive.snapshot import snapshot

ME, OTHER = "user-me", "user-other"
T0 = 1_790_000_000


def msg(role, content, at, **more):
    extra = {"done": True, "model": "some-model"} if role == "assistant" else {}
    return {"role": role, "content": content, "timestamp": T0 + at, **extra, **more}


def chat(*found):
    return {"history": {"messages": {str(n): m for n, m in enumerate(found)}, "currentId": "0"}}


@pytest.fixture
def live(tmp_path):
    """A database in WAL mode, still open, so its rows are only in the WAL file."""
    path = tmp_path / "webui.db"
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("CREATE TABLE user (id TEXT, email TEXT)")
    conn.execute("CREATE TABLE auth (id TEXT, password TEXT)")
    conn.execute("CREATE TABLE chat (id TEXT, user_id TEXT, title TEXT, chat JSON, meta JSON)")
    conn.executemany("INSERT INTO user VALUES (?, 'someone@example.com')", [(ME,), (OTHER,)])
    yield path, conn
    conn.close()


@pytest.fixture
def importer(db, live, tmp_path):
    path, _ = live

    def go(user=ME):
        copy = tmp_path / "copy.db"
        copy.unlink(missing_ok=True)
        snapshot(path, copy)
        with psycopg.connect(INGEST, autocommit=True) as conn:
            return open_webui.run(copy, user, conn)

    return go


def put(live, chat_id, body, user=ME, title="A title", meta="{}"):
    live[1].execute("DELETE FROM chat WHERE id = ?", (chat_id,))
    raw = body if isinstance(body, str) else json.dumps(body)
    live[1].execute("INSERT INTO chat VALUES (?, ?, ?, ?, ?)", (chat_id, user, title, raw, meta))


def test_second_run_adds_nothing_and_a_grown_chat_only_its_new_messages(importer, live, db):
    turns = [msg("user", "yes", 0), msg("assistant", "sure?", 1, usage={"completion_tokens": 7}), msg("user", "yes", 2)]
    put(live, "c1", chat(*turns))
    put(live, "c2", chat(msg("user", "yes", 0)))
    for _ in range(2):
        assert importer() == 0
        assert (count(db, "conversation"), count(db, "message")) == (2, 4)
    put(live, "c1", chat(*turns, msg("assistant", "good", 3)))
    importer()
    assert (count(db, "conversation"), count(db, "message")) == (2, 5)
    assert db.execute("SELECT engine, source, model, title, started_at, last_at FROM conversation"
                      " WHERE source_id = 'c1'").fetchone() == (
        "open-webui", "open-webui", "some-model", "A title",
        datetime.fromtimestamp(T0, UTC), datetime.fromtimestamp(T0 + 3, UTC))
    assert db.execute("SELECT model, tokens FROM message WHERE text = 'sure?'").fetchone() == ("some-model", 7)


def test_other_accounts_are_counted_and_left_out(importer, live, db, caplog):
    put(live, "mine", chat(msg("user", "my question", 0)))
    put(live, "theirs", chat(msg("user", "their question", 0)), user=OTHER)
    with caplog.at_level("INFO"):
        importer()
    assert rows(db) == [("user", "my question")]
    assert "1 chats of other accounts left out" in caplog.text
    assert "question" not in caplog.text


def test_an_unknown_account_is_an_error(importer):
    with pytest.raises(SystemExit):
        importer(user="nobody")


def test_edited_and_regenerated_versions_are_kept_in_order(importer, live, db):
    put(live, "c", chat(msg("user", "second try", 5), msg("user", "first try", 0), msg("assistant", "a", 1),
                        msg("assistant", "b", 2)))
    importer()
    assert [t for _, t in rows(db)] == ["first try", "a", "b", "second try"]


def test_thinking_and_tool_output_are_left_out_and_attachments_are_named(importer, live, db):
    folded = "".join(f'<details type="{k}" done="true">\n<summary>x</summary>\nhidden\n</details>\n'
                     for k in ("reasoning", "tool_calls", "code_interpreter"))
    put(live, "c", chat(
        msg("user", "look", 0, files=[{"type": "file", "name": "plan.pdf", "url": "u"}]),
        msg("assistant", f"{folded}Seen.\n<details><summary>More</summary>kept</details>", 1,
            output=[{"type": "function_call_output", "output": "hidden"}]),
        msg("assistant", "", 2, files=[{"type": "image", "url": "data:image/png;base64,AAAA"}]),
        msg("assistant", "", 3, error={"content": "failed"}),
    ))
    importer()
    assert rows(db) == [("user", "look\n[file: plan.pdf]"),
                        ("assistant", "Seen.\n<details><summary>More</summary>kept</details>"),
                        ("assistant", "[image]")]


def test_an_answer_still_being_written_waits_for_the_next_run(importer, live, db):
    now = datetime.now(UTC).timestamp() - T0
    put(live, "c", chat(msg("user", "q", now), msg("assistant", "half an", now, done=False),
                        msg("assistant", "stopped by hand", 0, done=False)))
    importer()
    assert [t for _, t in rows(db)] == ["stopped by hand", "q"]
    put(live, "c", chat(msg("user", "q", now), msg("assistant", "half an answer", now)))
    importer()
    assert [t for _, t in rows(db)] == ["stopped by hand", "q", "half an answer"]


def test_text_and_title_are_masked(importer, live, db, fingerprints):
    write_fingerprints(fingerprints, {"demo/API_TOKEN": "made-up-Value-1234"})
    put(live, "c", chat(msg("user", "use made-up-Value-1234", 0)), title="About made-up-Value-1234")
    importer()
    assert rows(db) == [("user", "use [secret: demo/API_TOKEN]")]
    assert db.execute("SELECT title FROM conversation").fetchone() == ("About [secret: demo/API_TOKEN]",)


def test_without_fingerprints_nothing_is_stored(importer, live, db, fingerprints):
    put(live, "c", chat(msg("user", "q", 0)))
    fingerprints.unlink()
    with pytest.raises(mask.Unavailable):
        importer()
    assert count(db, "conversation") == 0


def test_a_broken_chat_is_reported_and_the_rest_are_stored(importer, live, db):
    put(live, "a", "not json")
    put(live, "b", chat(msg("user", "fine", 0)))
    assert importer() == 1
    assert rows(db) == [("user", "fine")]


def test_a_title_changed_in_the_archive_stays(importer, live, db):
    put(live, "c", chat(msg("user", "q", 0)))
    importer()
    db.execute("UPDATE conversation SET title = 'Mine'")
    importer()
    assert db.execute("SELECT title FROM conversation").fetchone() == ("Mine",)


def test_large_chats_need_no_temporary_file(importer, live, db):
    """SQLite sorts large rows through a file, and the container has nowhere to write one."""
    for n in range(4):
        put(live, f"c{n}", {**chat(msg("user", "q", 0)), "files": "x" * 5_000_000})
    assert importer() == 0
    assert count(db, "conversation") == 4


def test_the_snapshot_holds_no_sign_in_data(live, tmp_path):
    put(live, "c", chat(msg("user", "q", 0)))
    copy = tmp_path / "copy.db"
    snapshot(live[0], copy)
    with sqlite3.connect(copy) as conn:
        assert {r[0] for r in conn.execute("SELECT name FROM sqlite_master")} == {"user", "chat"}
        assert [r[1] for r in conn.execute("PRAGMA table_info(user)")] == ["id"]


def test_a_chats_own_tags_are_read(importer, live, db, monkeypatch, caplog, tmp_path):
    monkeypatch.setenv("TAGGING_SINCE", "2020-01-01")
    for name, meta in [("a", {"tags": ["cooking", "Archive"]}), ("s", {"tags": ["skip"]}),
                       ("both", {"tags": ["skip", "archive"]}), ("other", {"tags": ["cooking"]}),
                       ("none", {}), ("null", None)]:
        put(live, name, chat(msg("user", "hi", 0)), meta=json.dumps(meta))
    put(live, "broken", chat(msg("user", "hi", 0)), meta="{")
    put(live, "typed", chat(msg("user", "hi #archive", 0)), meta='{"tags": ["skip"]}')
    assert importer() == 0
    assert dict(db.execute("SELECT source_id, verdict FROM waiting.verdict")) == {
        "a": "archive", "s": "left out", "both": "archive", "typed": "archive"}
    caplog.set_level("INFO")
    open_webui.count(tmp_path / "copy.db", ME)
    assert "8 chats, nothing stored; 5 have tags; marked by hand: 3 to archive, 1 to leave out" in caplog.text
