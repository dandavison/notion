"""Render a page's blocks as Markdown, recording which lines each block wrote.

A block's own lines are the lines that hold its content; a block with children
also has the lines of its children, and a toggle a closing `</details>` line.
A block that can't be written so that `parse.py` reads it back the same is
rendered as best it can be, and marked read-only with the reason.
"""

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any

from delta_notion import richtext
from delta_notion.api import Record, Tree, page_url
from delta_notion.richtext import Unrepresentable

HEADINGS = {"header": 1, "sub_header": 2, "sub_sub_header": 3}
LIST_KINDS = {"bulleted_list", "numbered_list", "to_do"}
# Notion's code languages, by the fence's info string.
LANGUAGES = {
    "text": "Plain Text",
    "bash": "Bash",
    "c": "C",
    "c++": "C++",
    "css": "CSS",
    "diff": "Diff",
    "go": "Go",
    "html": "HTML",
    "java": "Java",
    "javascript": "JavaScript",
    "json": "JSON",
    "markdown": "Markdown",
    "protobuf": "Protobuf",
    "python": "Python",
    "rust": "Rust",
    "shell": "Shell",
    "sql": "SQL",
    "toml": "TOML",
    "typescript": "TypeScript",
    "yaml": "YAML",
}
FENCE_OF = {v: k for k, v in LANGUAGES.items()}
# Titles of the toggle under a diagram's image that holds its d2 source.
D2_SOURCE_TOGGLES = {"d2 source", "diagram code"}


@dataclass
class Content:
    """What a block holds that the Markdown shows. `title` is Notion rich text."""

    kind: str
    title: list[Any] = field(default_factory=list)
    checked: bool = False
    language: str = ""
    level: int = 0  # heading level, for toggle headings

    def key(self) -> tuple[Any, ...]:
        """Equal for content that renders the same, ignoring comment marks and
        highlights, which the Markdown doesn't show."""
        return (
            self.kind,
            tuple(richtext.segments_without_kept(richtext.from_notion(self.title))),
            self.checked,
            self.language,
            self.level,
        )


@dataclass
class View:
    """A block as rendered. `kind` is the Notion type, or `toggle_heading`,
    `toggle_text`, or `d2` for a diagram: an image (the block `id`) followed by a
    toggle (`toggle_id`) holding its source in a code block (`code_id`)."""

    id: str
    kind: str
    parent: str
    indent: str
    start: int  # first line, including children
    end: int  # after the last line, including children
    own_start: int
    own_end: int
    content: Content | None
    read_only: str = ""  # why it can't be edited
    children: list[str] = field(default_factory=list)
    toggle_id: str = ""
    code_id: str = ""
    child_indent: str = ""


