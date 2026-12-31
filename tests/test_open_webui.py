"""Made-up chats in the shapes Open WebUI 0.13 and 0.14 store them."""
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


def upgrade(live):
    """Move the messages and tags of the stored chats the way the upgrade to 0.14 does."""
    conn = live[1]
    conn.execute("""CREATE TABLE IF NOT EXISTS chat_message (id TEXT PRIMARY KEY, chat_id TEXT, user_id TEXT, role TEXT,
                    parent_id TEXT, content JSON, output JSON, model_id TEXT, files JSON, done BOOLEAN, usage JSON,
                    created_at BIGINT, data JSON)""")
    conn.execute("CREATE TABLE IF NOT EXISTS resource_tag (id TEXT, resource_type TEXT, resource_id TEXT, tag_id TEXT)")
    for i, raw, meta in conn.execute("SELECT id, chat, meta FROM chat").fetchall():
        body = json.loads(raw)
        # The rows come in any order.
        for key, m in reversed(body.pop("history", {}).get("messages", {}).items()):
            conn.execute("INSERT INTO chat_message VALUES (?, ?, 'u', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (
                f"{i}-{key}", i, m["role"], str(int(key) - 1) if int(key) else None,
                json.dumps(m["content"]), json.dumps(m.get("output")), m.get("model"),
                json.dumps(m.get("files")), m.get("done"), json.dumps(m.get("usage")), int(m["timestamp"]),
                json.dumps({"childrenIds": []})))
        for tag in json.loads(meta).pop("tags", []):
            conn.execute("INSERT INTO resource_tag VALUES (?, 'chat', ?, ?)", (f"{i}{tag}", i, tag))
        conn.execute("UPDATE chat SET chat = ?, meta = '{}' WHERE id = ?", (json.dumps(body), i))


THINKING = '<details type="reasoning" done="true">\n<summary>x</summary>\nhidden\n</details>\n'


def test_after_the_upgrade_to_014_nothing_is_stored_twice_and_new_chats_arrive(importer, live, db):
    put(live, "c1", chat(msg("user", "yes", 0), msg("assistant", f"{THINKING}sure? ", 1,
                                                      usage={"completion_tokens": 7}),
                         msg("user", "yes", 1), msg("assistant", "ok", 1)))
    put(live, "c2", chat(msg("user", "look", 0, files=[{"type": "file", "name": "plan.pdf"}])))
    importer()
    everything = "SELECT id, conversation_id, role, text, model, tokens, created_at FROM message ORDER BY id"
    before = db.execute(everything).fetchall()
    upgrade(live)
    for _ in range(2):
        assert importer() == 0
        assert db.execute(everything).fetchall() == before
    put(live, "c3", chat(msg("user", "new one", 9), msg("assistant", f"{THINKING}fine", 9, usage={"output_tokens": 3},
                                                      output=[{"type": "function_call_output", "output": "hidden"}])))
    upgrade(live)
    importer()
    assert rows(db)[-2:] == [("user", "new one"), ("assistant", "fine")]
    assert db.execute("SELECT tokens, model FROM message WHERE text = 'fine'").fetchone() == (3, "some-model")
    assert count(db, "message") == len(before) + 2


def test_in_014_half_an_answer_waits_and_other_forms_overrule_the_columns(importer, live, db):
    put(live, "c", chat(msg("user", "q", 0), msg("assistant", "half", 1)))
    upgrade(live)
    now = datetime.now(UTC).timestamp()
    live[1].execute("UPDATE chat_message SET done = NULL, created_at = ? WHERE role = 'assistant'", (int(now),))
    live[1].execute("UPDATE chat_message SET created_at = 0, data = ? WHERE role = 'user'",
                    (json.dumps({"timestamp": T0}),))
    importer()
    assert rows(db) == [("user", "q")]
    assert db.execute("SELECT created_at FROM message").fetchone()[0] == datetime.fromtimestamp(T0, UTC)


def test_in_014_other_accounts_stay_out(importer, live, db):
    put(live, "mine", chat(msg("user", "my question", 0)))
    put(live, "theirs", chat(msg("user", "their question", 0)), user=OTHER)
    upgrade(live)
    importer()
    assert rows(db) == [("user", "my question")]


def test_in_014_tags_come_from_their_own_table(importer, live, tmp_path):
    put(live, "c", chat(msg("user", "q", 0)), meta='{"tags": ["skip", "home"]}')
    upgrade(live)
    live[1].execute("INSERT INTO resource_tag VALUES ('x', 'note', 'c', 'other')")
    importer()
    (found,), _, _ = open_webui._chats(tmp_path / "copy.db", ME)
    assert sorted(open_webui._tags(found[3])) == ["home", "skip"]


def test_the_snapshot_leaves_out_tool_output(importer, live, tmp_path):
    put(live, "c", chat(msg("user", "q", 0), msg("assistant", "a", 1, output=[{"output": "hidden-tool-output"}])))
    upgrade(live)
    importer()
    assert b"hidden-tool-output" not in (tmp_path / "copy.db").read_bytes()


def test_a_sudden_loss_of_text_is_an_error(importer, live, db, caplog):
    for i in range(3):
        put(live, f"c{i}", chat(msg("user", "hello", 0)))
    assert importer() == 0
    put(live, "c0", {})
    assert importer() == 0  # one emptied chat is not most of them
    put(live, "c1", {})
    assert importer() == 1
    assert "2 of 3 chats have no text" in caplog.text
    assert count(db, "message") == 3


def test_a_new_account_with_empty_chats_is_no_error(importer, live):
    put(live, "c", {})
    assert importer() == 0
