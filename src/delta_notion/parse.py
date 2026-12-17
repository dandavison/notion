"""Read Markdown back into block content, the inverse of `render.py`."""

import re

from delta_notion import richtext
from delta_notion.render import HEADINGS, LANGUAGES, TITLE, Content, Document
from delta_notion.richtext import Unrepresentable

LEVEL_KIND = {level + 1: kind for kind, level in HEADINGS.items()}


class ParseError(Exception):
    pass


def rich(md: str) -> list[object]:
    try:
        return richtext.to_notion(richtext.from_markdown(md))
    except Unrepresentable as e:
        raise ParseError(str(e)) from e


def dedent(lines: list[str], indent: str) -> list[str]:
    out = []
    for line in lines:
        if line and not line.startswith(indent):
            raise ParseError(f"line {line!r} is not indented by {len(indent)}")
        out.append(line[len(indent) :])
    return out


def own_content(kind: str, lines: list[str], indent: str, old: Content) -> Content:
    """The content of an existing block of `kind` from its own lines."""
    lines = dedent(lines, indent)
    if kind == TITLE:
        if len(lines) != 1 or not lines[0].startswith("# "):
            raise ParseError("the title must be one line starting with `# `")
        return Content(TITLE, rich(lines[0][2:]))
    if kind in ("toggle", "toggle_text", "toggle_heading"):
        if len(lines) != 1:
            raise ParseError("a toggle's <details><summary> must be one line")
        m = re.fullmatch(r"<details><summary>(.*)</summary>", lines[0])
        if not m:
            raise ParseError("a toggle must start with <details><summary>…</summary>")
        summary = m.group(1)
        if kind == "toggle_heading":
            h = re.fullmatch(rf"<h{old.level}>(.*)</h{old.level}>", summary)
            if not h:
                raise ParseError(f"a toggle heading's summary must be <h{old.level}>…")
            summary = h.group(1)
        return Content(kind, rich(summary), level=old.level)
    if kind in ("code", "d2"):
        fence = "```d2" if kind == "d2" else None
        if len(lines) < 2 or lines[-1] != "```" or not lines[0].startswith("```"):
            raise ParseError("a code block must be fenced with ```")
        if fence and lines[0] != fence:
            raise ParseError("a diagram's fence must stay ```d2")
        source = "\n".join(lines[1:-1])
        if "```" in source:
            raise ParseError("a code block can't contain ```")
        language = old.language
        if kind == "code" and lines[0] != code_fence(old.language):
            language = notion_language(lines[0][3:])
        return Content(kind, [[source]] if source else [], language=language)
    blocks = leaf_blocks(lines)
    if len(blocks) != 1:
        raise ParseError(f"this {kind} block's lines now hold {len(blocks)} blocks")
    new = blocks[0]
    if new.kind != kind:
        raise ParseError(f"this {kind} block's lines now hold a {new.kind} block")
    return new


def code_fence(language: str) -> str:
    from delta_notion.render import FENCE_OF

    return "```" + FENCE_OF.get(language, language.lower().replace(" ", "-"))


def notion_language(fence: str) -> str:
    if fence not in LANGUAGES:
        raise ParseError(
            f"unknown code language {fence!r}; known: {', '.join(sorted(LANGUAGES))}"
        )
    return LANGUAGES[fence]


ITEM = re.compile(r"(- \[([ x])\] |- |\d+\. )(.*)")


def leaf_blocks(lines: list[str]) -> list[Content]:
    """New blocks written in Markdown, without children. Blank lines separate
    paragraphs."""
    out: list[Content] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        if line.startswith(" ") or line.startswith("\t"):
            raise ParseError(
                f"indented line {line!r}: delta-notion can't add nested blocks"
            )
        if line.startswith("```"):
            end = next((j for j in range(i + 1, len(lines)) if lines[j] == "```"), None)
            if end is None:
                raise ParseError("unclosed ```")
            source = "\n".join(lines[i + 1 : end])
            if line == "```d2":
                out.append(Content("d2", [[source]] if source else []))
            else:
                out.append(
                    Content(
                        "code",
                        [[source]] if source else [],
                        language=notion_language(line[3:] or "text"),
                    )
                )
            i = end + 1
            continue
        if m := re.fullmatch(r"(#{2,4}) (.*)", line):
            out.append(Content(LEVEL_KIND[len(m.group(1))], rich(m.group(2))))
        elif line == "---":
            out.append(Content("divider"))
        elif m := ITEM.fullmatch(line):
            marker, check, text = m.groups()
            if check is not None:
                out.append(Content("to_do", rich(text), checked=check == "x"))
            elif marker == "- ":
                out.append(Content("bulleted_list", rich(text)))
            else:
                out.append(Content("numbered_list", rich(text)))
        elif line.startswith("> "):
            quote = []
            while i < len(lines) and lines[i].startswith("> "):
                quote.append(lines[i][2:])
                i += 1
            out.append(Content("quote", rich("\n".join(quote))))
            continue
        elif re.match(r"(<details>|</details>|\||!\[|# )", line):
            raise ParseError(f"delta-notion can't add {line!r}")
        else:
            para = []
            while i < len(lines) and lines[i].strip() and not starts_block(lines[i]):
                para.append(lines[i])
                i += 1
            out.append(Content("text", rich("\n".join(para))))
            continue
        i += 1
    return out


def starts_block(line: str) -> bool:
    return bool(
        re.match(
            r"(```|#{1,4} |---$|- |\d+\. |> |<details>|</details>|\||!\[|\s)", line
        )
    )


def mark_read_only(doc: Document) -> None:
    """Mark read-only each block whose own lines don't read back as its content,
    so that an edit to it can't be applied as written."""
    for view in doc.views.values():
        if view.read_only or view.content is None:
            continue
        lines = doc.lines[view.own_start : view.own_end]
        try:
            ok = own_content(view.kind, lines, view.indent, view.content).key() == (
                view.content.key()
            )
        except ParseError:
            ok = False
        if not ok:
            view.read_only = "its Markdown doesn't read back as the same block"
