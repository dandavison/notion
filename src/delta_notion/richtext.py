"""Notion rich text and Markdown.

Notion stores text as segments `[text]` or `[text, decorations]`, each decoration
`[code]` or `[code, argument]`. Bold, italic, code, strikethrough and links are
written as Markdown. A comment's mark (`m`) and a highlight (`h`) can't be
written in Markdown, so they are left out of it and kept by the text they cover:
an edit keeps them only if that text still occurs exactly once. Text with any
other decoration (mentions, dates, equations) can't be edited.
"""

import itertools
from dataclasses import dataclass

Segment = tuple[str, frozenset[tuple[str, str]]]  # text, {(code, argument)}

MARKDOWN_CODES = {"b", "i", "c", "s", "a"}
KEPT_CODES = {"m", "h"}
ESCAPED = set("\\*`[]~")


class Unrepresentable(Exception):
    pass


@dataclass(frozen=True)
class KeptSpan:
    """Text covered by decorations that Markdown can't hold."""

    text: str
    decorations: frozenset[tuple[str, str]]


def from_notion(title: object) -> list[Segment]:
    """Normalized segments: adjacent segments with equal decorations are merged,
    and empty ones dropped."""
    out: list[Segment] = []
    if title is None:
        return out
    if not isinstance(title, list):
        raise Unrepresentable(f"rich text is not a list: {title!r}")
    for seg in title:
        if not seg:
            continue
        text = seg[0]
        decos: set[tuple[str, str]] = set()
        for d in seg[1] if len(seg) > 1 else []:
            if not d:
                continue
            arg = d[1] if len(d) > 1 else ""
            if not isinstance(arg, str):
                raise Unrepresentable(f"decoration {d[0]!r} has argument {arg!r}")
            decos.add((d[0], arg))
        append(out, text, frozenset(decos))
    return out


def to_notion(segments: list[Segment]) -> list[list[object]]:
    out: list[list[object]] = []
    for text, decos in segments:
        if decos:
            out.append([text, [[c, a] if a else [c] for c, a in sorted(decos)]])
        else:
            out.append([text])
    return out


def append(out: list[Segment], text: str, decos: frozenset[tuple[str, str]]) -> None:
    if not text:
        return
    if out and out[-1][1] == decos:
        out[-1] = (out[-1][0] + text, decos)
    else:
        out.append((text, decos))


def plain(segments: list[Segment]) -> str:
    return "".join(t for t, _ in segments)


def kept_spans(segments: list[Segment]) -> list[KeptSpan]:
    spans: list[KeptSpan] = []
    for text, decos in segments:
        kept = frozenset(d for d in decos if d[0] in KEPT_CODES)
        if kept:
            spans.append(KeptSpan(text, kept))
    return spans


def to_markdown(segments: list[Segment]) -> str:
    """Raise Unrepresentable if the text can't be written so that
    `from_markdown` reads it back."""
    out = []
    for text, decos in segments:
        codes = {c for c, _ in decos}
        if other := codes - MARKDOWN_CODES - KEPT_CODES:
            raise Unrepresentable(f"decorations {sorted(other)}")
        if "c" in codes:
            if "`" in text:
                raise Unrepresentable("code containing a backtick")
            s = f"`{text}`"
        else:
            s = "".join("\\" + ch if ch in ESCAPED else ch for ch in text)
        if "s" in codes:
            s = f"~~{s}~~"
        if "i" in codes:
            s = f"*{s}*"
        if "b" in codes:
            s = f"**{s}**"
        for c, a in decos:
            if c == "a":
                if ")" in a or " " in a:
                    raise Unrepresentable(f"link {a!r}")
                s = f"[{s}]({a})"
        out.append(s)
    md = "".join(out)
    if from_markdown(md) != [
        (t, frozenset(d for d in ds if d[0] in MARKDOWN_CODES))
        for t, ds in segments_without_kept(segments)
    ]:
        raise Unrepresentable(f"text that Markdown reads differently: {md!r}")
    return md


