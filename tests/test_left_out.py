"""The list of chats that were left out, and bringing one back. Made-up chats, through the service's real login."""
from datetime import timedelta

import psycopg
import pytest
from conftest import OWNER, write_fingerprints
from test_handover import page  # noqa: F401  (fixture)
from test_waiting import NOW, counts, decide, put, started  # noqa: F401  (fixture)


def left(page):  # noqa: F811
    reply = page.get("/left-out")
    assert reply.status_code == 200
    return reply.json()["chats"]


def put_out(db, source_id="c1", days=10, **more):
    put("hi", "hello", source_id=source_id, at=NOW - timedelta(days=days), **more)
    decide(db, "left out", source_id=source_id, tags=("Tax", "Spam"), **({"engine": more["engine"]} if more else {}))


def test_the_list(db, started, page):  # noqa: F811
    put_out(db)
    put_out(db, "newer", days=3, engine="litellm")
    put("not judged", source_id="c3", at=NOW)
    newer, older = left(page)
    assert (newer["engine"], newer["days_left"]) == ("litellm", 88)
    assert (older["title"], older["tags"], older["days_left"]) == ("A title", ["Tax", "Spam"], 81)
    assert older["set_by"] == "model"
    assert "hello" not in str(newer) + str(older)


def test_a_title_that_may_hold_a_secret_is_withheld(db, started, page, fingerprints):  # noqa: F811
    put_out(db)
    write_fingerprints(fingerprints, {"demo/LATER": "tangerine-lamp-post"})
    db.execute("UPDATE waiting.conversation SET title = 'my tangerine-lamp-post'")
    assert left(page)[0]["title"] is None
    db.execute("UPDATE waiting.conversation SET title = 'my password is hunter2!'")
    assert left(page)[0]["title"] is None


def test_bringing_one_back(db, started, page):  # noqa: F811
    put_out(db)
    put_out(db, "other")
    chat, = (c["id"] for c in left(page) if c["id"] == db.execute(
        "SELECT id FROM waiting.conversation WHERE source_id = 'c1'").fetchone()[0])
    reply = page.post(f"/left-out/{chat}/archive")
    assert reply.status_code == 200
    assert db.execute("SELECT id FROM conversation").fetchall() == [(reply.json()["archived"],)]
    assert counts(db) == (1, 2, 1, 2)
    assert len(left(page)) == 1
    assert db.execute("SELECT set_by, verdict, tags FROM waiting.verdict WHERE source_id = 'c1'").fetchone() == (
        "hand", "archive", ["Tax", "Spam"])
    assert page.post(f"/left-out/{chat}/archive").status_code == 409
    assert counts(db) == (1, 2, 1, 2)


def test_only_a_left_out_chat_comes_back(db, started, page):  # noqa: F811
    put("hi", at=NOW)
    chat, = db.execute("SELECT id FROM waiting.conversation").fetchone()
    assert page.post(f"/left-out/{chat}/archive").status_code == 409
    assert page.post("/left-out/999999/archive").status_code == 409
    assert counts(db) == (0, 0, 1, 1)


def test_nobody_without_the_token(db, page):  # noqa: F811
    for reply in (page.get("/left-out", headers={"Authorization": "x"}),
                  page.post("/left-out/1/archive", headers={"Authorization": "x"})):
        assert reply.status_code == 401


def test_the_service_cannot_read_or_delete_what_waits(db, started):  # noqa: F811
    put_out(db)
    with psycopg.connect(OWNER.replace("//archive_owner:test@", "//archive_app:test@"), autocommit=True) as conn:
        for statement in ("SELECT text FROM waiting.message", "DELETE FROM waiting.conversation",
                          "DELETE FROM waiting.verdict", "UPDATE waiting.verdict SET verdict = 'archive'",
                          "SELECT waiting.clean_up()", "SELECT waiting.land('open-webui', 'c1')"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(statement)
