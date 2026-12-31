"""Made-up chats and a stand-in model: these tests cover the rules around the model, not its judgement."""
import io
import json
from datetime import timedelta

import psycopg
import pytest
from conftest import OWNER
from test_review import FILTER, model  # noqa: F401  (fixture)
from test_waiting import NOW, TAGGER, counts, decide, started  # noqa: F401  (fixture)
from test_waiting import put as put_at

from archive import tag
from archive.review import CHUNK, Model, ModelError

TAGS = tag.tag_list("Stars = archive = about stars | Birds = archive = about birds | Tax = leave = about tax "
                    "| Spam = leave = about spam")


def job(model, everything=False, callers="", tags=TAGS):  # noqa: F811
    with psycopg.connect(TAGGER, autocommit=True) as conn:
        return tag.run(conn, tags, callers, model, everything)


def verdict(db, source_id="c1"):
    row = db.execute("SELECT tags, set_by, verdict FROM waiting.verdict WHERE source_id = %s", (source_id,)).fetchone()
    return row and (set(row[0]), *row[1:])


def put(*texts, source_id="c1", days=1):
    return put_at(*texts, source_id=source_id, at=NOW - timedelta(days=days))


ARCHIVED, WAITS = (1, 2, 0, 0), (0, 0, 1, 2)


@pytest.mark.parametrize("answers, tags, outcome", [
    ({"about stars": 0.9}, {"Stars"}, "archive"),
    ({"about stars": 0.9, "about birds": 0.6}, {"Stars", "Birds"}, "archive"),
    ({"about tax": 0.9}, {"Tax"}, "left out"),
    ({"about tax": 0.9, "about spam": 0.9}, {"Tax", "Spam"}, "left out"),
    ({"about stars": 0.9, "about tax": 0.9}, {"Stars", "Tax"}, "archive"),  # one archive tag is enough
    ({}, set(), "archive"),  # nothing fits
    ({"about tax": 0.9, "about birds": 0.2}, {"Tax"}, "archive"),  # unsure about an archive tag
    ({"about tax": 0.9, "about birds": 0.999}, {"Tax"}, "archive"),  # neither yes nor no
    ({"about tax": 0.9, "about spam": 0.2}, {"Tax"}, "left out"),  # unsure about a leave-out tag
    ({"about spam": 0.999}, set(), "archive"),
])
def test_the_verdict(db, started, model, answers, tags, outcome):  # noqa: F811
    put("hi", "hello")
    model.answers.update(answers)
    assert job(model) == 0
    assert verdict(db) == (tags, "model", outcome)
    assert counts(db) == (ARCHIVED if outcome == "archive" else WAITS)
    assert len(model.asked) == len(TAGS)


def test_a_sentence_that_leans_to_yes_or_no_counts(monkeypatch):
    def reply(yes, no):
        top = [{"token": " The", "logprob": -0.1}, {"token": " Yes", "logprob": yes}, {"token": " No", "logprob": no}]
        body = json.dumps({"choices": [{"logprobs": {"content": [{"top_logprobs": top}]}}]}).encode()
        monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: io.BytesIO(body))
        return Model("http://model")

    assert tag.fits(reply(-3, -9), TAGS[0], "hi") > 0.99
    assert tag.fits(reply(-9, -3), TAGS[0], "hi") < 0.01
    with pytest.raises(ModelError):
        tag.fits(reply(-19, -19), TAGS[0], "hi")
    with pytest.raises(ModelError):  # the publish filter still wants a clear answer
        reply(-3, -9).probability("Is it?", "hi")


def test_nothing_waits_nothing_is_asked(db, model):  # noqa: F811
    put("hi", "hello")
    assert job(model, tags=[]) == 0
    assert (counts(db), model.asked) == (ARCHIVED, [])


def test_the_model_is_away(db, started, model):  # noqa: F811
    put("hi", "hello")
    put("my own", "hello", source_id="c0")
    decide(db, "archive", source_id="c0", set_by="hand")
    model.answers["about birds"] = "broken"
    assert job(model) == 1
    assert verdict(db) is None
    assert counts(db) == (1, 2, 1, 2)  # what needs no model still goes
    model.answers.clear()
    assert job(model) == 0
    assert counts(db) == (2, 4, 0, 0)


def test_no_answer_at_all(db, started):  # noqa: F811
    put("hi", "hello")
    assert job(Model("http://127.0.0.1:9", timeout=1)) == 1
    assert counts(db) == WAITS


@pytest.mark.parametrize("typed, outcome", [("#archive", "archive"), ("#skip", "left out")])
def test_a_mark_by_hand_beats_the_model(db, started, model, typed, outcome):  # noqa: F811
    put(f"hi {typed}", "hello")
    model.answers.update({"about stars": 0.9} if outcome == "left out" else {"about tax": 0.9})
    job(model, everything=True)
    assert model.asked == []
    assert verdict(db)[1:] == ("hand", outcome)
    assert counts(db) == (ARCHIVED if outcome == "archive" else WAITS)


