"""Import a data export: the zip an AI service gives you when you ask for your chats.

One module per service (chatgpt.py) knows what its zip looks like and turns it into chats; everything else is
here. A new service needs such a module and a line in PARSERS. The zip is untrusted: it is read in place, never
unpacked, and nothing in it is used as a path. Running it again adds only what is new.
"""
from __future__ import annotations

import io
import json
import logging
import os
import re
import sys
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

import psycopg

from archive import chatgpt, mask
from archive.export_types import Chat, Unreadable
from archive.store import save

MAX_FILES = 100_000
MAX_BYTES = 1_000_000_000  # of one file, unpacked
MAX_ITEM = 100_000_000  # characters of one chat
READ = 1 << 20
_SPACE = re.compile(r"[ \t\r\n]*")

log = logging.getLogger("archive.exports")


class Parser(Protocol):
    ENGINE: str

    def files(self, names: list[str]) -> list[str]:
        """The files with chats in them, or none when the zip is not from this service."""

    def chat(self, item: dict[str, Any]) -> Chat | None:
        """One item of those files. None when it holds no text."""


PARSERS: list[Parser] = [chatgpt]


@dataclass
class Result:
    engine: str
    found: int = 0
    new: int = 0
    messages: int = 0
    empty: int = 0
    failed: int = 0
    first: datetime | None = None
    last: datetime | None = None


def items(stream: io.BufferedIOBase) -> Iterator[Any]:
    """The items of a JSON list one at a time, because a whole export can be larger than the memory."""
    text = io.TextIOWrapper(stream, encoding="utf-8")
    decode = json.JSONDecoder().raw_decode
    buffer, at, ended = "", 0, False
    expected = "["  # then "{" or "]", then "," or "]", and so on
    while True:
        at = _SPACE.match(buffer, at).end()
        if at < len(buffer):
            char = buffer[at]
            if char not in expected:
                raise Unreadable("not a list of chats")
            if char == "]":
                return
            if char != "{":
                at, expected = at + 1, "{]" if char == "[" else "{"
                continue
            try:
                item, at = decode(buffer, at)
            except ValueError:
                if len(buffer) - at > MAX_ITEM:
                    raise Unreadable("one chat is too large") from None
            else:
                expected = ",]"
                yield item
                continue
        if ended:
            raise Unreadable("the file is cut off or damaged")
        buffer, at = buffer[at:], 0
        more = text.read(max(READ, len(buffer)))  # doubling, so a large chat is not decoded over and over
        ended = not more
        buffer += more


def recognize(names: list[str]) -> tuple[Parser, list[str]]:
    for parser in PARSERS:
        if files := parser.files(names):
            return parser, files
    raise Unreadable("no known service's export")


def run(path: Path, conn: psycopg.Connection | None) -> Result:
    """Store every chat in the zip, one transaction each. Without a connection, only count them."""
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        if len(names) > MAX_FILES:
            raise Unreadable("too many files")
        parser, files = recognize(names)
        # zipfile never returns more than the size stated here.
        if any(archive.getinfo(name).file_size > MAX_BYTES for name in files):
            raise Unreadable("a file is too large")
        result = Result(parser.ENGINE)
        for name in files:
            with archive.open(name) as stream:
                for item in items(stream):
                    result.found += 1
                    _store(parser, item, conn, result)
    return result


def _store(parser: Parser, item: dict[str, Any], conn: psycopg.Connection | None, result: Result) -> None:
    try:
        chat = parser.chat(item)
        if chat is None:
            result.empty += 1
            return
        result.first = min(result.first or chat.started_at, chat.started_at)
        result.last = max(result.last or chat.started_at, chat.started_at)
        if conn is None:
            result.messages += len(chat.messages)
            return
        with conn.transaction():
            known = conn.execute("SELECT 1 FROM conversation WHERE engine = %s AND source_id = %s",
                                 (parser.ENGINE, mask.mask(chat.source_id))).fetchone()
            added = save(
                conn,
                engine=parser.ENGINE,
                source_id=chat.source_id,
                source=parser.ENGINE,
                model=next((m.model for m in reversed(chat.messages) if m.model), None),
                title=chat.title,
                messages=chat.messages,
                started_at=chat.started_at,
                last_at=max(chat.started_at, chat.messages[-1].created_at),
            )[1]
        result.new += known is None
        result.messages += added
    except psycopg.OperationalError:
        raise
    except psycopg.Error as exc:  # its text quotes the row, so log only the code
        result.failed += 1
        log.error("chat %d refused: %s", result.found, exc.sqlstate)
    except (ValueError, TypeError, AttributeError, KeyError, OverflowError) as exc:
        result.failed += 1
        log.error("chat %d unreadable: %s", result.found, type(exc).__name__)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    count_only = "--count" in sys.argv[1:]
    (path,) = (a for a in sys.argv[1:] if a != "--count")
    try:
        if count_only:
            result = run(Path(path), None)
        else:
            with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, connect_timeout=5) as conn:
                result = run(Path(path), conn)
    except (Unreadable, UnicodeDecodeError, zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError) as exc:
        # mask.Unavailable is a RuntimeError; an encrypted zip raises one too.
        known = isinstance(exc, Unreadable | mask.Unavailable)
        log.error("stopped: %s", exc if known else type(exc).__name__)
        return 1
    except psycopg.OperationalError as exc:
        log.error("database unavailable: %s", exc.sqlstate or type(exc).__name__)
        return 1
    log.info("%s: %d chats, %s to %s; %d without text, %d failed", result.engine, result.found,
             *(d.date() if d else "-" for d in (result.first, result.last)), result.empty, result.failed)
    log.info("%d messages, nothing stored" if count_only else "%d new messages", result.messages)
    if not count_only:
        log.info("%d new chats", result.new)
    return 1 if result.failed else 0


if __name__ == "__main__":
    sys.exit(main())