@dataclass
class Document:
    page_id: str
    space_id: str
    url: str
    lines: list[str]
    views: dict[str, View]
    body_start: int  # first line after the frontmatter

    def markdown(self) -> str:
        return "\n".join(self.lines) + "\n"

    def to_json(self) -> dict[str, Any]:
        return {
            "page_id": self.page_id,
            "space_id": self.space_id,
            "url": self.url,
            "markdown": self.markdown(),
            "body_start": self.body_start,
            "views": [asdict(v) for v in self.views.values()],
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "Document":
        views = {}
        for v in data["views"]:
            content = v.pop("content")
            views[v["id"]] = View(**v, content=Content(**content) if content else None)
        return cls(
            data["page_id"],
            data["space_id"],
            data["url"],
            data["markdown"].removesuffix("\n").split("\n"),
            views,
            data["body_start"],
        )


TITLE = "title"  # the View id of the page's title


def render(tree: Tree, url: str, media: dict[str, str] | None = None) -> Document:
    """`media` maps image block ids to the paths their files were saved at."""
    r = Renderer(tree, media or {})
    r.lines += ["---", f"notion-url: {url}", *properties(tree), "---", ""]
    body_start = len(r.lines)
    page = tree.page()
    title_md, reason, title_rt = r.markdown_of(
        (page.get("properties") or {}).get("title") or []
    )
    title_view = View(
        TITLE,
        TITLE,
        "",
        "",
        body_start,
        body_start + 1,
        body_start,
        body_start + 1,
        Content(TITLE, title_rt),
    )
    title_view.read_only = reason
    r.lines.append(f"# {title_md}")
    r.views[TITLE] = title_view
    r.render_children(tree.page_id, "", "")
    while r.lines and r.lines[-1] == "":
        r.lines.pop()
    return Document(tree.page_id, tree.space_id, url, r.lines, r.views, body_start)


class Renderer:
    def __init__(self, tree: Tree, media: dict[str, str]) -> None:
        self.tree = tree
        self.media = media
        self.lines: list[str] = []
        self.views: dict[str, View] = {}

    def markdown_of(self, title: Any) -> tuple[str, str, list[Any]]:
        """Markdown for rich text; why it can't be edited, if it can't; and the
        rich text as the Markdown shows it, which is what a View's Content holds."""
        try:
            shown = richtext.visible(richtext.from_notion(title), names(self.tree))
            return richtext.to_markdown(shown), "", richtext.to_notion(shown)
        except Unrepresentable as e:
            return display(title, self.tree.users), f"it has {e}", title

    def render_children(
        self, parent: str, indent: str, child_indent: str, previous_kind: str = ""
    ) -> list[str]:
        """Render the parent's children. `previous_kind` is the kind of what is
        above the first child: a list item's children follow it with no blank
        line if they are list items too."""
        ids = self.tree.children(parent)
        rendered: list[str] = []
        number = 0
        skip = False
        for n, bid in enumerate(ids):
            if skip:
                skip = False
                continue
            block = self.tree.blocks[bid]
            kind = block.get("type") or ""
            number = number + 1 if kind == "numbered_list" else 0
            if kind == "text" and not title_of(block) and not self.tree.children(bid):
                # An empty paragraph: Notion's spacing, which Markdown can't show.
                view = View(
                    bid,
                    kind,
                    parent,
                    child_indent,
                    len(self.lines),
                    len(self.lines),
                    len(self.lines),
                    len(self.lines),
                    Content(kind),
                    read_only="it is an empty paragraph",
                )
                self.views[bid] = view
                rendered.append(bid)
                continue
            if (
                self.lines
                and self.lines[-1] != ""
                and not (previous_kind in LIST_KINDS and kind in LIST_KINDS)
            ):
                self.lines.append("")
            next_id = ids[n + 1] if n + 1 < len(ids) else None
            if kind == "image" and next_id and self.is_d2_source(next_id):
                self.render_d2(bid, next_id, parent, child_indent)
                skip = True
                previous_kind = "d2"
            else:
                self.render_block(bid, block, parent, child_indent, number)
                previous_kind = kind
            rendered.append(bid)
        return rendered

    def is_d2_source(self, bid: str) -> bool:
        block = self.tree.blocks[bid]
        if block.get("type") != "toggle":
            return False
        if display(title_of(block)).strip() not in D2_SOURCE_TOGGLES:
            return False
        children = self.tree.children(bid)
        return (
            len(children) == 1 and self.tree.blocks[children[0]].get("type") == "code"
        )

    def add(self, indent: str, line: str) -> None:
        self.lines.append(indent + line if line else "")

    def render_d2(
        self, image_id: str, toggle_id: str, parent: str, indent: str
    ) -> None:
        code_id = self.tree.children(toggle_id)[0]
        code = self.tree.blocks[code_id]
        source = display(title_of(code))
        start = len(self.lines)
        self.add(indent, "```d2")
        for line in source.split("\n"):
            self.add(indent, line)
        self.add(indent, "```")
        view = View(
            image_id,
            "d2",
            parent,
            indent,
            start,
            len(self.lines),
            start,
            len(self.lines),
            Content("d2", title_of(code)),
            toggle_id=toggle_id,
            code_id=code_id,
        )
        if "```" in source:
            view.read_only = "its source contains ```"
        self.views[image_id] = view

    def render_block(
        self, bid: str, block: Record, parent: str, indent: str, number: int
    ) -> None:
        kind = block.get("type") or ""
        fmt = block.get("format") or {}
        md, reason, title = self.markdown_of(title_of(block))
        start = len(self.lines)
        content = Content(kind, title)
        child_indent = indent
        toggleable = bool(fmt.get("toggleable")) and kind in (*HEADINGS, "text")
        if toggleable:
            level = HEADINGS.get(kind, 0)
            content = Content(
                "toggle_heading" if level else "toggle_text", title, level=level
            )
            summary = f"<h{level}>{md}</h{level}>" if level else md
            self.add(indent, f"<details><summary>{summary}</summary>")
        elif kind == "toggle":
            self.add(indent, f"<details><summary>{md}</summary>")
        elif kind in HEADINGS:
            self.add(indent, f"{'#' * (HEADINGS[kind] + 1)} {md}")
        elif kind == "text":
            for line in md.split("\n"):
                self.add(indent, line)
        elif kind == "bulleted_list":
            self.add_item(indent, "- ", md)
            child_indent = indent + "  "
        elif kind == "numbered_list":
            self.add_item(indent, f"{number}. ", md)
            child_indent = indent + " " * len(f"{number}. ")
        elif kind == "to_do":
            checked = display(prop(block, "checked")) == "Yes"
            content.checked = checked
            self.add_item(indent, f"- [{'x' if checked else ' '}] ", md)
            child_indent = indent + "  "
        elif kind == "quote":
            for line in md.split("\n"):
                self.add(indent, f"> {line}")
        elif kind == "code":
            language = display(prop(block, "language"))
            content.language = language
            fence = FENCE_OF.get(language, language.lower().replace(" ", "-"))
            source = display(title)
            self.add(indent, f"```{fence}")
            for line in source.split("\n"):
                self.add(indent, line)
            self.add(indent, "```")
            reason = "its source contains ```" if "```" in source else ""
        elif kind == "divider":
            self.add(indent, "---")
        else:
            self.render_other(bid, block, indent)
            reason = f"delta-notion can't edit {kind} blocks"
            content = None
        own_end = len(self.lines)
        view = View(
            bid,
            content.kind if content else kind,
            parent,
            indent,
            start,
            own_end,
            start,
            own_end,
            content,
            read_only=reason,
            child_indent=child_indent,
        )
        if (
            content
            and kind == "text"
            and not toggleable
            and re.match(r"(#{1,4} |[-*>] |\d+\. |```|---$|<details>|\||!\[)", md)
        ):
            view.read_only = "its text starts like other Markdown"
        self.views[bid] = view
        if kind in ("table", "page"):
            return
        details = toggleable or kind == "toggle"
        if self.tree.children(bid):
            if details or kind not in LIST_KINDS:
                self.lines.append("")
            view.children = self.render_children(
                bid, indent, child_indent, kind if kind in LIST_KINDS else ""
            )
        if details:
            if self.lines and self.lines[-1] != "":
                self.lines.append("")
            self.add(indent, "</details>")
        view.end = len(self.lines)

    def add_item(self, indent: str, marker: str, md: str) -> None:
        first, *rest = md.split("\n")
        self.add(indent, marker + first)
        for line in rest:
            self.add(indent + " " * len(marker), line)

    def render_other(self, bid: str, block: Record, indent: str) -> None:
        kind = block.get("type") or ""
        title = display(title_of(block))
        if kind == "image":
            path = (
                self.media.get(bid)
                or f"{page_url(self.tree.page_id)}#{bid.replace('-', '')}"
            )
            self.add(indent, f"![{title}]({path})")
        elif kind == "table":
            self.render_table(block, indent)
        elif kind == "page":
            self.add(indent, f"[{title or 'Untitled'}]({page_url(bid)})")
        elif kind == "callout":
            icon = (block.get("format") or {}).get("page_icon") or ""
            for line in f"{icon} {title}".strip().split("\n"):
                self.add(indent, f"> {line}")
        elif kind in ("column_list", "column"):
            pass
        else:
            label = title or kind
            self.add(
                indent,
                f"[{label}]({page_url(self.tree.page_id)}#{bid.replace('-', '')})",
            )

    def render_table(self, block: Record, indent: str) -> None:
        columns = (block.get("format") or {}).get("table_block_column_order") or []
        rows = self.tree.children(block["id"])
        for n, row_id in enumerate(rows):
            props = self.tree.blocks[row_id].get("properties") or {}
            cells = [
                display(props.get(c)).replace("\n", "<br>").replace("|", "\\|")
                for c in columns
            ]
            self.add(indent, "| " + " | ".join(cells) + " |")
            if n == 0:
                self.add(indent, "|" + "---|" * len(columns))


def title_of(block: Record) -> list[Any]:
    return prop(block, "title") or []


def prop(block: Record, name: str) -> Any:
    return (block.get("properties") or {}).get(name)


def names(tree: Tree) -> richtext.Names:
    """The names the Markdown shows for mentions, dates and equations."""

    def name(code: str, arg: str) -> str | None:
        first = next(iter(richtext.arguments(arg)), None)
        if code == "u" and isinstance(first, str) and first in tree.users:
            return "@" + user_name(tree.users[first])
        if code == "p" and isinstance(first, str) and first in tree.mentioned_pages:
            return "@" + display(title_of(tree.mentioned_pages[first]))
        if code == "d":
            date = first
            if isinstance(date, dict) and date.get("start_date"):
                end = f" → {date['end_date']}" if date.get("end_date") else ""
                return f"@{date['start_date']}{end}"
        if code == "e" and arg:
            return f"${arg}$"
        return None

    return name


def properties(tree: Tree) -> list[str]:
    """A database page's properties other than its title, as YAML, in the order
    the database shows them. They are read-only."""
    if not tree.collection:
        return []
    schema = tree.collection.get("schema") or {}
    order = [
        p["property"]
        for p in (tree.collection.get("format") or {}).get("collection_page_properties")
        or []
    ]
    order += [k for k in schema if k not in order]
    values = tree.page().get("properties") or {}
    lines = []
    for key in order:
        if key == "title" or key not in schema or not values.get(key):
            continue
        value = display(values[key], tree.users)
        lines.append(
            f"  {json.dumps(schema[key].get('name', key))}: {json.dumps(value)}"
        )
    return ["notion-properties:", *lines] if lines else []


def user_name(user: Record) -> str:
    name = " ".join(p for p in (user.get("given_name"), user.get("family_name")) if p)
    return name or user.get("name") or user.get("email") or "unknown"


def display(title: Any, users: dict[str, Record] | None = None) -> str:
    """The text of rich text, never failing. A mention of a person shows as
    @name, a date as the date, other mentions as Notion's `‣`."""
    if not isinstance(title, list):
        return ""
    out = []
    for seg in title:
        if not seg or not isinstance(seg[0], str):
            continue
        text = seg[0]
        for d in seg[1] if len(seg) > 1 else []:
            if d and d[0] == "u" and len(d) > 1 and users and d[1] in users:
                text = "@" + user_name(users[d[1]])
            elif d and d[0] == "d" and len(d) > 1 and isinstance(d[1], dict):
                text = d[1].get("start_date") or text
                if d[1].get("end_date"):
                    text += f" → {d[1]['end_date']}"
        out.append(text)
    return "".join(out)
