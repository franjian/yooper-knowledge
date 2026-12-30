"""Made-up transcripts in the shape Claude Code 2.1 writes them."""
import io
import json
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest
from conftest import INGEST, write_fingerprints
from test_receiver import count, rows

from archive import claude_code, claude_code_filter, mask

HUMAN = {"origin": {"kind": "human"}, "promptSource": "typed", "turnOrigin": "human"}
OUTPUT = "OUTPUT-OF-A-TOOL"


class Transcript:
    """Rows with their own ids and times, in order."""

    def __init__(self, name, entrypoint="cli", start=0):
        self.name, self.entrypoint, self.start, self.rows = name, entrypoint, start, []

    def row(self, kind, **more):
        n = self.start + len(self.rows)
        self.rows.append({"type": kind, "uuid": f"{self.name}-{n}", "timestamp": f"2026-01-02T03:{n:02}:00.000Z",
                          "sessionId": self.name, "entrypoint": self.entrypoint, "isSidechain": False, **more})
        return self

    def user(self, content, **more):
        return self.row("user", message={"role": "user", "content": content}, **{**HUMAN, **more})

    def injected(self, content, **more):
        return self.row("user", message={"role": "user", "content": content}, **more)

    def claude(self, *blocks, model="some-model", **more):
        blocks = [{"type": "text", "text": b} if isinstance(b, str) else b for b in blocks]
        return self.row("assistant", message={"role": "assistant", "model": model, "content": blocks}, **more)

    def queued(self, prompt, kind="human", mode="prompt", **more):
        return self.row("attachment", attachment={
            "type": "queued_command", "commandMode": mode, "origin": {"kind": kind}, "prompt": prompt, **more})

    def text(self):
        return "".join(json.dumps(r) + "\n" for r in self.rows)


@pytest.fixture
def root(tmp_path):
    return tmp_path / "projects"


def write(root, *transcripts):
    for t in transcripts:
        path = root / "-home-someone" / f"{t.name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(t.text())


def picked(root, count_only=False):
    out = io.StringIO()
    assert claude_code_filter.main(out, root, count_only) == 0
    *chats, summary = [json.loads(line) for line in out.getvalue().splitlines()]
    return chats, summary["summary"]


def texts(root):
    return [(m["role"], m["text"]) for chat in picked(root)[0] for m in chat["messages"]]


@pytest.fixture
def importer(db, root):
    def go(source="machine-a"):
        out = io.StringIO()
        claude_code_filter.main(out, root)
        with psycopg.connect(INGEST, autocommit=True) as conn:
            return claude_code.run(out.getvalue().splitlines(), source, conn)

    return go


# --- the filter ---

def test_only_typed_text_and_answers_leave_the_machine(root):
    tool = {"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": OUTPUT}}
    result = [{"type": "tool_result", "tool_use_id": "t", "content": OUTPUT}]
    write(root, Transcript("s")
          .row("system", content=OUTPUT)
          .injected(f"<system-reminder>{OUTPUT}</system-reminder>", isMeta=True)
          .user("my question")
          .claude({"type": "thinking", "thinking": OUTPUT})
          .claude("I will look.")
          .claude(tool)
          .injected(result, toolUseResult={"stdout": OUTPUT})
          .user(result)  # even if it were marked as the person's
          .user([{"type": "text", "text": "x"}, *result])
          .row("attachment", attachment={"type": "file", "content": OUTPUT})
          .injected(f"<task-notification>{OUTPUT}</task-notification>", origin={"kind": "task-notification"},
                    promptSource="system")
          .injected(OUTPUT, origin={"kind": "peer"}, isMeta=True)
          .injected(OUTPUT, isCompactSummary=True, isVisibleInTranscriptOnly=True)
          .injected(f"<bash-stdout>{OUTPUT}</bash-stdout>")
          .injected("<command-name>/clear</command-name>")
          .injected("[Request interrupted by user]")
          .claude(OUTPUT, isSidechain=True)
          .claude(OUTPUT, model="<synthetic>")
          .claude(OUTPUT, isApiErrorMessage=True)
          .row("queue-operation", content=OUTPUT)
          .claude("The answer."))
    assert texts(root) == [("user", "my question"), ("assistant", "I will look."), ("assistant", "The answer.")]
    out = io.StringIO()
    claude_code_filter.main(out, root)
    assert OUTPUT not in out.getvalue()


