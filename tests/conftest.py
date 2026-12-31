import hashlib
import json
import os
import time
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from archive import migrate

OWNER = os.environ["TEST_DATABASE_URL"]
INGEST = OWNER.replace("//archive_owner:test@", "//archive_ingest:test@")


def write_fingerprints(path: Path, values: dict[str, str], built: float | None = None) -> None:
    """A cache in the format mask.py reads."""
    key = "ab" * 32

    def h(text: str, size: int) -> str:
        return hashlib.blake2b(text.encode(), key=bytes.fromhex(key), digest_size=size).hexdigest()

    index: dict[str, list] = {}
    for label, value in values.items():
        index.setdefault(h(value[:8], 6), []).append([len(value), h(value, 16), label])
    new = path.with_suffix(".new")
    new.write_text(json.dumps({"version": 1, "key": key, "built": int(built or time.time()),
                               "prefix_len": 8, "index": index}))
    new.replace(path)  # the vault replaces the file too


@pytest.fixture(autouse=True)
def fingerprints(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "fingerprints.json"
    write_fingerprints(path, {"demo/UNUSED": "nothing-holds-this"})
    monkeypatch.setenv("SECRET_GUARD_FP", str(path))
    return path


@pytest.fixture(scope="session", autouse=True)
def schema():
    passwords = {"archive_ingest": "test", "archive_filter": "test", "archive_app": "test", "archive_public": "test",
                 "archive_embed": "test", "archive_tagger": "test"}
    assert migrate.run(OWNER, passwords) == [
        "001_init.sql", "002_publish.sql", "003_message_source_id.sql", "004_embedding.sql", "005_exact_search.sql",
        "006_waiting.sql", "007_hand_tags.sql", "008_tagger.sql",
        "009_bring_back.sql"]
    os.environ["DATABASE_URL"] = INGEST
    os.environ["SKIP_SOURCES"] = "bot-*, health-check,"
    os.environ["HANDOVER_TOKEN"] = "made-up-token-for-tests"


@pytest.fixture
def db():
    """The owner's view, emptied first."""
    with psycopg.connect(OWNER, autocommit=True) as conn:
        conn.execute("TRUNCATE conversation, never_publish, waiting.conversation, waiting.verdict CASCADE")
        yield conn


@pytest.fixture
def client(db):
    from archive.receiver import app

    return TestClient(app)


@pytest.fixture
def captured() -> bytes:
    """A real export from LiteLLM v1.112.2 with fake models: see docs/fixture.md."""
    return (Path(__file__).parent / "fixtures/litellm-1.112.2.pb").read_bytes()


def edit(body: bytes, call_id: str, **attributes: str | None) -> bytes:
    """One litellm_request span from the capture, with string attributes replaced ('__' is '.')."""
    source = ExportTraceServiceRequest.FromString(body)
    out = ExportTraceServiceRequest()
    scope = out.resource_spans.add().scope_spans.add()
    for span in source.resource_spans[0].scope_spans[0].spans:
        if any(a.key == "litellm.call_id" and a.value.string_value == call_id for a in span.attributes):
            scope.spans.add().CopyFrom(span)
    (span,) = scope.spans
    for key, value in attributes.items():
        name = key.replace("__", ".")
        kept = [a for a in span.attributes if a.key != name]
        del span.attributes[:]
        span.attributes.extend(kept)
        if value is not None:
            new = span.attributes.add()
            new.key = name
            new.value.string_value = value
    return out.SerializeToString()
