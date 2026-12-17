"""Notion rich text and Markdown.

Notion stores text as segments `[text]` or `[text, decorations]`, each decoration
`[code]` or `[code, argument]`. Bold, italic, code, strikethrough and links are
written as Markdown. Nothing else can be, so it is kept by the text the Markdown
shows for it, which must still occur exactly once after an edit:

- A comment's mark (`m`) and a highlight (`h`) cover text, and the Markdown
  shows the text.
- A mention of a person, page or date, or an equation, is an atom: a placeholder
  character with the decoration. The Markdown shows a name for it, such as
  `@Dan Davison`, and an edit puts the atom back in place of the name.
"""

import itertools
import json
from collections.abc import Callable
from dataclasses import dataclass

Segment = tuple[str, frozenset[tuple[str, str]]]  # text, {(code, argument)}

MARKDOWN_CODES = {"b", "i", "c", "s", "a"}
KEPT_CODES = {"m", "h"}
ESCAPED = set("\\*`[]~")


class Unrepresentable(Exception):
    pass


@dataclass(frozen=True)
class KeptSpan:
    """Text covered by decorations that Markdown can't hold. For an atom, `text`
    is its name, and `atom` the placeholder that replaces it."""

    text: str
    decorations: frozenset[tuple[str, str]]
    atom: str | None = None


# The name the Markdown shows for an atom's decoration, or None if it has none.
Names = Callable[[str, str], str | None]


def is_atom(decos: frozenset[tuple[str, str]]) -> bool:
    return any(c not in MARKDOWN_CODES | KEPT_CODES for c, _ in decos)


def atom_name(decos: frozenset[tuple[str, str]], names: Names) -> str:
    atoms = [(c, a) for c, a in decos if c not in MARKDOWN_CODES | KEPT_CODES]
    if len(atoms) != 1:
        raise Unrepresentable(f"decorations {sorted(c for c, _ in atoms)}")
    name = names(*atoms[0])
    if not name:
        raise Unrepresentable(f"a {atoms[0][0]!r} decoration delta-notion can't name")
    return name


def visible(segments: list[Segment], names: Names) -> list[Segment]:
    """The text as the Markdown shows it: atoms as their names, without the
    decorations Markdown can't hold."""
    out: list[Segment] = []
    for text, decos in segments:
        shown = frozenset(d for d in decos if d[0] in MARKDOWN_CODES)
        append(out, atom_name(decos, names) if is_atom(decos) else text, shown)
    return out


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
            rest = d[1:]
            if not rest:
                arg = ""
            elif len(rest) == 1 and isinstance(rest[0], str):
                arg = rest[0]
            else:
                arg = JSON + json.dumps(rest, sort_keys=True)
            decos.add((d[0], arg))
        append(out, text, frozenset(decos))
    return out


# Marks the arguments of a decoration that has more than one, or one that isn't
# a string, as JSON, so that every one is kept exactly.
JSON = "\x00json:"


def arguments(a: str) -> list[object]:
    if a.startswith(JSON):
        return json.loads(a.removeprefix(JSON))
    return [a] if a else []


def to_notion(segments: list[Segment]) -> list[list[object]]:
    out: list[list[object]] = []
    for text, decos in segments:
        if decos:
            out.append([text, [[c, *arguments(a)] for c, a in sorted(decos)]])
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


def kept_spans(segments: list[Segment], names: Names) -> list[KeptSpan]:
    spans: list[KeptSpan] = []
    for text, decos in segments:
        if is_atom(decos):
            spans.append(KeptSpan(atom_name(decos, names), decos, atom=text))
            continue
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
    which must occur exactly once in the new text; then put back each atom in
    place of its name."""
    for span in sorted(spans, key=lambda s: s.atom is not None):
        text = plain(segments)
        count = text.count(span.text)
        if count != 1:
            raise LostSpan(span, count)
        start = text.index(span.text)
        end = start + len(span.text)
        if span.atom is None:
            segments = decorate_range(segments, start, end, span)
        else:
            segments = replace_range(segments, start, end, span)
    return segments


def replace_range(
    segments: list[Segment], start: int, end: int, span: KeptSpan
) -> list[Segment]:
    assert span.atom is not None
    out: list[Segment] = []
    pos = 0
    for text, decos in segments:
        a, b = pos, pos + len(text)
        if b <= start or a >= end:
            append(out, text, decos)
        else:
            append(out, text[: max(0, start - a)], decos)
            if a <= start:
                out.append((span.atom, span.decorations))
            append(out, text[max(0, end - a) :], decos)
        pos = b
    return out


class LostSpan(Exception):
    def __init__(self, span: KeptSpan, count: int) -> None:
        self.span = span
        self.count = count
        what = "no longer occurs" if count == 0 else f"occurs {count} times"
        kind = "the mention" if span.atom is not None else "the text"
        super().__init__(f"{kind} {span.text!r} {what}")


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
