"""Tiny markdown → styled-segments renderer for the curses transcript pane.

Why this exists: messages from Copilot/agent transcripts are markdown. Rendering
them as plain text leaves ``` fences, **bold**, # headers, etc. visible. This
module converts a message string into "logical lines" of styled segments that
the TUI can paint with curses attributes — without adding any dependency.

A "segment" is `(text, style)` where `style` is one of:
    "text", "bold", "header", "code", "inline_code",
    "quote", "bullet", "link_text", "rule"

A "logical line" is a `list[Segment]`. An empty list represents a blank line.

The caller is responsible for mapping styles → curses attributes and for
choosing widths. `wrap_segments()` provides segment-aware word wrap.
"""
from __future__ import annotations

import re
from typing import Iterable

Segment = tuple[str, str]
Line = list[Segment]

_FENCE_RE = re.compile(r"^\s*(```+|~~~+)\s*([^\s`~]*)\s*$")
_HR_RE = re.compile(r"^\s*([-*_])\s*(?:\1\s*){2,}$")
_HEADER_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_BULLET_RE = re.compile(r"^(\s*)([-*+])\s+(.*)$")
_ORDERED_RE = re.compile(r"^(\s*)(\d+\.)\s+(.*)$")
_QUOTE_RE = re.compile(r"^\s*>\s?(.*)$")

# Inline patterns. Order matters: match links before inline code/bold so we
# don't tokenize `code` inside link text. We process inline spans by repeated
# scanning so nested cases degrade gracefully (we don't try to be perfect).
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_BOLD_RE = re.compile(r"(\*\*|__)(.+?)\1")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")


# Placeholder sentinels for link extraction. We use Unicode private-use
# characters so they (a) won't appear in normal message text, (b) won't be
# matched by the inline-code or bold regexes, and (c) are still printable
# strings (no NUL) — a stray sentinel that fails to round-trip is gracefully
# scrubbed by `_sanitize` rather than crashing curses' addnstr.
_LINK_OPEN = "\ue000"
_LINK_CLOSE = "\ue001"

# Control chars (except \t which we keep visible) that curses.addnstr rejects
# with "embedded null character" or renders as garbage. Stripped from every
# emitted segment so a malformed transcript can never crash the pane.
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\ue000-\ue00f]")


def _sanitize(s: str) -> str:
    """Strip control chars and stray placeholder sentinels from segment text."""
    return _CTRL_RE.sub("", s)


def render(text: str) -> list[Line]:
    """Convert a markdown message into a list of styled logical lines.

    Blank input lines map to an empty segment list (the caller treats those as
    visual gaps). Fenced code blocks are emitted as `code`-styled lines with no
    further inline processing; the fence delimiters themselves are replaced
    with a faint `── lang ──` rule so users see where a block begins/ends.

    All emitted segment text is sanitized to strip NULs and other control
    chars, so a transcript carrying junk bytes won't crash curses.
    """
    lines = (text or "").splitlines()
    out: list[Line] = []
    in_code = False
    code_lang = ""

    for raw in lines:
        if in_code:
            m = _FENCE_RE.match(raw)
            if m:
                # Closing fence → emit a trailing rule, exit code mode.
                out.append([("──────────", "rule")])
                in_code = False
                code_lang = ""
                continue
            # Verbatim code line. Preserve original spacing/tabs but scrub
            # control bytes that curses can't render.
            out.append([(_sanitize(raw), "code")])
            continue

        m = _FENCE_RE.match(raw)
        if m:
            in_code = True
            code_lang = _sanitize(m.group(2) or "")
            label = f"── {code_lang} " if code_lang else "── code "
            out.append([(label + "─" * 6, "rule")])
            continue

        if not raw.strip():
            out.append([])
            continue

        if _HR_RE.match(raw):
            out.append([("─" * 20, "rule")])
            continue

        m = _HEADER_RE.match(raw)
        if m:
            level = len(m.group(1))
            body = m.group(2)
            prefix = "#" * level + " " if level > 2 else ""
            # H1/H2 get uppercased for extra emphasis; deeper headers keep case.
            shown = body.upper() if level <= 2 else body
            out.append([(_sanitize(prefix + shown), "header")])
            continue

        m = _QUOTE_RE.match(raw)
        if m:
            inner = _inline_segments(m.group(1))
            out.append([("│ ", "quote"), *inner])
            continue

        m = _BULLET_RE.match(raw)
        if m:
            indent, _marker, rest = m.group(1), m.group(2), m.group(3)
            inner = _inline_segments(rest)
            out.append([(f"{indent}• ", "bullet"), *inner])
            continue

        m = _ORDERED_RE.match(raw)
        if m:
            indent, marker, rest = m.group(1), m.group(2), m.group(3)
            inner = _inline_segments(rest)
            out.append([(f"{indent}{marker} ", "bullet"), *inner])
            continue

        out.append(_inline_segments(raw))

    # If the message ended mid-fence, flush remaining buffer cleanly with a rule.
    if in_code:
        out.append([("──────────", "rule")])

    return out


