"""What a parser for a data export gives back. See exports.py."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from archive.store import Message


class Unreadable(ValueError):
    """The export is not what it should be. The text never quotes it."""


@dataclass(frozen=True)
class Chat:
    source_id: str
    title: str | None
    started_at: datetime
    messages: list[Message]  # in reading order, at least one, with times that never go back
