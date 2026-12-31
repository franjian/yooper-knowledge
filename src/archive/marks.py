"""Tags that a person sets: #archive or #skip, typed at the end of a message or a name. And a caller's fixed tags."""
from __future__ import annotations

import re
from collections.abc import Iterable
from fnmatch import fnmatch

ARCHIVE, LEFT_OUT = "archive", "left out"  # the verdicts
_VERDICT = {"archive": ARCHIVE, "skip": LEFT_OUT}

# A word by itself at the very end. Only the importers' own lines for attachments, like [image: name], may follow.
_MARK = re.compile(r"(?:^|\s)#(archive|skip)(?:\s*\n\[[^\]\n]*\])*\s*\Z", re.I)


def mark(text: str) -> str | None:
    """The verdict typed at the end of this text."""
    found = _MARK.search(text)
    return _VERDICT[found[1].lower()] if found else None


def by_hand(typed: Iterable[str], name: str | None = None, tags: Iterable[str] = ()) -> str | None:
    """The verdict a person gave a chat: the last mark typed in it, else the one in its name, else its own tags.

    `typed` is only what the person wrote, oldest first. With both tags on a chat it is archived: that can be undone.
    """
    if typed := [verdict for text in typed if (verdict := mark(text))]:
        return typed[-1]
    if verdict := mark(name or ""):
        return verdict
    found = {_VERDICT.get(tag.strip().lstrip("#").lower()) for tag in tags}
    return next((verdict for verdict in (ARCHIVE, LEFT_OUT) if verdict in found), None)


def caller_tags(setting: str, source: str) -> list[str]:
    """The fixed tags of a caller. The setting is `caller=tag+tag` pairs, separated by commas; * matches anything."""
    found: list[str] = []
    for item in filter(None, (part.strip() for part in setting.split(","))):
        caller, equals, tags = item.rpartition("=")
        names = [tag.strip() for tag in tags.split("+")]
        if not equals or not caller.strip() or not all(names):
            raise SystemExit("CALLER_TAGS: every entry must be a caller, = and one or more tags with + between them")
        if fnmatch(source, caller.strip()):
            found += [name for name in names if name not in found]
    return found