def test_the_job_cannot_overwrite_a_mark_by_hand(db, started):  # noqa: F811
    put("hi #skip", "hello")
    with psycopg.connect(TAGGER, autocommit=True) as conn:
        assert conn.execute("UPDATE waiting.verdict SET verdict = 'archive', set_by = 'model'").rowcount == 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("INSERT INTO waiting.verdict (engine, source_id, set_by, verdict, last_at)"
                         " VALUES ('e', 's', 'hand', 'archive', now())")
        for table in ("message", "conversation"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(f"SELECT * FROM public.{table}")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(f"DELETE FROM waiting.{table}")


def test_a_mark_set_while_the_model_was_thinking_stays(db, started, model, monkeypatch):  # noqa: F811
    put("hi", "hello")
    model.answers["about stars"] = 0.9
    real = tag.by_model

    def slow(*values):
        found = real(*values)
        decide(db, "left out", set_by="hand")
        return found

    monkeypatch.setattr(tag, "by_model", slow)
    assert job(model) == 0
    assert verdict(db) == (set(), "hand", "left out")
    assert counts(db) == WAITS


def test_a_callers_fixed_tags_beat_the_model(db, started, model):  # noqa: F811
    model.answers["about stars"] = 0.9
    put("hi", "hello")  # its source is open-webui
    job(model, callers="open-*=Tax+Spam")
    assert (verdict(db), model.asked) == (({"Tax", "Spam"}, "caller", "left out"), [])
    job(model, everything=True, callers="open-*=Tax+Birds")
    assert counts(db) == ARCHIVED
    put("hi", "hello", source_id="c2")
    with pytest.raises(SystemExit):
        job(model, callers="open-*=Unheard")


def test_a_left_out_chat_with_new_messages_is_judged_again(db, started, model):  # noqa: F811
    model.answers["about tax"] = 0.9
    put("hi", "hello")
    job(model)
    model.asked.clear()
    job(model)
    assert model.asked == []
    model.answers["about stars"] = 0.9
    put("hi", "hello", "and the stars?")
    job(model)
    assert counts(db) == (1, 3, 0, 0)


def test_a_changed_list_is_applied_to_what_waits(db, started, model):  # noqa: F811
    model.answers["about tax"] = 0.9
    put("hi", "hello")
    job(model)
    changed = tag.tag_list("Tax = archive = about tax")
    job(model, tags=changed)
    assert counts(db) == WAITS
    job(model, everything=True, tags=changed)
    assert counts(db) == ARCHIVED


def test_old_left_out_text_is_deleted(db, started, model):  # noqa: F811
    model.answers["about tax"] = 0.9
    put("hi", "hello", days=100)
    put("hi", "hello", source_id="new", days=10)
    job(model)
    assert db.execute("SELECT source_id FROM waiting.conversation").fetchall() == [("new",)]
    assert verdict(db)[2] == "left out"


def test_a_trial_stores_nothing(db, model):  # noqa: F811
    model.answers.update({"about stars": 0.9, "about birds": 0.2})
    put("hi", "hello")
    put("hi #skip", "hello", source_id="c2")
    before = db.execute("SELECT md5(string_agg(m::text, '' ORDER BY id)) FROM message m").fetchone()
    with psycopg.connect(FILTER, autocommit=True) as conn:
        first, second = tag.trial(conn, TAGS, "", model)
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute("UPDATE review SET state = 'held'")
    assert (first["tags"], first["unsure"], first["verdict"]) == (("Stars",), ("Birds",), "archive")
    assert (second["set_by"], second["verdict"]) == ("hand", "left out")
    assert db.execute("SELECT md5(string_agg(m::text, '' ORDER BY id)) FROM message m").fetchone() == before
    assert db.execute("SELECT count(*) FROM waiting.verdict").fetchone() == (0,)
    assert "A title" not in json.dumps([first, second])


def test_main(db, started, model, monkeypatch, capsys):  # noqa: F811
    put("hi", "hello")
    for name, value in {"DATABASE_URL": TAGGER, "TRIAL_DATABASE_URL": FILTER,
                        "TAG_LIST": "Stars = archive = about stars",
                        "LOCAL_MODEL_URL": model.url.removesuffix("/v1/chat/completions")}.items():
        monkeypatch.setenv(name, value)
    assert tag.main([]) == 0
    assert counts(db) == ARCHIVED
    assert tag.main(["--trial"]) == 0
    assert json.loads(capsys.readouterr().out)["verdict"] == "archive"
    with pytest.raises(SystemExit):
        tag.main(["--tria"])
    monkeypatch.setenv("TAG_LIST", "")
    with pytest.raises(SystemExit):
        tag.main(["--trial"])
    monkeypatch.setenv("DATABASE_URL", OWNER.replace(":test@", ":wrong@"))
    assert tag.main([]) == 1


@pytest.mark.parametrize("setting", ["Stars", "Stars = archive", "Stars = maybe = x", " = leave = x",
                                     "A = leave = x | A = archive = y"])
def test_a_list_that_cannot_be_read_stops_the_run(setting):
    with pytest.raises(SystemExit):
        tag.tag_list(setting)


def test_the_overview_shows_the_whole_chat_in_one_piece():
    assert tag.overview("T", [("system", "rules"), ("user", "hi"), ("assistant", "hello")]) == (
        "title: T\n\nuser: hi\n\nassistant: hello")
    long = [("assistant" if n % 2 else "user", f"q{n} " + "word " * 400) for n in range(40)]
    text = tag.overview("T", long)
    assert len(text) <= CHUNK and "q0 " in text and "q38 " in text
    text = tag.overview("", long * 20)
    assert len(text) <= CHUNK and text.startswith("user: q0 ") and text.count("user: ") == 25
    assert tag.overview("", []) == ""