def test_a_message_typed_while_claude_works_is_found(root):
    write(root, Transcript("s").user("start").queued("also this").queued([{"type": "text", "text": "and this"}])
          .queued(OUTPUT, kind="task-notification", mode="task-notification")
          .queued(OUTPUT, kind="peer", isMeta=True).queued(OUTPUT, textNotTyped=True).claude("ok"))
    assert texts(root) == [("user", "start"), ("user", "also this"), ("user", "and this"), ("assistant", "ok")]


def test_marked_text_reminders_and_commands(root):
    write(root, Transcript("s")
          .user(OUTPUT, textNotTyped=True, mayNotBeTyped=True)
          .user(OUTPUT, hostSaysNotTyped=True)
          .user(f"before <system-reminder>{OUTPUT}</system-reminder>after")
          .user(f"cut <system-reminder>{OUTPUT}")
          .user("<command-message>plan</command-message>\n<command-name>/plan</command-name>"
                "<command-args>the garden</command-args>")
          .user([{"type": "image", "source": {"data": "AAAA"}}, {"type": "text", "text": "what is this?"}]))
    assert texts(root) == [("user", "before after"), ("user", "cut"), ("user", "/plan the garden"),
                           ("user", "[image]\nwhat is this?")]


def test_sessions_nobody_typed_in_are_counted_and_left_out(root):
    launched = Transcript("launched").user("do the job", sessionKind="bg").claude("done", sessionKind="bg")
    joined = (Transcript("joined").user("do the job", sessionKind="bg").claude("done", sessionKind="bg")
              .user("thanks, and now?", sessionKind="bg"))
    write(root, launched, joined,
          Transcript("script", entrypoint="sdk-cli").injected("run", promptSource="sdk").claude("ran"),
          Transcript("started-by-claude", entrypoint="claude-desktop")
          .injected("a brief", promptSource="sdk", hostSaysNotTyped=True).claude("done"),
          Transcript("empty").injected("<command-name>/clear</command-name>", turnOrigin="human"))
    chats, summary = picked(root)
    assert [c["id"] for c in chats] == ["joined"]
    assert [m["text"] for m in chats[0]["messages"]] == ["done", "thanks, and now?"]
    assert (summary["files"], summary["sessions"]) == (5, 1)
    assert (summary["left out: nobody typed in it"], summary["left out: empty"]) == (3, 1)


def test_older_transcripts_do_not_say_who_wrote_a_message(root):
    write(root, Transcript("old").injected("an old question").claude("an old answer")
          .injected("<command-name>/clear</command-name>").injected("[Request interrupted by user]")
          .injected(OUTPUT, isMeta=True).injected([{"type": "tool_result", "content": OUTPUT}]),
          Transcript("old-script", entrypoint="sdk-cli").injected("run").claude("ran"))
    assert texts(root) == [("user", "an old question"), ("assistant", "an old answer")]


def test_subagents_are_not_read_and_broken_files_are_counted(root):
    write(root, Transcript("s").user("q").claude("a"))
    folder = root / "-home-someone" / "s" / "subagents"
    folder.mkdir(parents=True)
    (folder / "agent-1.jsonl").write_text(Transcript("sub").user("from Claude").claude("b").text())
    (root / "-home-someone" / "half.jsonl").write_text(Transcript("half").user("whole").text() + '{"type": "us')
    (root / "-home-someone" / "odd.jsonl").write_text('{"type": "assistant", "uuid": "1", "timestamp": "2026"}\n')
    chats, summary = picked(root)
    assert [c["id"] for c in chats] == ["half", "s"]
    assert (summary["unreadable lines"], summary["failed"]) == (1, 1)


def test_count_only_prints_no_text(root):
    write(root, Transcript("s").user("q").claude("a").row("ai-title", aiTitle="T"))
    chats, summary = picked(root, count_only=True)
    assert chats == []
    assert summary == {"first": "2026-01-02T03:00:00.000Z", "last": "2026-01-02T03:01:00.000Z",
                       "files": 1, "sessions": 1, "typed": 1, "answers": 1}


