"""Markdown-lite rich-text rendering for CC Translate result popups.

Translation output is plain text, but the model (in dictionary / code modes)
can emit light markdown, and even plain translations often carry `inline code`
or URLs. We parse a small, safe subset into (text, tag) segments that a
tk.Text renders with per-tag colour/font. The parser is deliberately
stream-safe: an unclosed marker is left as literal text.

Public API used by translator.pyw:
  iter_rich_segments(message, highlight=False) -> list[(str, str|None)]
  highlight_code(code, lang=None)              -> list[(str, str)] | None
  _PYGMENTS_OK                                 bool: True when Pygments is present
"""

import base64
import json
import re

INSTANT_RESULT_MARKER = "[[cc-instant]]"
SOURCE_DETAILS_PREFIX = "[[cc-sources:"
MORE_SENSES_PREFIX = "[[cc-more:"
PRONUNCIATION_PREFIX = "[[cc-pron:"


def encode_source_details(details):
    raw = json.dumps(
        details, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    payload = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return SOURCE_DETAILS_PREFIX + payload + "]]"


def decode_source_details(marker):
    if not (marker.startswith(SOURCE_DETAILS_PREFIX)
            and marker.endswith("]]")):
        return []
    payload = marker[len(SOURCE_DETAILS_PREFIX):-2]
    try:
        raw = base64.urlsafe_b64decode(
            payload + "=" * (-len(payload) % 4))
        details = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        return []
    if not isinstance(details, list):
        return []
    return [
        item for item in details
        if isinstance(item, dict)
        and all(isinstance(item.get(key), str)
                for key in ("id", "label", "version", "license"))
    ]


def encode_more_senses(count, expanded_text=""):
    payload = ""
    if expanded_text:
        payload = ":" + base64.urlsafe_b64encode(
            expanded_text.encode("utf-8")).decode("ascii").rstrip("=")
    return "%s%d%s]]" % (
        MORE_SENSES_PREFIX, max(0, int(count)), payload)


def decode_more_senses(marker):
    if not (marker.startswith(MORE_SENSES_PREFIX) and marker.endswith("]]")):
        return 0
    try:
        count = marker[len(MORE_SENSES_PREFIX):-2].split(":", 1)[0]
        return max(0, int(count))
    except ValueError:
        return 0


def decode_more_senses_text(marker):
    if not (marker.startswith(MORE_SENSES_PREFIX) and marker.endswith("]]")):
        return ""
    content = marker[len(MORE_SENSES_PREFIX):-2]
    if ":" not in content:
        return ""
    payload = content.split(":", 1)[1]
    try:
        raw = base64.urlsafe_b64decode(
            payload + "=" * (-len(payload) % 4))
        return raw.decode("utf-8")
    except (ValueError, UnicodeError):
        return ""


def encode_pronunciation(text):
    payload = base64.urlsafe_b64encode(
        (text or "").encode("utf-8")).decode("ascii").rstrip("=")
    return PRONUNCIATION_PREFIX + payload + "]]"


def decode_pronunciation(marker):
    if not (marker.startswith(PRONUNCIATION_PREFIX)
            and marker.endswith("]]")):
        return ""
    payload = marker[len(PRONUNCIATION_PREFIX):-2]
    try:
        raw = base64.urlsafe_b64decode(
            payload + "=" * (-len(payload) % 4))
        return raw.decode("utf-8")
    except (ValueError, UnicodeError):
        return ""

# Pygments is optional — provides syntax-highlighting inside fenced code blocks.
# When absent the renderer falls back to single-colour code style with no crash.
try:
    from pygments import lex as _pyg_lex
    from pygments.lexers import get_lexer_by_name as _pyg_get_lexer, guess_lexer as _pyg_guess
    from pygments.token import Token as _PygToken
    from pygments.util import ClassNotFound as _PygClassNotFound
    _PYGMENTS_OK = True
except Exception:
    _PYGMENTS_OK = False
    _PygToken = None

# ---------------------------------------------------------------------------
# Inline span parser
# ---------------------------------------------------------------------------
_INLINE_RE = re.compile(
    r"(?P<code>`[^`\n]+`)"
    r"|(?P<bold>\*\*[^\n]+?\*\*)"
    r"|(?P<italic>(?<![\w*])\*[^*\n]+?\*(?![\w*])"
    r"|(?<![\w_])_[^_\n]+?_(?![\w_]))"
    r"|(?P<url>https?://[^\s)\]}>]+)"
)


def _iter_inline_segments(text):
    """Yield (text, tag) tuples for one line's inline markdown-lite spans."""
    pos = 0
    for m in _INLINE_RE.finditer(text):
        if m.start() > pos:
            yield (text[pos:m.start()], None)
        kind = m.lastgroup
        s = m.group()
        if kind == "code":
            yield (s[1:-1], "rich_code")
        elif kind == "bold":
            yield (s[2:-2], "rich_bold")
        elif kind == "italic":
            yield (s[1:-1], "rich_italic")
        elif kind == "url":
            yield (s, "rich_url")
        pos = m.end()
    if pos < len(text):
        yield (text[pos:], None)


# ---------------------------------------------------------------------------
# Pygments syntax highlighting
# ---------------------------------------------------------------------------

def _pyg_token_tag(ttype):
    """Map a Pygments token type to one of our tk.Text tag names."""
    if ttype in _PygToken.Comment:
        return "rich_tok_comment"
    if ttype in _PygToken.Keyword:
        return "rich_tok_keyword"
    if ttype in _PygToken.Name.Function or ttype in _PygToken.Name.Class:
        return "rich_tok_func"
    if ttype in _PygToken.String:
        return "rich_tok_string"
    if ttype in _PygToken.Number:
        return "rich_tok_number"
    if ttype in _PygToken.Operator:
        return "rich_tok_operator"
    if ttype in _PygToken.Name:
        return "rich_tok_ident"
    return "rich_codeblock"


def highlight_code(code, lang=None):
    """Return [(text, tag)] segments for a code block using Pygments, or None if
    Pygments is unavailable / can't lex it (caller then falls back to a single
    colour). Called only on the final frame, never on the streaming hot path."""
    if not _PYGMENTS_OK or not code:
        return None
    try:
        lexer = None
        if lang:
            try:
                lexer = _pyg_get_lexer(lang)
            except _PygClassNotFound:
                lexer = None
        if lexer is None:
            try:
                lexer = _pyg_guess(code)
            except Exception:
                lexer = None
        if lexer is None:
            return None
        out = []
        for ttype, val in _pyg_lex(code, lexer):
            if val:
                out.append((val, _pyg_token_tag(ttype)))
        return out or None
    except Exception:
        return None


def _flush_highlighted_fence(segs, fence_lines, lang):
    """Append a finished fenced code block to segs, syntax-highlighted when
    possible, otherwise as literal single-colour code lines."""
    code = "\n".join(fence_lines)
    toks = highlight_code(code, lang)
    # Some lexers add a newline or strip blank lines. Colour must not change
    # the text a user copies, including within an individually copied section.
    if toks and "".join(s for s, _ in toks) == code + "\n":
        last, tag = toks.pop()
        if last[:-1]:
            toks.append((last[:-1], tag))
    if toks and "".join(s for s, _ in toks) == code:
        segs.extend(toks)
        segs.append(("\n", None))
    else:
        for ln in fence_lines:
            segs.append((ln, "rich_codeblock"))
            segs.append(("\n", None))


# ---------------------------------------------------------------------------
# Block-level + inline combined parser
# ---------------------------------------------------------------------------
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
# A list item: optional indent, a -, *, + or "N." marker, then whitespace and
# (possibly empty) content. Kept permissive so a marker whose text the model
# put on the FOLLOWING line still matches (content group is then empty).
_BULLET_RE = re.compile(
    r"^(\s*)(?:(\d+[.)])|[-*+•●◦▪▫‣·])(?:\s+(.*)|\s*)$")


def _is_block_start(line):
    """True if `line` begins a NEW block (heading, list item or code fence), so
    it must not be absorbed as the continuation of an empty bullet marker."""
    return bool(
        _HEADING_RE.match(line)
        or _BULLET_RE.match(line)
        or line.lstrip().startswith("```"))


def iter_rich_segments(message, highlight=False):
    """Parse markdown-lite text into a flat list of (text, tag) segments,
    including the newlines between lines. tag is a tk.Text tag name or None
    (plain). Handles fenced code blocks, ATX headings, bullet/numbered lists,
    and the inline spans from _iter_inline_segments.

    When highlight=True (final frames only), closed fenced code blocks are
    syntax-highlighted with Pygments. When highlight=False (streaming), code is
    rendered line-by-line in a single colour so partial blocks appear instantly
    and no lexer runs on the hot path."""
    segs = []
    lines = message.split("\n")
    in_fence = False
    fence_lang = None
    fence_lines = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped = line.lstrip()
        if (not in_fence and stripped.startswith(SOURCE_DETAILS_PREFIX)
                and stripped.endswith("]]")):
            if decode_source_details(stripped):
                segs.append((stripped, "rich_sources_button"))
                segs.append(("\n", None))
            i += 1
            continue
        if (not in_fence and stripped.startswith(MORE_SENSES_PREFIX)
                and stripped.endswith("]]")):
            if decode_more_senses(stripped):
                segs.append((stripped, "rich_more_senses"))
                segs.append(("\n", None))
            i += 1
            continue
        if (not in_fence and stripped.startswith(PRONUNCIATION_PREFIX)
                and stripped.endswith("]]")):
            pronunciation = decode_pronunciation(stripped)
            if pronunciation:
                segs.append((pronunciation, "rich_pronunciation"))
                segs.append(("\n", None))
            i += 1
            continue
        if stripped.startswith("```"):
            if highlight:
                if not in_fence:
                    in_fence = True
                    fence_lang = stripped[3:].strip() or None
                    fence_lines = []
                else:
                    _flush_highlighted_fence(segs, fence_lines, fence_lang)
                    in_fence = False
                    fence_lang = None
                    fence_lines = []
            else:
                # Toggle a fenced code block; the fence line isn't rendered.
                in_fence = not in_fence
            i += 1
            continue
        if in_fence:
            if highlight:
                fence_lines.append(line)
            else:
                segs.append((line, "rich_codeblock"))
                segs.append(("\n", None))
            i += 1
            continue
        m = _HEADING_RE.match(line)
        if m:
            level = min(len(m.group(1)), 3)
            heading = m.group(2)
            if heading.startswith(INSTANT_RESULT_MARKER):
                heading = heading[len(INSTANT_RESULT_MARKER):].lstrip()
                segs.append(("", "rich_instant_badge"))
                segs.append((heading, f"rich_h{level}"))
            elif heading.endswith(INSTANT_RESULT_MARKER):
                heading = heading[:-len(INSTANT_RESULT_MARKER)].rstrip()
                segs.append((heading, f"rich_h{level}"))
                segs.append(("", "rich_instant_badge"))
            else:
                segs.append((heading, f"rich_h{level}"))
            segs.append(("\n", None))
            i += 1
            continue
        m = _BULLET_RE.match(line)
        if m:
            indent, number, content = m.group(1), m.group(2), (m.group(3) or "")
            if number:
                # Preserve the source numbering, including jumps, indentation and
                # blank items. A reference to step 7 must still mean step 7.
                prefix = line[:-len(content)] if content else line
                segs.append((prefix, "rich_bullet"))
                segs.extend(_iter_inline_segments(content))
                segs.append(("\n", None))
                i += 1
                continue
            if content.strip() == "":
                # The model emitted a bare marker ("- ") and put the item's
                # text on the FOLLOWING line(s) with no marker — sometimes even
                # separated by one or more BLANK lines. Rendered as-is that
                # either orphans the text on a plain, un-indented line below the
                # bullet, or (worse) leaves a lone "•" on its own line. Skip any
                # intervening blank lines, then absorb the run of plain
                # continuation line(s) — up to the next blank line or new block —
                # so the bullet reads as one normal item.
                j = i + 1
                while j < n and lines[j].strip() == "":
                    j += 1
                parts = []
                while j < n and lines[j].strip() != "" and not _is_block_start(
                        lines[j]):
                    parts.append(lines[j].strip())
                    j += 1
                content = "".join(parts)
                i = j
                if content == "":
                    # A genuinely empty marker (only blanks / a new block
                    # follows): drop it rather than render a lone bullet dot.
                    continue
            else:
                i += 1
            segs.append((indent + "•  ", "rich_bullet"))
            segs.extend(_iter_inline_segments(content))
            segs.append(("\n", None))
            continue
        segs.extend(_iter_inline_segments(line))
        segs.append(("\n", None))
        i += 1
    # An unterminated fence (still streaming, or malformed) renders literally.
    if highlight and in_fence and fence_lines:
        for ln in fence_lines:
            segs.append((ln, "rich_codeblock"))
            segs.append(("\n", None))
    # Drop the trailing newline we always append after the last line.
    if segs and segs[-1] == ("\n", None):
        segs.pop()
    return segs


def source_caption(details):
    """Human-readable attribution in both the history view and the clipboard."""
    labels = []
    for item in details:
        name = " ".join(part for part in (item["label"], item["version"]) if part)
        if item["license"]:
            name += f' ({item["license"]})'
        if name not in labels:
            labels.append(name)
    return "Sources / 来源: " + "; ".join(labels) if labels else ""


def readable_segments(message, *, highlight=False):
    """Present dictionary controls as text on surfaces without embedded widgets."""
    segments = iter_rich_segments(message, highlight=highlight)
    for index, (chunk, tag) in enumerate(segments):
        if tag != "rich_more_senses":
            continue
        expanded = decode_more_senses_text(chunk)
        if expanded:
            full = iter_rich_segments(expanded, highlight=highlight)
            # The expanded entry includes its own attribution. Keep anything
            # following the collapsed entry, e.g. a separate AI explanation.
            tail = segments[index + 1:]
            for offset, part in enumerate(tail):
                if part == ("\n", None):
                    continue
                if part[1] == "rich_sources_button" and part in full:
                    tail = tail[offset + 1:]
                break
            segments = full + tail
        break
    for chunk, tag in segments:
        if tag == "rich_sources_button":
            yield source_caption(decode_source_details(chunk)), "rich_sources_label"
        elif tag not in ("rich_instant_badge", "rich_more_senses"):
            yield chunk, tag
