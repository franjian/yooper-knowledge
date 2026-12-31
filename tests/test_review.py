"""Made-up chats only. The model is a small fake server, so these tests cover the rules around it, not its judgement."""
import json
import math
import os
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import psycopg
import pytest
from conftest import INGEST, OWNER, write_fingerprints

from archive import review
from archive.published import chats
from archive.store import Message, save

FILTER = OWNER.replace("//archive_owner:test@", "//archive_filter:test@")
T0 = datetime(2026, 1, 1, tzinfo=UTC)
WORDS = review.private_words("network:beehost, work:Initech, people:Wilhelmina")
PLAIN = ["When should I plant tomatoes?", "After the last frost."]


@pytest.fixture
def model():
    """Says no with 99% unless `answers` maps a phrase in the prompt to another probability of yes."""
    answers: dict[str, float] = {}
    asked: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            prompt = json.loads(self.rfile.read(int(self.headers["content-length"])))["messages"][0]["content"]
            asked.append(prompt)
            yes = next((p for phrase, p in answers.items() if phrase in prompt), 0.01)
            if yes == "broken":
                self.send_error(500)
                return
            top = [{"token": " Yes", "logprob": math.log(yes)}, {"token": "no", "logprob": math.log(1 - yes)}]
            if yes == 0.999:  # an answer that is neither
                top = [{"token": "Maybe", "logprob": 0.0}]
            body = json.dumps({"choices": [{"logprobs": {"content": [{"top_logprobs": top}]}}]}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    fake = review.Model(f"http://127.0.0.1:{server.server_port}", timeout=5)
    fake.answers, fake.asked = answers, asked
    yield fake
    server.shutdown()


def add(texts, source_id="c1", engine="open-webui", title="A title", source=None):
    """Through the importers' own role, as in real life."""
    messages = [Message("assistant" if n % 2 else "user", t, T0 + timedelta(minutes=n)) for n, t in enumerate(texts)]
    with psycopg.connect(INGEST, autocommit=True) as conn, conn.transaction():
        return save(conn, engine=engine, source_id=source_id, source=source or engine, model=None, title=title,
                    messages=messages, started_at=T0, last_at=messages[-1].created_at)[0]


def check(model, everything=False, skip=()):
    with psycopg.connect(FILTER, autocommit=True) as conn:
        return review.run(conn, WORDS, model, everything, skip)


def verdict(db, chat):
    return db.execute("SELECT state, reasons, secret, decision FROM review WHERE conversation_id = %s",
                      (chat,)).fetchone()


def approve(db, chat, override=False, digest=None):
    digest = digest or db.execute("SELECT digest FROM review WHERE conversation_id = %s", (chat,)).fetchone()[0]
    with db.transaction():
        db.execute("SET LOCAL ROLE archive_app")
        return db.execute("SELECT publish_approve(%s, %s, %s)", (chat, digest, override)).fetchone()[0]


def published(db):
    return [r[0] for r in db.execute("SELECT text FROM published.message ORDER BY conversation_id, position")]


# --- what is held

@pytest.mark.parametrize("text", [
    "my password is hunter2!",
    "password: Tr0ub4dor{$x}",
    "DB_PASSWORD=correct-horse-9",
    "api key: 'a1b2c3d4e5'",
    "curl -H 'Authorization: Bearer abcdef0123456789'",
    "postgres://me:s3cr3t@db/x",
    "use 9fJq2LmX7vRt4KpZ8sWd3NbY please",
    "0123456789abcdef0123456789abcdef",
    "http://x/a/b/9fJq2LmX7vRt4KpZ8sWd3NbY",
    "it was [secret: demo/TOKEN] before",
    "[withheld: 5000000 characters, too long to check for secrets]",
    "ghp_" + "a1B2" * 10,
])
def test_a_credential_is_held_for_good(db, model, text):
    chat = add(["What about this?", text])
    check(model)
    state, reasons, secret, _ = verdict(db, chat)
    assert (state, secret) == ("held", True)
    assert not any(text in r for r in reasons)
    assert model.asked == []  # nothing the model says could release it
    for override in (False, True):
        with pytest.raises(psycopg.errors.RaiseException, match="credential"):
            approve(db, chat, override)
    assert published(db) == []


def test_a_secret_that_joined_the_vault_later_is_found(db, model, fingerprints):
    chat = add(["my new thing is tangerine-lamp-post"])
    write_fingerprints(fingerprints, {"demo/LATER": "tangerine-lamp-post"})
    check(model)
    assert verdict(db, chat)[2] is True


@pytest.mark.parametrize(("text", "kind"), [
    ("open 192.168.7.20 in a browser", "network"),
    ("ping fe80:0:0:0:1:2:3:4", "network"),
    ("the mac is 02:00:5e:10:00:01", "network"),
    ("ssh printer.lan", "network"),
    ("restart BeeHost tonight", "network"),
    ("the Initech rollout", "work"),
    ("write to jo.doe@mail.test", "people"),
    ("call 212-555-0142", "people"),
    ("Wilhelmina's birthday", "people"),
    ("ship it to 742 Evergreen Terrace", "address"),
    ("the tower is at 48.8584, 2.2945", "address"),
])
def test_a_private_detail_is_held_and_can_be_overridden(db, model, text, kind):
    chat = add([text])
    check(model)
    state, reasons, secret, _ = verdict(db, chat)
    assert (state, secret) == ("held", False)
    assert [r.split(":")[0] for r in reasons] == [kind]
    with pytest.raises(psycopg.errors.RaiseException, match="held back"):
        approve(db, chat)
    assert published(db) == []
    approve(db, chat, override=True)
    assert published(db) == [text]


def test_the_title_counts(db, model):
    assert (chat := add(PLAIN, title="Initech plans"))
    check(model)
    assert verdict(db, chat)[0] == "held"


@pytest.mark.parametrize("text", [
    "The password is incorrect, so reset your password: click the link.",
    "Set API_KEY=your-api-key-here and PASSWORD=${DB_PASSWORD}, or token: <paste it>",
    "postgres://user:${PASSWORD}@db/x",
    "It listens on 127.0.0.1 and 0.0.0.0; ask 8.8.8.8. See https://example.com/a/very/long/path/With/Many/Parts/2024",
    "Write to someone@example.com about version 3.16.0 on 2026-01-02 at 10:20:30.",
    "image@sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
    "I ate 12 Good Apples on the way.",
    'print(f"Input tokens: {usage.input_tokens} Token: {usage.get(1)}")',
    "Total tokens: 123456",
    "http://YOUR-HOST:3000/d/DASHBOARD_UID/My-Board-2024/panel",
])
def test_ordinary_text_is_ready(db, model, text):
    chat = add([text])
    check(model)
    assert verdict(db, chat) == ("ready", [], False, None)


@pytest.mark.parametrize(("answer", "reason"), [
    (0.9, "people: the model found something"),
    (0.3, "people: the model is not sure"),
    (0.999, "not checked: the local model failed (neither yes nor no)"),
    ("broken", "not checked: the local model failed (HTTP 500)"),
])
def test_a_yes_a_doubt_and_a_failure_hold(db, model, answer, reason):
    model.answers["private details about a real person"] = answer
    chat = add(PLAIN)
    check(model)
    assert verdict(db, chat)[:2] == ("held", [reason])


def test_the_end_of_a_long_chat_is_read_too(db, model):
    model.answers["my aunt"] = 0.9
    chat = add(["word " * 5000 + "my aunt"])
    check(model)
    assert verdict(db, chat)[0] == "held"


def test_a_failed_check_is_tried_again(db, model):
    model.answers["<chat>"] = "broken"
    chat = add(PLAIN)
    assert check(model) == 1
    model.answers.clear()
    assert check(model) == 0
    assert verdict(db, chat)[0] == "ready"


def test_a_chat_without_a_clear_answer_is_held_but_is_no_failure(db, model):
    model.answers["<chat>"] = 0.999
    chat = add(PLAIN)
    assert check(model) == 0
    assert verdict(db, chat)[:2] == ("held", ["not checked: the local model failed (neither yes nor no)"])


def test_only_the_owners_chats_are_sorted_and_each_version_once(db, model):
    mine, robot = add(PLAIN), add(PLAIN, engine="litellm")
    check(model)
    asked = len(model.asked)
    assert asked and verdict(db, robot) is None
    check(model)
    assert len(model.asked) == asked
    check(model, everything=True)
    assert len(model.asked) == 2 * asked
    assert verdict(db, mine)[0] == "ready"


def test_a_source_can_be_kept_out_altogether(db, model):
    mine = add(PLAIN, source_id="1", engine="claude-code", source="home")
    work = add(PLAIN, source_id="2", engine="claude-code", source="office")
    check(model, skip=["office"])
    check(model, everything=True, skip=["office"])
    assert verdict(db, mine)[0] == "ready"
    assert verdict(db, work) is None


def test_two_runs_cannot_overlap(db, model):
    add(PLAIN)
    with psycopg.connect(FILTER, autocommit=True) as first:
        review.run(first, WORDS, model)
        with pytest.raises(SystemExit, match="still running"):
            check(model, everything=True)
    check(model, everything=True)


def test_a_wrong_private_word_stops_the_run():
    with pytest.raises(SystemExit):
        review.private_words("friend:Bob")


# --- what is copied

def test_nothing_is_copied_until_it_is_approved(db, model):
    chat = add(PLAIN)
    with pytest.raises(psycopg.errors.RaiseException, match="not up for review"):
        approve(db, chat, digest=b"x")
    check(model)
    assert published(db) == []
    approve(db, chat)
    approve(db, chat)  # twice is fine
    assert published(db) == PLAIN
    assert verdict(db, chat)[3] == "approved"


def test_system_and_tool_text_is_not_copied(db, model):
    messages = [Message(role, text, T0) for role, text in (("system", "Be nice."), ("user", "Hi"), ("tool", "42"))]
    with psycopg.connect(INGEST, autocommit=True) as conn:
        chat = save(conn, engine="open-webui", source_id="s", source="", model=None, started_at=T0, last_at=T0,
                    messages=messages)[0]
    check(model)
    approve(db, chat)
    assert published(db) == ["Hi"]


@pytest.mark.parametrize("change", [
    lambda db, chat: add([*PLAIN, "And peppers?"]),
    lambda db, chat: db.execute("UPDATE message SET text = text || '!' WHERE conversation_id = %s", (chat,)),
    lambda db, chat: db.execute("DELETE FROM message WHERE conversation_id = %s AND role = 'assistant'", (chat,)),
    lambda db, chat: db.execute("UPDATE conversation SET title = 'Another' WHERE id = %s", (chat,)),
])
def test_a_changed_chat_leaves_the_copy_and_waits_again(db, model, change):
    chat = add(PLAIN)
    check(model)
    approve(db, chat)
    change(db, chat)
    assert published(db) == []
    assert verdict(db, chat)[3] is None
    with pytest.raises(psycopg.errors.RaiseException, match="changed"):
        approve(db, chat)
    check(model)
    assert verdict(db, chat)[0] == "ready"
    approve(db, chat)


def test_importing_the_same_chat_again_keeps_it_published(db, model):
    chat = add(PLAIN)
    check(model)
    approve(db, chat)
    add(PLAIN)
    assert published(db) == PLAIN


def test_an_approval_counts_only_for_the_version_that_was_read(db, model):
    chat = add(PLAIN)
    check(model)
    read = db.execute("SELECT digest FROM review").fetchone()[0]
    add([*PLAIN, "And peppers?"])
    check(model)
    with pytest.raises(psycopg.errors.RaiseException, match="changed"):
        approve(db, chat, digest=read)


def test_unpublish_and_keep_private(db, model):
    chat = add(PLAIN)
    check(model)
    approve(db, chat)
    with db.transaction():
        db.execute("SET LOCAL ROLE archive_app")
        db.execute("SELECT publish_withdraw(%s)", (chat,))
    assert published(db) == []
    assert verdict(db, chat)[3] == "private"
    approve(db, chat)
    assert published(db) == PLAIN


def test_a_chat_that_must_never_be_published(db, model):
    chat = add(PLAIN)
    check(model)
    digest = db.execute("SELECT digest FROM review").fetchone()[0]
    approve(db, chat)
    db.execute("INSERT INTO never_publish VALUES ('open-webui', 'c1')")
    assert published(db) == [] and verdict(db, chat) is None
    check(model, everything=True)
    assert verdict(db, chat) is None
    with pytest.raises(psycopg.errors.RaiseException, match="not up for review"):
        approve(db, chat, override=True, digest=digest)


def test_a_credential_found_later_withdraws_an_approved_chat(db, model, fingerprints):
    chat = add(["my new thing is tangerine-lamp-post"])
    check(model)
    approve(db, chat)
    write_fingerprints(fingerprints, {"demo/LATER": "tangerine-lamp-post"})
    check(model, everything=True)
    assert published(db) == []
    assert verdict(db, chat)[2:] == (True, None)


def test_deleting_a_chat_deletes_its_copy(db, model):
    chat = add(PLAIN)
    check(model)
    approve(db, chat)
    db.execute("DELETE FROM conversation")
    assert published(db) == []


# --- who may do what

def refused(db, role, query):
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db.transaction():
        db.execute(f"SET LOCAL ROLE {role}")
        db.execute(query)


def test_the_public_role_reads_the_copy_and_nothing_else(db, model):
    approve_me = add(PLAIN)
    check(model)
    approve(db, approve_me)
    with db.transaction():
        db.execute("SET LOCAL ROLE archive_public")
        assert db.execute("SELECT count(*) FROM published.message").fetchone()[0] == 2
        assert db.execute("SELECT title FROM published.conversation").fetchone()[0] == "A title"
    for query in (
        "SELECT 1 FROM public.message", "SELECT 1 FROM public.conversation", "SELECT 1 FROM public.call",
        "SELECT 1 FROM public.review", "SELECT 1 FROM public.never_publish",
        "SELECT archive_id FROM published.conversation",
        "DELETE FROM published.message", "INSERT INTO published.conversation (archive_id) VALUES (1)",
        "SELECT public.publish_approve(1, '', true)", "SELECT public.publish_withdraw(1)",
    ):
        refused(db, "archive_public", query)


def test_the_filter_and_the_importers_cannot_publish(db):
    for role in ("archive_filter", "archive_ingest"):
        refused(db, role, "SELECT publish_approve(1, '', true)")
        refused(db, role, "INSERT INTO published.message VALUES (1, 1, 'user', 'x', now())")
    refused(db, "archive_filter", "UPDATE review SET decision = 'approved'")
    refused(db, "archive_app", "INSERT INTO published.message VALUES (1, 1, 'user', 'x', now())")
    refused(db, "archive_app", "UPDATE review SET state = 'ready'")


# --- the copy, as a site builder reads it

PUBLIC = OWNER.replace("//archive_owner:test@", "//archive_public:test@")


def read():
    with psycopg.connect(PUBLIC) as conn:
        return chats(conn)


def test_nothing_is_there_before_an_approval(db, model):
    add(PLAIN)
    check(model)
    assert read() == []


def test_an_approved_chat_is_there_until_it_is_withdrawn(db, model):
    chat = add(PLAIN)
    check(model)
    approve(db, chat)
    (found,) = read()
    assert found["title"] == "A title"
    assert [m["role"] for m in found["messages"]] == ["user", "assistant"]
    assert set(found) == {"title", "started_at", "messages"}  # no ids of the archive
    db.execute("SELECT publish_withdraw(%s)", (chat,))
    assert read() == []


def test_the_command_prints_one_line_of_json(db, model):
    chat = add(PLAIN)
    check(model)
    approve(db, chat)
    out = subprocess.run([sys.executable, "-m", "archive.published"], env={**os.environ, "DATABASE_URL": PUBLIC},
                         capture_output=True, text=True, check=True).stdout
    assert out.count("\n") == 1
    assert len(json.loads(out)["chats"]) == 1


def test_a_long_chat_is_read_once_and_a_clear_yes_is_not_asked_again(model):
    pieces = ["first " * 800, "second " * 700, "third " * 800]
    model.answers["first first"] = 0.01
    model.answers["second second"] = 0.9
    model.answers["third third"] = 0.3
    verdict = review.judge("", pieces, {}, model)
    assert verdict.reasons == tuple(f"{kind}: the model found something" for kind in review.QUESTIONS)
    read = [prompt.split("<chat>")[1].split("</chat>")[0] for prompt in model.asked]
    assert read == sorted(read, key=read.index)  # never back to an earlier piece
    assert len(model.asked) < 4 * len(list(review.chunks("\n\n".join(["", *pieces]))))


def test_doubt_in_one_piece_is_kept_when_a_later_piece_is_harmless(model):
    model.answers["odd odd"] = 0.3
    verdict = review.judge("", ["odd " * 1300, "plain " * 2000], {}, model)
    assert verdict.reasons == tuple(f"{kind}: the model is not sure" for kind in review.QUESTIONS)