def _inline_segments(s: str) -> Line:
    """Tokenize a single line into segments using inline markdown rules.

    Strategy: handle links first (they can contain spaces/punctuation), then
    walk the remaining text once, splitting on inline-code backticks and bold
    delimiters. We don't attempt nested emphasis — just good-enough.
    """
    if not s:
        return [("", "text")]

    # Step 1: extract links into placeholders so their text isn't re-split.
    # Sentinels are private-use Unicode so they survive the bold/code passes
    # without being matched, and won't collide with normal text.
    placeholders: list[Line] = []
    def _link_sub(m: re.Match) -> str:
        idx = len(placeholders)
        placeholders.append([
            (m.group(1), "link_text"),
            (f" ({m.group(2)})", "text"),
        ])
        return f"{_LINK_OPEN}{idx}{_LINK_CLOSE}"
    s2 = _LINK_RE.sub(_link_sub, s)

    # Step 2: split by inline code spans (single backticks).
    parts: Line = []
    pos = 0
    for m in _INLINE_CODE_RE.finditer(s2):
        if m.start() > pos:
            parts.extend(_split_bold(s2[pos:m.start()]))
        parts.append((m.group(1), "inline_code"))
        pos = m.end()
    if pos < len(s2):
        parts.extend(_split_bold(s2[pos:]))

    # Step 3: re-expand link placeholders.
    expanded: Line = []
    for text, style in parts:
        if style != "text" or _LINK_OPEN not in text:
            expanded.append((text, style))
            continue
        # Walk this text segment, swapping placeholders for their segments.
        i = 0
        buf = ""
        while i < len(text):
            if text[i] == _LINK_OPEN:
                end = text.find(_LINK_CLOSE, i + 1)
                if end != -1 and text[i + 1: end].isdigit():
                    if buf:
                        expanded.append((buf, "text"))
                        buf = ""
                    idx = int(text[i + 1: end])
                    expanded.extend(placeholders[idx])
                    i = end + 1
                    continue
            buf += text[i]
            i += 1
        if buf:
            expanded.append((buf, "text"))

    # Final guard: scrub any stray control chars / orphan sentinels so the
    # caller can hand text directly to curses without further checks.
    cleaned: Line = []
    for text, style in expanded:
        clean = _sanitize(text)
        if clean:
            cleaned.append((clean, style))
    return cleaned or [("", "text")]


def _split_bold(s: str) -> Line:
    """Split a string on `**bold**` / `__bold__` runs."""
    if not s:
        return []
    out: Line = []
    pos = 0
    for m in _BOLD_RE.finditer(s):
        if m.start() > pos:
            out.append((s[pos:m.start()], "text"))
        out.append((m.group(2), "bold"))
        pos = m.end()
    if pos < len(s):
        out.append((s[pos:], "text"))
    return out


def wrap_segments(segs: Line, width: int, *, hard: bool = False) -> list[Line]:
    """Word-wrap a segment list to `width` columns, preserving styles.

    Word breaks happen on whitespace inside any text-bearing segment. Each
    output line is a fresh segment list. With `hard=True`, no word breaking is
    attempted — segments are split mid-token at exact `width` boundaries
    (used for code lines so indentation/structure survives).
    """
    if width <= 0 or not segs:
        return [segs] if segs else [[]]

    if hard:
        return _hard_wrap(segs, width)

    out: list[Line] = []
    cur: Line = []
    cur_len = 0

    def flush() -> None:
        nonlocal cur, cur_len
        # Drop a trailing pure-whitespace text segment for clean right edges.
        while cur and cur[-1][1] == "text" and cur[-1][0].strip() == "":
            cur.pop()
        out.append(cur)
        cur = []
        cur_len = 0

    for text, style in segs:
        if not text:
            continue
        # Tokenize on whitespace runs but keep the whitespace as its own token
        # so we can decide whether to drop it at line breaks.
        tokens = re.split(r"(\s+)", text)
        for tok in tokens:
            if not tok:
                continue
            tlen = len(tok)
            if tlen <= width - cur_len:
                cur.append((tok, style))
                cur_len += tlen
                continue
            # Doesn't fit. If it's whitespace, just break the line and skip it.
            if tok.isspace():
                flush()
                continue
            # Word longer than remaining space: break line first if we have
            # content, then place the word (hard-splitting if it exceeds width).
            if cur_len > 0:
                flush()
            while len(tok) > width:
                cur.append((tok[:width], style))
                cur_len = width
                flush()
                tok = tok[width:]
            if tok:
                cur.append((tok, style))
                cur_len = len(tok)

    if cur:
        flush()
    return [_coalesce(line) for line in out] or [[]]


def _coalesce(line: Line) -> Line:
    """Merge adjacent segments that share a style. Keeps draw-time addnstr
    calls minimal and lets substring tests see whole sentences."""
    out: Line = []
    for text, style in line:
        if out and out[-1][1] == style:
            out[-1] = (out[-1][0] + text, style)
        else:
            out.append((text, style))
    return out


def _hard_wrap(segs: Line, width: int) -> list[Line]:
    """Fixed-width split for code lines: no word breaks, hard-clip on width."""
    out: list[Line] = []
    cur: Line = []
    cur_len = 0
    for text, style in segs:
        i = 0
        while i < len(text):
            room = width - cur_len
            if room <= 0:
                out.append(cur)
                cur, cur_len = [], 0
                room = width
            chunk = text[i: i + room]
            cur.append((chunk, style))
            cur_len += len(chunk)
            i += len(chunk)
    if cur:
        out.append(cur)
    return [_coalesce(line) for line in out] or [[]]


def line_text(segs: Iterable[Segment]) -> str:
    """Concatenate the visible text of a segment list (handy for tests/UIs)."""
    return "".join(t for t, _ in segs)
