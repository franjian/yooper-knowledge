"""Mask vault values and well-known token formats before anything is stored.

Vault values are recognised only through a fingerprint cache, never the values
themselves (README). A mask names the vault label:
`[secret: <label>]`. Without a usable cache mask() raises, so nothing is stored unchecked.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from bisect import bisect_right

log = logging.getLogger("archive.mask")

MAX_CHARS = 4_000_000  # about 5 seconds of scanning; a longer text is withheld
STALE_HOURS = 24  # the cache is rebuilt every hour
REMEMBER = 50_000

# private-key takes the whole key, not only its header.
TOKEN_PATTERNS = [
    ("github-token", re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,})\b")),
    ("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("openai-style-key", re.compile(r"\bsk-(proj-)?[A-Za-z0-9_-]{40,}")),
    ("grafana-token", re.compile(r"\bgl(sa|c)_[A-Za-z0-9_=-]{30,}")),
    ("slack-token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("huggingface-token", re.compile(r"\bhf_[A-Za-z0-9]{30,}\b")),
    ("private-key", re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
        r"(?:(?s:.{0,20000}?)-----END [A-Z ]*PRIVATE KEY-----|(?:[A-Za-z0-9+/=\s]|\\[nr])*)")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{20,}")),
]
_ESCAPE = re.compile(r'\\(?:u[0-9a-fA-F]{4}|["\\/bfnrt])')

Span = tuple[int, int, str]


class Unavailable(RuntimeError):
    """The fingerprint cache cannot be used, so nothing may be stored."""


class _Vault:
    """One version of the cache, with what it already decided about recent texts."""

    def __init__(self, raw: dict) -> None:
        self.key = bytes.fromhex(raw["key"])
        self.prefix = int(raw["prefix_len"])
        self.index = {
            bytes.fromhex(h): [(int(length), bytes.fromhex(full), str(label)) for length, full, label in entries]
            for h, entries in raw["index"].items()
        }
        self.built = float(raw["built"])
        if not self.index or self.prefix < 1 or not 1 <= len(self.key) <= 64:
            raise ValueError("empty or malformed")
        # A client sends its whole history on every turn. Digest -> masked text, None when nothing was found.
        self.seen: dict[bytes, str | None] = {}

    def spans(self, text: str) -> list[Span]:
        """Every vault value in TEXT as (start, end, label)."""
        n, key, index, blake = self.prefix, self.key, self.index, hashlib.blake2b
        data = text.encode() if text.isascii() else None  # slicing bytes saves an encode per position
        found = []
        for i in range(len(text) - n + 1):
            window = data[i:i + n] if data is not None else text[i:i + n].encode()
            for length, full, label in index.get(blake(window, key=key, digest_size=6).digest(), ()):
                if blake(text[i:i + length].encode(), key=key, digest_size=16).digest() == full:
                    found.append((i, i + length, label))
        return found


_loaded: tuple[tuple[str, int, int], _Vault] | None = None


def _vault() -> _Vault:
    global _loaded
    path = os.environ.get("SECRET_GUARD_FP", "/run/vault-fp/fingerprints.json")
    try:
        stat = os.stat(path)
        version = (path, stat.st_mtime_ns, stat.st_ino)
        if _loaded and _loaded[0] == version:
            return _loaded[1]
        with open(path, encoding="utf-8") as fh:
            vault = _Vault(json.load(fh))
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise Unavailable(f"vault fingerprints unusable: {type(exc).__name__}") from None
    _loaded = (version, vault)
    return vault


def problem() -> str | None:
    """What is wrong with the cache, for the health check. An old one still masks what it knows."""
    try:
        hours = (time.time() - _vault().built) / 3600
    except Unavailable as exc:
        return str(exc)
    return f"vault fingerprints are {hours:.0f} hours old" if hours > STALE_HOURS else None


def mask(text: str) -> str:
    """TEXT with every known secret replaced. Raises Unavailable instead of returning it unchecked."""
    vault = _vault()
    if len(text) > MAX_CHARS:
        log.error("withheld a text of %d characters", len(text))
        return f"[withheld: {len(text)} characters, too long to check for secrets]"
    digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).digest()
    if digest in vault.seen:
        known = vault.seen[digest]
        return text if known is None else known
    masked, labels = _mask(text, vault)
    if labels:
        log.warning("masked %d secret(s): %s", len(labels), ", ".join(sorted(set(labels))))
    if len(vault.seen) >= REMEMBER:
        vault.seen.clear()
    vault.seen[digest] = masked if labels else None
    return masked


def _mask(text: str, vault: _Vault) -> tuple[str, list[str]]:
    found = vault.spans(text)
    if "\\" in text:
        found += _escaped_spans(text, vault)
    labels: list[str] = []
    for start, end, names in reversed(_merge(found)):
        text = f"{text[:start]}[secret: {', '.join(names)}]{text[end:]}"
        labels += names
    for name, pattern in TOKEN_PATTERNS:
        text, n = pattern.subn(f"[secret: {name}]", text)
        labels += [name] * n
    return text, labels


def _escaped_spans(text: str, vault: _Vault) -> list[Span]:
    """Values written inside JSON, where a quote, backslash or line break is escaped."""
    pieces, plain_at, shift_at, shift = [], [0], [0], 0  # from plain_at[k] on, text = plain + shift_at[k]
    last = length = 0
    for m in _ESCAPE.finditer(text):
        try:
            char = json.loads(f'"{m[0]}"')
            char.encode()
        except (ValueError, UnicodeEncodeError):  # half of a surrogate pair
            continue
        pieces += [text[last:m.start()], char]
        length += m.start() - last + 1
        shift += len(m[0]) - 1
        plain_at.append(length)
        shift_at.append(shift)
        last = m.end()
    if not pieces:
        return []
    pieces.append(text[last:])

    def at(position: int) -> int:
        return position + shift_at[bisect_right(plain_at, position) - 1]

    return [(at(start), at(end), label) for start, end, label in vault.spans("".join(pieces))]


def _merge(found: list[Span]) -> list[tuple[int, int, list[str]]]:
    """Overlapping matches become one. A match inside a longer one adds no label."""
    merged: list[tuple[int, int, list[str]]] = []
    for start, end, label in sorted(found, key=lambda f: (f[0], -f[1])):
        if merged and end <= merged[-1][1]:
            continue
        if merged and start < merged[-1][1]:
            first, _, names = merged[-1]
            merged[-1] = (first, end, names if label in names else [*names, label])
        else:
            merged.append((start, end, [label]))
    return merged
