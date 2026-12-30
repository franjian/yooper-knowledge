"""Made-up chats in the shape of ChatGPT's data export of 2025."""
import io
import json
import zipfile
from datetime import UTC, datetime

import psycopg
import pytest
from conftest import INGEST, write_fingerprints
from test_receiver import count, rows

from archive import exports, mask
from archive.export_types import Unreadable

T0 = 1_700_000_000


def msg(role, *parts, at=0, kind="text", **more):
    metadata = more.pop("metadata", {})
    return {"author": {"role": role, "name": more.pop("name", None)}, "create_time": None if at is None else T0 + at,
            "content": {"content_type": kind, "parts": list(parts)}, "recipient": "all", "channel": None,
            "metadata": metadata, **more}


def chat(chat_id, *found, title="A title", **more):
    """One branch, below the empty root that every chat has."""
    mapping = {"root": {"id": "root", "message": None, "parent": None, "children": []}}
    parent = "root"
    for n, m in enumerate(found):
        mapping[str(n)] = {"id": str(n), "message": m, "parent": parent, "children": []}
        parent = str(n)
    return {"conversation_id": chat_id, "title": title, "create_time": T0, "mapping": mapping, "current_node": parent,
            **more}


@pytest.fixture
def export(tmp_path):
    def write(*chats, files=None):
        path = tmp_path / "export.zip"
        files = files or {"conversations.json": json.dumps(chats), "chat.html": "<html>"}
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            for name, body in files.items():
                z.writestr(name, body)
        return path

    return write


@pytest.fixture
def load(db, export):
    def go(*chats, files=None):
        with psycopg.connect(INGEST, autocommit=True) as conn:
            return exports.run(export(*chats, files=files), conn)

    return go


def test_second_run_adds_nothing_and_dates_are_the_original_ones(load, db):
    one = chat("c1", msg("user", "yes", at=1), msg("assistant", "sure?", at=2, metadata={"model_slug": "gpt-4o"}),
               msg("user", "yes", at=3))
    first = load(one, chat("c2", msg("user", "yes", at=5)))
    assert (first.found, first.new, first.messages, first.failed) == (2, 2, 4, 0)
    second = load(one, chat("c2", msg("user", "yes", at=5)))
    assert (second.found, second.new, second.messages) == (2, 0, 0)
    assert (count(db, "conversation"), count(db, "message")) == (2, 4)
    assert db.execute("SELECT engine, source, model, title, started_at, last_at FROM conversation"
                      " WHERE source_id = 'c1'").fetchone() == (
        "chatgpt", "chatgpt", "gpt-4o", "A title",
        datetime.fromtimestamp(T0, UTC), datetime.fromtimestamp(T0 + 3, UTC))


def test_a_newer_export_adds_only_the_new_turns(load, db):
    turns = [msg("user", "q", at=1), msg("assistant", "a", at=2)]
    load(chat("c", *turns))
    again = load(chat("c", *turns, msg("user", "more", at=3)))
    assert (again.new, again.messages) == (0, 1)


def test_only_the_branch_on_the_screen_is_kept(load, db):
    c = chat("c", msg("user", "asked", at=1), msg("assistant", "shown", at=9))
    c["mapping"]["old"] = {"id": "old", "message": msg("assistant", "replaced", at=2), "parent": "0", "children": []}
    load(c)
    assert rows(db) == [("user", "asked"), ("assistant", "shown")]


def test_reading_order_survives_times_that_go_back_or_are_missing(load, db):
    load(chat("c", msg("user", "one", at=5), msg("assistant", "two", at=3), msg("user", "three", at=None),
              msg("assistant", "four", at=8)))
    texts = [r[0] for r in db.execute("SELECT text FROM message ORDER BY created_at, id")]
    assert texts == ["one", "two", "three", "four"]


def test_what_chatgpt_does_not_show_is_left_out(load, db):
    load(chat(
        "c",
        msg("system", "hidden"),
        msg("user", kind="user_editable_context", user_profile="hidden"),
        msg("user", "hidden", metadata={"is_visually_hidden_from_conversation": True}),
        msg("user", "q", at=1),
        msg("assistant", kind="thoughts", thoughts=[{"content": "hidden"}]),
        msg("assistant", "hidden", channel="commentary"),
        msg("assistant", "hidden", recipient="web"),
        msg("assistant", kind="code", text="hidden", recipient="python"),
        msg("tool", "hidden", name="web"),
        msg("assistant", "a", at=2, channel="final")))
    assert rows(db) == [("user", "q"), ("assistant", "a")]


