"""Made-up messages only. The model is a small fake server: a vector says which of a few subjects a text is about."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import psycopg
import pytest
from conftest import OWNER
from test_review import PLAIN, add

from archive import embed
from archive.embedding import SIZE, Embedder, ModelError, TooLong

EMBED = OWNER.replace("//archive_owner:test@", "//archive_embed:test@")
SUBJECTS = [("tomato", "frost", "vegetable"), ("cat", "feline", "purr"), ("boat", "sail")]


@pytest.fixture
def embedder():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"data": [{"id": m} for m in fake.models]}).encode())

        def do_POST(self):
            asked = json.loads(self.rfile.read(int(self.headers["content-length"])))
            fake.asked.append(asked)
            fake.keys.append(self.headers["authorization"])
            if fake.status != 200 or any(len(t) > fake.limit for t in asked["input"]):
                self.send_response(fake.status if fake.status != 200 else 500)
                self.end_headers()
                self.wfile.write(b"no" if fake.status != 200 else b"input (9 tokens) is too large to process")
                return
            data = []
            for n, text in enumerate(asked["input"]):
                vector = [float(any(w in text.lower() for w in words)) for words in SUBJECTS]
                data.append({"index": n, "embedding": [*vector, 0.1, *[0.0] * (fake.size - 4)]})
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"data": data[::-1]}).encode())  # the order is not promised

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    fake = Embedder(f"http://127.0.0.1:{server.server_port}/", "made-up-key", timeout=5)
    fake.models = ["local-model"]
    fake.asked, fake.keys, fake.limit, fake.status, fake.size = [], [], 10**6, 200, SIZE
    yield fake
    server.shutdown()


def fill(embedder):
    with psycopg.connect(EMBED, autocommit=True) as conn:
        return embed.run(conn, embedder)


def missing(db):
    return db.execute("""SELECT count(*) FROM message m WHERE role IN ('user', 'assistant')
                         AND NOT EXISTS (SELECT 1 FROM message_embedding e WHERE e.message_id = m.id)""").fetchone()[0]


def test_every_message_gets_a_vector_and_only_new_ones_the_next_time(db, embedder):
    add(PLAIN)
    add(PLAIN, engine="litellm")
    before = db.execute("SELECT id, text, hash FROM message ORDER BY id").fetchall()
    assert fill(embedder) == (4, 4)
    assert missing(db) == 0
    assert fill(embedder) == (0, 0)
    add([*PLAIN, "And peppers?"])
    assert fill(embedder) == (1, 1)
    assert db.execute("SELECT id, text, hash FROM message ORDER BY id").fetchall()[:4] == before
    assert embedder.asked[0]["input"][0].startswith("search_document: ")
    assert {a["model"] for a in embedder.asked} == {"local-model"} and set(embedder.keys) == {"Bearer made-up-key"}


def test_a_vector_belongs_to_its_own_text(db, embedder):
    add(["My cat sleeps.", "The boat leaks.", "Tomato soup."])
    fill(embedder)
    found = db.execute("""SELECT m.text FROM message_embedding e JOIN message m ON m.id = e.message_id
                          ORDER BY e.embedding <=> (%s)::vector LIMIT 1""", (embedder(["feline"])[0],)).fetchone()
    assert found == ("My cat sleeps.",)


def test_tool_and_system_text_is_not_sent(db, embedder):
    add(PLAIN)
    db.execute("UPDATE message SET role = 'tool' WHERE role = 'assistant'")
    assert fill(embedder) == (1, 1)
    assert PLAIN[1] not in json.dumps(embedder.asked)


def test_pieces_are_the_whole_text_in_order():
    text = "One two three. " * 400 + "\n\n" + "x" * 4000 + " end\n" + " " * 3000 + "after"
    found = embed.pieces(text)
    assert all(len(p) <= embed.PIECE and text[at:at + len(p)] == p for at, p in found)
    covered = "".join(p for _, p in found)
    assert covered.replace(" ", "") == text.replace(" ", "")
    assert embed.pieces("short") == [(0, "short")]
    assert embed.pieces("  ") == [(0, "  ")] and embed.pieces("") == [(0, "")]


def test_a_long_message_has_a_vector_for_every_piece(db, embedder):
    add(["Sailing. " * 400 + "And then my cat came."])
    done, made = fill(embedder)
    assert done == 1 and made == len(embed.pieces("Sailing. " * 400 + "And then my cat came.")) > 1
    nearest = db.execute("""SELECT substr(m.text, e.start + 1) FROM message_embedding e JOIN message m
                            ON m.id = e.message_id ORDER BY e.embedding <=> (%s)::vector LIMIT 1""",
                         (embedder(["cat"])[0],)).fetchone()[0]
    assert "my cat came" in nearest and len(nearest) < embed.PIECE


def test_a_piece_the_model_finds_too_long_is_halved_and_its_neighbours_are_kept(db, embedder):
    add(["{};" * 400, "My cat."])
    embedder.limit = 700
    assert fill(embedder) == (2, 3)
    assert missing(db) == 0
    starts = [r[0] for r in db.execute("SELECT start FROM message_embedding ORDER BY message_id, start")]
    assert starts == [0, 600, 0]


def test_a_model_that_refuses_everything_stops_the_run(db, embedder):
    add(PLAIN)
    embedder.limit = 1
    with pytest.raises(TooLong):
        fill(embedder)
    embedder.limit, embedder.status = 10**6, 503
    with pytest.raises(ModelError, match="HTTP 503"):
        fill(embedder)
    embedder.status, embedder.size = 200, 5
    with pytest.raises(ModelError, match="right size"):
        fill(embedder)
    assert missing(db) == 2


def test_a_text_that_changes_loses_its_vectors(db, embedder):
    add(PLAIN)
    fill(embedder)
    db.execute("UPDATE message SET text = '[secret: demo/X]' WHERE role = 'user'")
    assert missing(db) == 1
    db.execute("UPDATE message SET tokens = 5")
    assert missing(db) == 1


def test_a_text_that_changes_while_the_model_thinks_gets_no_old_vector(db, embedder):
    add(["My cat."])

    def slow(texts):
        if "[secret" not in texts[0]:
            db.execute("UPDATE message SET text = '[secret: demo/X]'")
        return embedder(texts)

    assert fill(slow) == (2, 2)  # the first try is not stored
    assert db.execute("SELECT count(*) FROM message_embedding").fetchone() == (1,)
    assert "cat" not in embedder.asked[-1]["input"][0]


def test_the_job_can_add_vectors_and_nothing_else(db, embedder):
    add(PLAIN)
    fill(embedder)
    for query in ("UPDATE message SET text = ''", "DELETE FROM message", "DELETE FROM message_embedding",
                  "UPDATE message_embedding SET start = 1", "SELECT title FROM conversation", "SELECT * FROM call"):
        with psycopg.connect(EMBED) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(query)


@pytest.mark.parametrize("models", [[], ["local-model", "a-hosted-model"]])
def test_no_text_is_sent_with_a_key_for_more_than_one_model(db, embedder, models):
    add(PLAIN)
    embedder.models = models
    with pytest.raises(ModelError, match="exactly one"):
        fill(embedder)
    assert embedder.asked == []


def test_two_runs_do_not_overlap(db, embedder):
    with psycopg.connect(EMBED, autocommit=True) as conn:
        conn.execute("SELECT pg_advisory_lock(727403)")
        with pytest.raises(SystemExit):
            fill(embedder)