def test_it_runs_as_a_script_and_ignores_its_input(root, tmp_path):
    home = tmp_path / "home"
    write(home / ".claude" / "projects", Transcript("s").user("naïve ☕").claude("a"))
    done = subprocess.run([sys.executable, "-I", claude_code_filter.__file__], env={"HOME": str(home), "LC_ALL": "C"},
                          input=b"ignored", capture_output=True, check=True)
    assert json.loads(done.stdout.splitlines()[0])["messages"][0]["text"] == "naïve ☕"


def test_the_filter_works_on_older_pythons():
    """The machines' own Python runs it, not the container's."""
    import ast

    ast.parse(Path(claude_code_filter.__file__).read_text(), feature_version=(3, 9))


# --- the import ---

def test_a_second_run_adds_nothing_and_a_grown_session_only_its_new_messages(importer, root, db):
    s = (Transcript("s").user("yes").claude("sure?").user("yes")
         .row("ai-title", aiTitle="Made by Claude").row("custom-title", customTitle="My title"))
    write(root, s, Transcript("t").user("other"))
    for _ in range(2):
        assert importer() == 0
        assert (count(db, "conversation"), count(db, "message")) == (2, 4)
    write(root, s.user("yes").claude("good"))
    assert importer() == 0
    assert (count(db, "conversation"), count(db, "message")) == (2, 6)
    engine, source, model, title, first, last = db.execute(
        "SELECT engine, source, model, title, started_at, last_at FROM conversation WHERE source_id = 's'").fetchone()
    assert (engine, source, model, title) == ("claude-code", "machine-a", "some-model", "My title")
    assert (first.isoformat(), last.isoformat()) == ("2026-01-02T03:00:00+00:00", "2026-01-02T03:06:00+00:00")


def test_a_forked_session_repeats_nothing(importer, root, db):
    original = Transcript("s").user("q").claude("a")
    fork = Transcript("a-fork", start=2)
    fork.rows = [{**r, "sessionId": "a-fork"} for r in original.rows]
    write(root, original, fork)
    for _ in range(2):
        assert importer() == 0
        assert (count(db, "conversation"), count(db, "message")) == (1, 2)
    write(root, original.user("on in the first"), fork.user("on in the fork"))
    assert importer() == 0
    assert (count(db, "conversation"), count(db, "message")) == (2, 4)
    # Claude Code deletes old transcripts. The copy must not come back as new.
    (root / "-home-someone" / "s.jsonl").unlink()
    assert importer() == 0
    assert count(db, "message") == 4


def test_a_secret_that_joined_the_vault_later_does_not_double_a_message(importer, root, db, fingerprints):
    write(root, Transcript("s").user("use made-up-Value-1234").row("ai-title", aiTitle="About made-up-Value-1234"))
    write_fingerprints(fingerprints, {"demo/API_TOKEN": "made-up-Value-1234"})
    importer()
    assert rows(db) == [("user", "use [secret: demo/API_TOKEN]")]
    assert db.execute("SELECT title FROM conversation").fetchone() == ("About [secret: demo/API_TOKEN]",)
    write_fingerprints(fingerprints, {"demo/RENAMED": "made-up-Value-1234"})
    importer()
    assert count(db, "message") == 1


def test_without_fingerprints_nothing_is_stored(importer, root, db, fingerprints):
    write(root, Transcript("s").user("q"))
    fingerprints.unlink()
    with pytest.raises(mask.Unavailable):
        importer()
    assert count(db, "conversation") == 0


def test_a_cut_off_list_keeps_what_arrived_and_fails(root, db, caplog):
    write(root, Transcript("s").user("private words"), Transcript("t").user("more words"))
    out = io.StringIO()
    claude_code_filter.main(out, root)
    with psycopg.connect(INGEST, autocommit=True) as conn, caplog.at_level("INFO"):
        assert claude_code.run([out.getvalue().splitlines()[0]], "m", conn) == 1
        assert claude_code.run([out.getvalue().splitlines()[0][:40]], "m", conn) == 2
        assert claude_code.run([], "m", conn) == 1
    assert rows(db) == [("user", "private words")]
    assert "words" not in caplog.text


def test_only_questions_and_answers_are_accepted(db):
    odd = {"id": "s", "title": None, "messages": [
        {"id": "1", "role": "tool", "text": "x", "at": "2026-01-02T03:00:00Z", "model": None}]}
    with psycopg.connect(INGEST, autocommit=True) as conn:
        assert claude_code.run([json.dumps(odd), '{"summary": {}}'], "m", conn) == 1
    assert count(db, "conversation") == 0