def test_pictures_files_and_speech(load, db):
    def image(pointer):
        return {"content_type": "image_asset_pointer", "asset_pointer": pointer}

    load(chat(
        "c",
        msg("user", image("file-service://file-1"), "look", at=1, kind="multimodal_text", metadata={"attachments": [
            {"id": "file-1", "name": "cat.png"}, {"id": "file-2", "name": "plan.pdf"}]}),
        msg("tool", image("sediment://file_3"), "tool text", at=2, kind="multimodal_text", name="dalle.text2im"),
        msg("user", {"content_type": "audio_transcription", "text": "spoken", "direction": "in"},
            {"content_type": "audio_asset_pointer", "asset_pointer": "x"}, at=3, kind="multimodal_text")))
    assert rows(db) == [("user", "look\n[image: cat.png]\n[file: plan.pdf]"), ("assistant", "[image]"),
                        ("user", "spoken")]


def test_source_marks_become_links_or_go(load, db):
    mark = "\ue200cite\ue202turn0search1\ue201"
    text = f"\ue203Bees\ue204 dance{mark}. Really【4†source】【5†lines】. {mark}End【note】"
    load(chat("c", msg("assistant", text, at=1,
                       metadata={"content_references": [
                           {"matched_text": mark, "alt": " ([bees.example](https://bees.example))"},
                           {"matched_text": "【4†source】", "alt": None, "url": "https://b.example", "title": "B"},
                           {"matched_text": "Bees", "alt": "never used"}]})))
    assert rows(db) == [("assistant", "Bees dance ([bees.example](https://bees.example)). "
                                      "Really ([B](https://b.example)). End【note】")]


def test_text_and_title_are_masked(load, db, fingerprints):
    write_fingerprints(fingerprints, {"demo/API_TOKEN": "made-up-Value-1234"})
    load(chat("c", msg("user", "use made-up-Value-1234"), title="About made-up-Value-1234"))
    assert rows(db) == [("user", "use [secret: demo/API_TOKEN]")]
    assert db.execute("SELECT title FROM conversation").fetchone() == ("About [secret: demo/API_TOKEN]",)


def test_without_fingerprints_nothing_is_stored(load, db, fingerprints):
    fingerprints.unlink()
    with pytest.raises(mask.Unavailable):
        load(chat("c", msg("user", "q")))
    assert count(db, "conversation") == 0


def test_a_broken_chat_is_reported_without_its_text_and_the_rest_are_stored(load, db, caplog):
    loop = chat("loop", msg("user", "private words"))
    loop["mapping"]["root"]["parent"] = "0"
    result = load({"title": "private words"}, loop, chat("empty"), chat("ok", msg("user", "fine")))
    assert (result.found, result.new, result.empty, result.failed) == (4, 1, 1, 2)
    assert rows(db) == [("user", "fine")]
    assert "private words" not in caplog.text


def test_an_export_in_numbered_files(load, db):
    result = load(files={
        "x/conversations-000.json": json.dumps([chat("a", msg("user", "1"))]),
        "x/conversations-001.json": json.dumps([chat("b", msg("user", "2"))]),
        "x/user.json": "{}", "x/shared_conversations.json": "[{}]"})
    assert (result.found, result.new) == (2, 2)


@pytest.mark.parametrize("names", [["readme.txt"], ["conversations.json", "users.json"], ["../conversations.json"]])
def test_an_unknown_zip_is_refused(load, names):
    with pytest.raises(Unreadable):
        load(files=dict.fromkeys(names, "[]"))


def test_a_file_over_the_limit_is_refused(load, monkeypatch):
    monkeypatch.setattr(exports, "MAX_BYTES", 10)
    with pytest.raises(Unreadable):
        load(chat("c", msg("user", "q")))


def test_counting_stores_nothing(db, export):
    result = exports.run(export(chat("c", msg("user", "q", at=1))), None)
    assert (result.engine, result.found, result.messages) == ("chatgpt", 1, 1)
    assert count(db, "conversation") == 0


@pytest.mark.parametrize("read", [1, 7, 1 << 20])
def test_a_list_is_read_in_pieces(monkeypatch, read):
    monkeypatch.setattr(exports, "READ", read)
    data = [{"a": "é]},[" * 9}, {}, {"b": [1, {"c": "\\\""}]}]
    for text in (json.dumps(data), json.dumps(data, indent=2, ensure_ascii=False)):
        assert list(exports.items(io.BytesIO(text.encode()))) == data
    assert list(exports.items(io.BytesIO(b" [ ] "))) == []


@pytest.mark.parametrize("text", ["", "{}", "[", '[{"a": 1}', '[{"a": 1} {"a": 1}]', '[{"a": 1},]', "[1]", '[{"a": '])
def test_a_damaged_list_is_an_error(text):
    with pytest.raises(Unreadable):
        list(exports.items(io.BytesIO(text.encode())))