def segments_without_kept(segments: list[Segment]) -> list[Segment]:
    out: list[Segment] = []
    for text, decos in segments:
        append(out, text, frozenset(d for d in decos if d[0] not in KEPT_CODES))
    return out


def from_markdown(md: str) -> list[Segment]:
    out: list[Segment] = []
    parse_into(md, frozenset(), out)
    return out


def parse_into(md: str, decos: frozenset[tuple[str, str]], out: list[Segment]) -> None:
    i = 0
    text: list[str] = []

    def flush() -> None:
        append(out, "".join(text), decos)
        text.clear()

    while i < len(md):
        ch = md[i]
        if ch == "\\" and i + 1 < len(md) and md[i + 1] in ESCAPED:
            text.append(md[i + 1])
            i += 2
        elif ch == "`":
            end = md.find("`", i + 1)
            if end == -1:
                raise Unrepresentable("unclosed `")
            flush()
            append(out, md[i + 1 : end], decos | {("c", "")})
            i = end + 1
        elif md.startswith("**", i):
            end = find_closing(md, "**", i + 2)
            flush()
            parse_into(md[i + 2 : end], decos | {("b", "")}, out)
            i = end + 2
        elif md.startswith("~~", i):
            end = find_closing(md, "~~", i + 2)
            flush()
            parse_into(md[i + 2 : end], decos | {("s", "")}, out)
            i = end + 2
        elif ch == "*":
            end = find_closing(md, "*", i + 1)
            flush()
            parse_into(md[i + 1 : end], decos | {("i", "")}, out)
            i = end + 1
        elif ch == "[":
            close = find_closing(md, "]", i + 1)
            if not md.startswith("(", close + 1):
                raise Unrepresentable("[ without a link: write \\[")
            url_end = md.find(")", close + 2)
            if url_end == -1:
                raise Unrepresentable("unclosed link")
            flush()
            parse_into(md[i + 1 : close], decos | {("a", md[close + 2 : url_end])}, out)
            i = url_end + 1
        elif ch in "]~":
            raise Unrepresentable(f"unescaped {ch}: write \\{ch}")
        else:
            text.append(ch)
            i += 1
    flush()


def find_closing(md: str, delim: str, start: int) -> int:
    """The next unescaped `delim` outside code, at or after `start`."""
    i = start
    while i < len(md):
        if md[i] == "\\":
            i += 2
            continue
        if md[i] == "`":
            end = md.find("`", i + 1)
            if end == -1:
                break
            i = end + 1
            continue
        if md.startswith(delim, i) and (delim != "*" or not md.startswith("**", i)):
            return i
        if delim == "*" and md.startswith("**", i):
            i += 2
            continue
        i += 1
    raise Unrepresentable(f"unclosed {delim}")


def with_kept_spans(segments: list[Segment], spans: list[KeptSpan]) -> list[Segment]:
    """Put back the decorations Markdown can't hold, on the text they covered,
    which must occur exactly once in the new text and not across a change of
    decoration."""
    for span in spans:
        text = plain(segments)
        count = text.count(span.text)
        if count != 1:
            raise LostSpan(span, count)
        start = text.index(span.text)
        segments = decorate_range(segments, start, start + len(span.text), span)
    return segments


class LostSpan(Exception):
    def __init__(self, span: KeptSpan, count: int) -> None:
        self.span = span
        self.count = count
        what = "no longer occurs" if count == 0 else f"occurs {count} times"
        super().__init__(f"the text {span.text!r} {what}")


def decorate_range(
    segments: list[Segment], start: int, end: int, span: KeptSpan
) -> list[Segment]:
    out: list[Segment] = []
    pos = 0
    for text, decos in segments:
        a, b = pos, pos + len(text)
        cuts = sorted({a, b, max(a, min(b, start)), max(a, min(b, end))})
        for x, y in itertools.pairwise(cuts):
            piece = text[x - a : y - a]
            inside = start <= x and y <= end
            append(out, piece, decos | span.decorations if inside else decos)
        pos = b
    return out
