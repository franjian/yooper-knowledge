"""The embedding model, over an OpenAI-style address. It gets private text, so it must run on your own machine.

EMBED_KEY must be allowed that one model and nothing else. That is checked before the first text is sent, and the
gateway refuses the key any other model, so a mistake here cannot send text to a hosted one.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from functools import cached_property
from typing import Any

SIZE = 768  # vector(768) in the schema
# What nomic-embed-text was trained with. Another model may want other words, or none.
DOCUMENT, QUESTION = "search_document: ", "search_query: "


class ModelError(Exception):
    """The model did not answer, or not with vectors. Never holds text."""


class TooLong(ModelError):
    """One of the texts does not fit the model."""


class Embedder:
    def __init__(self, url: str, key: str = "", timeout: float = 120):
        self.url, self.key, self.timeout = url.rstrip("/"), key, timeout

    def _ask(self, path: str, body: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        request = urllib.request.Request(self.url + path, json.dumps(body).encode() if body else None, {
            "Content-Type": "application/json", "Authorization": f"Bearer {self.key}"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as reply:
                return json.load(reply)["data"]
        except urllib.error.HTTPError as exc:
            if b"too large" in exc.read():  # llama.cpp's words
                raise TooLong(f"HTTP {exc.code}") from None
            raise ModelError(f"HTTP {exc.code}") from None
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ModelError(type(exc).__name__) from None

    @cached_property
    def model(self) -> str:
        """The only model this key may use."""
        models = self._ask("/v1/models")
        if len(models) != 1:
            raise ModelError(f"EMBED_KEY may use {len(models)} models, it must be exactly one")
        return models[0]["id"]

    def __call__(self, texts: list[str], prefix: str = DOCUMENT) -> list[str]:
        """One vector per text, written the way Postgres reads it."""
        rows = self._ask("/v1/embeddings", {
            "model": self.model, "input": [prefix + t for t in texts], "encoding_format": "float"})
        try:
            vectors = [[float(x) for x in row["embedding"]] for row in sorted(rows, key=lambda row: row["index"])]
        except (ValueError, KeyError, TypeError) as exc:
            raise ModelError(type(exc).__name__) from None
        if len(vectors) != len(texts) or any(len(v) != SIZE for v in vectors):
            raise ModelError("not one vector of the right size per text")
        return ["[" + ",".join(f"{x:.7g}" for x in v) + "]" for v in vectors]


def from_env(timeout: float = 120) -> Embedder:
    return Embedder(os.environ["EMBED_URL"], os.environ["EMBED_KEY"], timeout)
