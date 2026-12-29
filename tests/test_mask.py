"""Every value here is made up."""
import json
import os
import time
from datetime import UTC, datetime

import psycopg
import pytest
from conftest import INGEST, edit, write_fingerprints
from test_receiver import CHAT, count, messages, rows, send

from archive import mask
from archive.store import Message, save

SECRET = "made-up-Value-1234"
AWKWARD = 'made"up\\Other\n5678'
LONGER = "made-up-Value-1234-and-more"
MASKED = "[secret: demo/API_TOKEN]"


@pytest.fixture(autouse=True)
def vault(fingerprints):
    write_fingerprints(fingerprints, {"demo/API_TOKEN": SECRET, "demo/AWKWARD": AWKWARD})
    return fingerprints


def test_vault_value_is_stored_masked_with_its_label(client, db, captured):
    send(client, edit(captured, CHAT, gen_ai__input__messages=messages(("user", f"use {SECRET}, please")),
                      gen_ai__output__messages=messages(("assistant", f"{SECRET}{SECRET}"))))
    assert rows(db) == [("user", f"use {MASKED}, please"), ("assistant", MASKED + MASKED)]


def test_every_importer_is_covered_by_save(db):
    now = datetime.now(UTC)
    with psycopg.connect(INGEST, autocommit=True) as conn:
        save(conn, engine="claude", source_id=f"id {SECRET}", source="export.zip", model=None,
             messages=[Message("user", f"é {SECRET}", now)], started_at=now, last_at=now)
    assert rows(db) == [("user", f"é {MASKED}")]
    assert db.execute("SELECT source_id FROM conversation").fetchone() == (f"id {MASKED}",)


def test_ids_and_model_are_masked(client, db, captured, caplog):
    send(client, edit(captured, CHAT, litellm__call_id=SECRET, gen_ai__request__model=SECRET,
                      metadata__requester_metadata=str({"session_id": SECRET})))
    stored = db.execute("SELECT c.source_id, c.model, k.call_id, k.model FROM conversation c"
                        " JOIN call k ON k.conversation_id = c.id").fetchone()
    assert stored == (json.dumps(["", MASKED]), MASKED, MASKED, MASKED)
    assert SECRET not in caplog.text


def test_value_inside_json_is_found(client, db, captured):
    call = [{"role": "assistant", "parts": [{"type": "tool_use", "name": "t", "input": {"p": AWKWARD, "q": "é\n"}}]}]
    send(client, edit(captured, CHAT, gen_ai__input__messages=json.dumps(call)))
    assert rows(db)[0] == ("assistant", '[tool call: t] {"p": "[secret: demo/AWKWARD]", "q": "é\\n"}')
    assert mask.mask(json.dumps({"p": f"é{AWKWARD}"})) == '{"p": "\\u00e9[secret: demo/AWKWARD]"}'


def test_overlapping_values(vault):
    write_fingerprints(vault, {"a": SECRET, "b": LONGER, "c": "1234-and-more-still"})
    assert mask.mask(f"x{LONGER}x") == "x[secret: b]x"
    assert mask.mask(f"x{LONGER}-still") == "x[secret: b, c]"


def test_known_token_formats_are_masked_without_the_vault():
    # Put together here, so that no file holds text shaped like a key.
    edge = "-" * 5
    kind = "RSA PRIVATE" + " KEY"
    body = "QUJD" * 16
    key = f"{edge}BEGIN {kind}{edge}\n{body}\n{body}\n{edge}END {kind}{edge}"
    assert mask.mask(f"a {key} b") == "a [secret: private-key] b"
    assert mask.mask(f"a {json.dumps(key)} b") == 'a "[secret: private-key]" b'
    assert mask.mask(f"cut off: {key[:80]}") == "cut off: [secret: private-key]"
    assert mask.mask("ghp_" + "a1" * 18) == "[secret: github-token]"


def test_ordinary_text_is_untouched():
    text = 'C:\\new\\table \\u12 "quoted" \\" é 漢字 made-up-Value-123'
    assert mask.mask(text) == text


def test_resent_history_still_matches(client, db, captured):
    ask = ("user", f"use {SECRET}")
    send(client, edit(captured, CHAT, litellm__call_id="a", gen_ai__input__messages=messages(ask),
                      gen_ai__output__messages=messages(("assistant", f"used {SECRET}"))))
    send(client, edit(captured, CHAT, litellm__call_id="b", gen_ai__output__messages=messages(("assistant", "ok")),
                      gen_ai__input__messages=messages(ask, ("assistant", f"used {SECRET}"), ("user", "more"))))
    assert count(db, "conversation") == 1
    assert count(db, "message") == 4


@pytest.mark.parametrize("broken", [None, "", "{}", '{"key": "zz", "prefix_len": 8, "index": {"a": []}}', "empty"])
def test_without_a_usable_cache_nothing_is_stored(client, db, captured, vault, broken):
    """503 makes LiteLLM send again; the health check shows it."""
    if broken is None:
        vault.unlink()
    elif broken == "empty":
        write_fingerprints(vault, {})
    else:
        vault.write_text(broken)
    assert send(client, captured).status_code == 503
    assert client.get("/healthz").status_code == 503
    assert count(db, "message") == count(db, "conversation") == count(db, "call") == 0
    write_fingerprints(vault, {"demo/API_TOKEN": SECRET})
    assert send(client, captured).status_code == 200
    assert client.get("/healthz").status_code == 200
    assert count(db, "call") == 5


def test_an_old_cache_still_masks_but_is_unhealthy(client, db, captured, vault):
    write_fingerprints(vault, {"demo/API_TOKEN": SECRET}, built=time.time() - 25 * 3600)
    assert send(client, edit(captured, CHAT, gen_ai__input__messages=messages(("user", SECRET)))).status_code == 200
    assert rows(db)[0] == ("user", MASKED)
    health = client.get("/healthz")
    assert (health.status_code, health.text) == (503, "vault fingerprints are 25 hours old")


def test_a_new_vault_value_is_picked_up(vault):
    assert mask.mask("another-made-up-one") == "another-made-up-one"
    write_fingerprints(vault, {"demo/NEW": "another-made-up-one"})
    os.utime(vault, ns=(1, 1))  # a changed time, even on a coarse clock
    assert mask.mask("another-made-up-one") == "[secret: demo/NEW]"


def test_text_too_long_to_check_is_withheld(monkeypatch):
    monkeypatch.setattr(mask, "MAX_CHARS", 20)
    assert mask.mask("x" * 21) == "[withheld: 21 characters, too long to check for secrets]"


def test_hits_are_logged_by_label_only(caplog):
    with caplog.at_level("INFO"):
        mask.mask(f"log this {SECRET}")
    assert "demo/API_TOKEN" in caplog.text
    assert SECRET not in caplog.text
