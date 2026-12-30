"""Made-up chats only, through the real login of the approval page's service."""
import importlib

import psycopg
import pytest
from conftest import INGEST, OWNER, write_fingerprints
from fastapi.testclient import TestClient
from test_review import PLAIN, T0, add, check, model, published, verdict  # noqa: F401  (model is a fixture)

from archive.store import Message, save

TOKEN = {"Authorization": "Bearer made-up-token-for-tests"}


@pytest.fixture
def page(db, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", OWNER.replace("//archive_owner:test@", "//archive_app:test@"))
    from archive.handover import app

    return TestClient(app, headers=TOKEN)


def listed(page):
    reply = page.get("/chats")
    assert reply.status_code == 200
    return {c["id"]: c for c in reply.json()["chats"]}, reply.json()["waiting"]


def approve(page, chat, digest, **more):
    return page.post(f"/chats/{chat}/approve", json={"digest": digest, **more})


def test_a_ready_chat_is_handed_over_and_approved(db, model, page):  # noqa: F811
    chat = add(PLAIN)
    check(model)
    found = listed(page)[0][chat]
    assert found["messages"] == [{"role": "user", "text": PLAIN[0]}, {"role": "assistant", "text": PLAIN[1]}]
    assert (found["title"], found["state"], found["reasons"], found["decision"]) == ("A title", "ready", [], None)
    assert published(db) == []
    assert approve(page, chat, found["digest"]).status_code == 200
    assert published(db) == PLAIN
    assert listed(page)[0][chat]["decision"] == "approved"


def test_a_held_chat_shows_why_and_needs_the_override(db, model, page):  # noqa: F811
    chat = add(["the Initech rollout"])
    check(model)
    found = listed(page)[0][chat]
    assert found["reasons"] == ["work: a name on the private list"]
    refused = approve(page, chat, found["digest"])
    assert (refused.status_code, refused.json()["detail"]) == (409, f"chat {chat} is held back")
    assert published(db) == []
    assert approve(page, chat, found["digest"], override=True).status_code == 200
    assert published(db) == ["the Initech rollout"]


def test_a_secret_chat_is_not_handed_over(db, model, page):  # noqa: F811
    chat = add(["my password is hunter2!"])
    check(model)
    assert listed(page) == ({}, [])
    digest = verdict_digest(db, chat)
    assert approve(page, chat, digest, override=True).status_code == 409
    assert published(db) == []


def test_a_password_that_joined_the_vault_after_the_check_is_caught(db, model, page, fingerprints):  # noqa: F811
    chat = add(["my new thing is tangerine-lamp-post"])
    check(model)
    digest = listed(page)[0][chat]["digest"]
    write_fingerprints(fingerprints, {"demo/LATER": "tangerine-lamp-post"})
    assert listed(page) == ({}, [])
    assert approve(page, chat, digest, override=True).status_code == 409
    assert published(db) == []


def test_a_secret_in_a_hidden_message_keeps_the_chat_out(db, model, page):  # noqa: F811
    messages = [Message("system", "Be nice.", T0), Message("user", "Hi", T0)]
    with psycopg.connect(INGEST, autocommit=True) as conn:
        chat = save(conn, engine="open-webui", source_id="s", source="", model=None, started_at=T0, last_at=T0,
                    messages=messages)[0]
    check(model)
    assert listed(page)[0][chat]["messages"] == [{"role": "user", "text": "Hi"}]
    db.execute("UPDATE message SET text = 'password: Tr0ub4dor' WHERE role = 'system'")
    assert listed(page) == ({}, [])


def test_a_changed_chat_waits_for_the_filter(db, model, page):  # noqa: F811
    chat = add(PLAIN)
    check(model)
    digest = listed(page)[0][chat]["digest"]
    approve(page, chat, digest)
    add([*PLAIN, "And peppers?"])
    assert listed(page) == ({}, [chat])
    refused = approve(page, chat, digest)
    assert refused.status_code == 409 and "changed" in refused.json()["detail"]
    check(model)
    assert "changed" in approve(page, chat, digest).json()["detail"]  # the old version was read, not this one
    assert published(db) == []
    assert listed(page)[0][chat]["decision"] is None


def test_unchecked_other_and_never_published_chats_are_not_handed_over(db, model, page):  # noqa: F811
    add(PLAIN, engine="litellm")
    chat = add(PLAIN)
    assert listed(page) == ({}, [])
    check(model)
    assert list(listed(page)[0]) == [chat]
    db.execute("INSERT INTO never_publish VALUES ('open-webui', 'c1')")
    assert listed(page) == ({}, [])


def search(page, words, **more):
    reply = page.post("/search", json={"words": words, **more})
    assert reply.status_code == 200
    return reply.json()["chats"]


def test_search_finds_other_forms_of_a_word_and_the_title(db, model, page):  # noqa: F811
    chat = add(["When should I plant tomatoes?", "After the last frost."])
    other = add(["Do cats dream?", "Yes."], source_id="c2")
    check(model)
    assert search(page, "planting tomato") == [chat]
    assert search(page, "dreams") == [other]
    assert search(page, "title") == [other, chat] or search(page, "title") == [chat, other]
    assert search(page, "tomato or cat") and set(search(page, "tomato or cat")) == {chat, other}
    assert search(page, '"last frost" -cats') == [chat]
    assert search(page, "zebra") == search(page, "the") == search(page, "' ; --") == []


def test_search_filters(db, model, page):  # noqa: F811
    chat = add(["When should I plant tomatoes?", "After the last frost."])
    check(model)
    year = T0.year
    assert search(page, "frost", questions=True) == search(page, "title", questions=True) == []
    assert search(page, "tomatoes", questions=True, engine="open-webui", year=year) == [chat]
    assert search(page, "tomatoes", engine="chatgpt") == search(page, "tomatoes", year=year - 1) == []
    assert page.post("/search", json={"words": "x"}).json()["engines"] == ["open-webui"]
    assert page.post("/search", json={"words": ""}).status_code == 422


def test_search_never_names_a_chat_that_is_not_handed_over(db, model, page):  # noqa: F811
    add(["my password is hunter2!"])
    add(["my tomatoes, unchecked"], engine="litellm")
    check(model)
    assert search(page, "password") == search(page, "tomatoes") == []
    chat = add(PLAIN, source_id="c2")
    check(model)
    word = PLAIN[0].split()[-1].strip("?.")
    assert search(page, word) == [chat]
    db.execute("INSERT INTO never_publish VALUES ('open-webui', 'c2')")
    assert search(page, word) == []


def test_search_does_not_look_in_hidden_messages(db, model, page):  # noqa: F811
    with psycopg.connect(INGEST, autocommit=True) as conn:
        save(conn, engine="open-webui", source_id="s", source="", model=None, started_at=T0, last_at=T0,
             messages=[Message("system", "Be a pirate.", T0), Message("user", "Hi", T0)])
    check(model)
    assert search(page, "pirate") == []


def test_withdraw(db, model, page):  # noqa: F811
    chat = add(PLAIN)
    check(model)
    approve(page, chat, listed(page)[0][chat]["digest"])
    assert page.post(f"/chats/{chat}/withdraw").status_code == 200
    assert published(db) == []
    assert listed(page)[0][chat]["decision"] == "private"


@pytest.mark.parametrize("header", [{}, {"Authorization": "Bearer wrong"},
                                    {"Authorization": "made-up-token-for-tests"}])
def test_nothing_without_the_token(db, model, page, header):  # noqa: F811
    chat = add(PLAIN)
    check(model)
    stranger = TestClient(page.app, headers=header)
    assert stranger.get("/chats").status_code == 401
    assert stranger.post("/search", json={"words": "x"}).status_code == 401
    assert approve(stranger, chat, verdict_digest(db, chat)).status_code == 401
    assert stranger.post(f"/chats/{chat}/withdraw").status_code == 401
    assert published(db) == []


def test_without_fingerprints_nothing_is_handed_over(db, model, page, fingerprints):  # noqa: F811
    chat = add(PLAIN)
    check(model)
    digest = verdict_digest(db, chat)
    assert page.get("/healthz").status_code == 200
    fingerprints.unlink()
    assert page.get("/chats").status_code == 503
    assert approve(page, chat, digest).status_code == 503
    assert page.get("/healthz").status_code == 503
    assert published(db) == []


def test_a_nonsense_digest_is_refused(db, model, page):  # noqa: F811
    chat = add(PLAIN)
    check(model)
    assert approve(page, chat, "x").status_code == 422
    assert approve(page, chat, "0" * 64).status_code == 409


def test_it_does_not_start_without_a_token(monkeypatch):
    import archive.handover

    monkeypatch.setenv("HANDOVER_TOKEN", "")
    with pytest.raises(SystemExit):
        importlib.reload(archive.handover)
    monkeypatch.undo()
    importlib.reload(archive.handover)


def verdict_digest(db, chat):
    return db.execute("SELECT digest FROM review WHERE conversation_id = %s", (chat,)).fetchone()[0].hex()
