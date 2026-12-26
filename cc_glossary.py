"""Windows personal terminology: one explicit direction per entry."""

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re

from cc_storage import atomic_write_json


@dataclass(frozen=True)
class Term:
    direction: str
    source: str
    target: str = ""
    keep: bool = False
    enabled: bool = True

    @property
    def key(self):
        return self.direction, self.source

    @property
    def preferred(self):
        return self.source if self.keep else self.target


class InvalidTerm(ValueError):
    pass


class DuplicateTerm(ValueError):
    def __init__(self, existing):
        super().__init__("duplicate term")
        self.existing = existing


class GlossaryError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _field(value, limit):
    if (not isinstance(value, str) or not value.strip() or len(value.strip()) > limit
            or any(not ch.isprintable() and ch != "\u3000" for ch in value)):
        raise InvalidTerm("invalid glossary text")
    return value.strip()


def _normalize(entry):
    if (entry.direction not in ("en-zh", "zh-en") or type(entry.keep) is not bool
            or type(entry.enabled) is not bool or not isinstance(entry.target, str)):
        raise InvalidTerm("invalid glossary entry")
    return Term(entry.direction, _field(entry.source, 120),
                "" if entry.keep else _field(entry.target, 240), entry.keep, entry.enabled)


class GlossaryStore:
    """Single-instance, Tk-thread store. Never replace an unreadable profile."""

    def __init__(self, path):
        self.path = Path(path)
        self._stamp = None
        self._rows = ()

    def entries(self):
        try:
            try:
                stat = self.path.stat()
            except FileNotFoundError:
                self._rows, self._stamp = (), None
                return ()
            stamp = stat.st_mtime_ns, stat.st_size, stat.st_ino
            if stamp != self._stamp:
                data = json.loads(self.path.read_text(encoding="utf-8-sig"))
                if (not isinstance(data, dict) or set(data) != {"version", "entries"}
                        or type(data["version"]) is not int or data["version"] != 1
                        or not isinstance(data["entries"], list)):
                    raise InvalidTerm("unknown glossary format")
                rows = tuple(_normalize(Term(**value)) for value in data["entries"])
                if len({row.key for row in rows}) != len(rows):
                    raise InvalidTerm("duplicate glossary keys")
                self._stamp, self._rows = stamp, rows
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            raise GlossaryError("read") from exc
        return self._rows

    def _write(self, rows):
        try:
            atomic_write_json(str(self.path), {
                "version": 1, "entries": [asdict(row) for row in rows]})
        except (OSError, ValueError) as exc:
            raise GlossaryError("write") from exc
        self._stamp = None

    def save(self, term, previous=None, *, overwrite=False):
        term = _normalize(term)
        entries = {row.key: row for row in self.entries()}
        if previous is not None and entries.get(previous.key) != previous:
            raise GlossaryError("conflict")
        existing = entries.get(term.key)
        if existing is not None and existing != previous and not overwrite:
            raise DuplicateTerm(existing)
        if previous is not None and term.key != previous.key:
            del entries[previous.key]
        entries[term.key] = term
        self._write(entries.values())
        return term

    def remove(self, term):
        rows = self.entries()
        if term not in rows:
            raise GlossaryError("conflict")
        self._write(row for row in rows if row != term)


_PROTECTED = re.compile(
    r"```[\s\S]*?(?:```|\Z)|`[^`\r\n]*(?:`|(?=\r|\n|\Z))"
    r"|(?:https?://|ftp://|www\.)[^\s<>，。！？；、]+"
    r"|(?:[\w.+%-]{1,64}@[\w.-]+\.[a-z]{2,16})"
    r"|(?:[a-z]:[\\/]|[\\/]|[\w.-]{1,100}[\\/])[^\s<>，。！？；、]+"
    r"|\$?\{\{?[^{}\r\n]*\}\}?|%\([^) \r\n]+\)[a-z]|%[a-z_]\w*%"
    r"|<[^<>\r\n]+>", re.IGNORECASE)
_LATIN = re.compile(r"[a-zA-Z0-9_]")


def _boundary(text, start, end):
    return not (
        (start and _LATIN.match(text[start]) and _LATIN.match(text[start - 1]))
        or (end < len(text) and _LATIN.match(text[end - 1]) and _LATIN.match(text[end])))


def match_terms(text, direction, entries):
    """Find exact mentions in reading order, preferring the longest at each start."""
    if not entries or not text:
        return ()
    # A sentinel prevents a phrase from joining across protected spans.
    source = _PROTECTED.sub("\0", text)
    candidates = {}
    for entry in entries:
        if not entry.enabled or entry.direction != direction or not entry.source:
            continue
        size = len(entry.source)
        start = source.find(entry.source)
        while start != -1:
            if (_boundary(source, start, start + size)
                    and (start not in candidates or len(candidates[start].source) < size)):
                candidates[start] = entry
            start = source.find(entry.source, start + 1)
    matched = {}
    end = 0
    for start in sorted(candidates):
        if start >= end:
            term = candidates[start]
            matched[term.key] = term
            end = start + len(term.source)
    return tuple(matched.values())
