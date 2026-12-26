"""Immutable copy scopes for one completed Windows translation."""

from dataclasses import dataclass
import re
from typing import Optional, Tuple

from cc_rich import iter_rich_segments
from cc_summary import SUMMARY_HEADINGS
from cc_text_options import TextOptions


Segment = Tuple[str, Optional[str]]


def _trim_lines(parts):
    start, end = 0, len(parts)
    while start < end and parts[start] == ("\n", None):
        start += 1
    while end > start and parts[end - 1] == ("\n", None):
        end -= 1
    return parts[start:end]


def _segments(raw):
    return tuple(iter_rich_segments(raw.replace("\r\n", "\n"), highlight=True))


def _code(tag):
    return tag == "rich_codeblock" or (tag or "").startswith("rich_tok_")


@dataclass(frozen=True)
class ResultBlock:
    role: str
    title: str
    parts: Tuple[Segment, ...]
    options: Optional[TextOptions] = None

    @property
    def text(self):
        return "".join(chunk for chunk, _ in self.parts)

    def check_text(self):
        """Mask code in place. Offsets still refer to the visible, unmodified text."""
        return "".join(
            re.sub(r"[^\n]", " ", chunk) if _code(tag) or tag == "rich_code" else chunk
            for chunk, tag in self.parts)

    def paragraph(self, row):
        """A logical line number, not a screen line. Keep lists and fenced code intact."""
        lines = self.text.split("\n")
        if not 0 <= row < len(lines):
            return ""
        kinds = {}
        line = 0
        for chunk, tag in self.parts:
            last = line + chunk.count("\n")
            if _code(tag):
                for i in range(line, last + 1):
                    kinds[i] = "code"
            elif tag == "rich_bullet":
                kinds[line] = "list"
            line = last

        start = i = 0
        while i < len(lines):
            if lines[i].strip():
                i += 1
                continue
            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            if not kinds.get(i - 1) or kinds[i - 1] != kinds.get(j):
                if row < i:
                    break
                start = j
            i = j
        return "\n".join(lines[start:i]) if row >= start else ""


@dataclass(frozen=True)
class ResultDocument:
    raw: str
    blocks: Tuple[ResultBlock, ...]

    @property
    def primary(self):
        return self.blocks[1 if self.blocks[0].role == "summary" else 0]

    @property
    def multiple(self):
        return len(self.blocks) > 1

    @property
    def text(self):
        return "\n\n".join(
            f"{block.title}\n{block.text}" if block.title else block.text
            for block in self.blocks)

    @classmethod
    def from_response(cls, raw, *, summarized=False):
        parts = _segments(raw)
        if summarized:
            # Only the requested, unambiguous pair of actual Markdown headings
            # identifies a summary. Literal titles, including code, never split.
            heads = [i for i, (_, tag) in enumerate(parts) if tag == "rich_h2"]
            if len(heads) == 2 and heads[0] == 0:
                pos = heads[1]
                pair = parts[0][0], parts[pos][0]
                if pair in SUMMARY_HEADINGS.values():
                    summary = ResultBlock("summary", pair[0], _trim_lines(parts[1:pos]))
                    body = ResultBlock("translation", pair[1], _trim_lines(parts[pos + 1:]))
                    if summary.text.strip() and body.text.strip():
                        return cls(raw, (summary, body))
        role = "unstructured" if summarized else "translation"
        return cls(raw, (ResultBlock(role, "", parts),))

    def append(self, title, addition, divider, *, options=None):
        # An appended response is one version, even when it contains headings
        # identical to those of previous versions. Never re-parse the joined card.
        block = ResultBlock("version", title, _segments(addition), options)
        return ResultDocument(self.raw + divider + addition, (*self.blocks, block))
