"""Turn an edited file into block operations on the page, or refuse.

The file is compared, line by line, with the Markdown as it was pulled. Each
change is widened to the whole blocks whose lines it touches. A change to one
block's own lines is an update of that block. A change to a run of sibling
blocks without children re-reads the run as blocks and matches old and new by
content: blocks matched are kept or updated, the rest deleted or inserted. A
change that would need anything else is refused.

The operations are checked against the page as it is now: a block that has
changed in Notion since the pull is refused, as is deleting a block with
comment threads, or an edit that drops text a comment thread is anchored to.
"""

import difflib
from dataclasses import dataclass, field

from delta_notion import richtext
from delta_notion.api import Tree
from delta_notion.parse import ParseError, leaf_blocks, own_content
from delta_notion.render import TITLE, Content, Document, View, names, title_of
from delta_notion.richtext import LostSpan, Unrepresentable


class Refused(Exception):
    pass


@dataclass
class Update:
    view: View
    old: Content
    new: Content
    threads: int = 0  # comment threads on the block, which stay
    title: list[list[object]] = field(default_factory=list)  # Notion rich text to write


@dataclass
class Insert:
    parent: str
    after: str | None  # a block id, or None: first, unless after_insert
    new: Content
    indent: str
    after_insert: "Insert | None" = None  # an earlier Insert in the plan


@dataclass
class Delete:
    view: View


Op = Update | Insert | Delete


@dataclass
class Plan:
    ops: list[Op]

    def __bool__(self) -> bool:
        return bool(self.ops)


def plan(pulled: Document, edited: str, now: Document, tree: Tree) -> Plan:
    """`now` is the page as it is in Notion now, rendered as `pulled` was."""
    old = pulled.lines
    new = edited.removesuffix("\n").split("\n")
    if new[: pulled.body_start] != old[: pulled.body_start]:
        raise Refused("the frontmatter has changed; delta-notion doesn't push it")
    owner = owners(pulled)
    ops: list[Op] = []
    for region in regions(pulled, owner, old, new):
        ops += region_ops(pulled, region, old, new)
    for op in ops:
        check_against_now(op, pulled, now, tree)
    return Plan(ops)


def owners(doc: Document) -> list[str | None]:
    """For each line, the view whose own lines hold it, or None."""
    owner: list[str | None] = [None] * len(doc.lines)
    for view in doc.views.values():
        for i in range(view.own_start, view.own_end):
            owner[i] = view.id
    for view in doc.views.values():
        if (
            view.kind in ("toggle", "toggle_text", "toggle_heading")
            and view.end > view.own_end
        ):
            owner[view.end - 1] = view.id  # its </details>
    return owner


@dataclass
class Region:
    lo: int  # old lines [lo, hi) and new lines [nlo, nhi)
    hi: int
    nlo: int
    nhi: int
    views: list[str]


def regions(
    doc: Document, owner: list[str | None], old: list[str], new: list[str]
) -> list[Region]:
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    opcodes = matcher.get_opcodes()
    # Each change widened to whole blocks: old lines [lo, hi), new [jlo, jhi). The
    # lines it is widened by are unchanged, so they map one to one.
    spans: list[tuple[int, int, int, int]] = []
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            continue
        touched = {o for o in owner[i1:i2] if o}
        if not touched and all(not line.strip() for line in new[j1:j2]):
            continue  # blank lines only
        lo, hi = i1, i2
        for vid in touched:
            v = doc.views[vid]
            lo, hi = min(lo, v.own_start), max(hi, v.own_end)
            if v.end > v.own_end and owner[v.end - 1] == vid and i2 > v.own_end:
                raise Refused(
                    f"the change at line {i1 + 1} touches the end of a toggle; "
                    "delta-notion can only change a toggle's first line"
                )
        spans.append((lo, hi, j1 - (i1 - lo), j2 + (hi - i2)))
    merged: list[list[int]] = []
    for lo, hi, jlo, jhi in sorted(spans):
        if merged and lo < merged[-1][1]:
            m = merged[-1]
            m[1], m[3] = max(m[1], hi), max(m[3], jhi)
        else:
            merged.append([lo, hi, jlo, jhi])
    out = []
    for lo, hi, jlo, jhi in merged:
        views = sorted(
            {o for o in owner[lo:hi] if o}, key=lambda v: doc.views[v].own_start
        )
        out.append(Region(lo, hi, jlo, jhi, views))
    return out


def region_ops(
    doc: Document, region: Region, old: list[str], new: list[str]
) -> list[Op]:
    where = f"line {region.lo + 1}"
    views = [doc.views[v] for v in region.views]
    new_lines = new[region.nlo : region.nhi]
    try:
        if len(views) == 1 and (views[0].children or views[0].kind == TITLE):
            return update_own(views[0], new_lines)
        if not views:
            return insert_at(doc, region.lo, new_lines)
        return replace_run(doc, views, new_lines)
    except (ParseError, Unrepresentable) as e:
        raise Refused(f"the change at {where}: {e}") from e


def update_own(view: View, new_lines: list[str]) -> list[Op]:
    refuse_read_only(view)
    assert view.content
    new = own_content(view.kind, new_lines, view.indent, view.content)
    if new.key() == view.content.key():
        return []
    return [Update(view, view.content, new)]


def refuse_read_only(view: View) -> None:
    if view.read_only:
        raise Refused(
            f"the change at line {view.own_start + 1} edits a block delta-notion "
            f"can't edit: {view.read_only}; edit it in Notion"
        )


def replace_run(doc: Document, views: list[View], new_lines: list[str]) -> list[Op]:
    parent = views[0].parent
    indent = views[0].indent
    for v in views:
        if v.content is None:
            refuse_read_only(v)
        if v.parent != parent:
            raise Refused(
                f"the change at line {views[0].own_start + 1} spans blocks in "
                "different places; make it in separate edits"
            )
        if v.children:
            raise Refused(
                f"the change at line {v.own_start + 1} would change a block with "
                "children other than in its first line"
            )
    from delta_notion.parse import dedent

    new_blocks = leaf_blocks(dedent(new_lines, indent))
    old_keys = [v.content.key() if v.content else ("?", v.id) for v in views]
    new_keys = [b.key() for b in new_blocks]
    ops: list[Op] = []
    previous: str | Insert | None = previous_sibling(doc, views[0])
    matcher = difflib.SequenceMatcher(None, old_keys, new_keys, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            previous = views[i2 - 1].id
            continue
        olds, news = views[i1:i2], new_blocks[j1:j2]
        paired = 0
        if tag == "replace":
            for v, b in zip(olds, news):
                if v.content and v.kind == b.kind:
                    paired += 1
                else:
                    break
        for v, b in zip(olds[:paired], news[:paired]):
            refuse_read_only(v)
            assert v.content
            ops.append(Update(v, v.content, b))
            previous = v.id
        for v in olds[paired:]:
            refuse_read_only(v)
            ops.append(Delete(v))
        for b in news[paired:]:
            previous = insert(parent, previous, b, indent)
            ops.append(previous)
    return ops


def insert(
    parent: str, previous: "str | Insert | None", new: Content, indent: str
) -> Insert:
    if isinstance(previous, Insert):
        return Insert(parent, None, new, indent, after_insert=previous)
    return Insert(parent, previous, new, indent)


def previous_sibling(doc: Document, view: View) -> str | None:
    siblings = [
        v for v in doc.views.values() if v.parent == view.parent and v.id != TITLE
    ]
    siblings.sort(key=lambda v: (v.start, v.own_start))
    before = None
    for v in siblings:
        if v.id == view.id:
            return before
        before = v.id
    return before


def insert_at(doc: Document, line: int, new_lines: list[str]) -> list[Op]:
    """Insert new blocks before old line `line`, under the innermost block whose
    children span it and whose children's indentation the new lines have."""
    indent = next(
        (ln[: len(ln) - len(ln.lstrip())] for ln in new_lines if ln.strip()), ""
    )
    parent = doc.page_id
    for view in sorted(doc.views.values(), key=lambda v: v.end - v.start):
        if not view.children or view.child_indent != indent:
            continue
        if view.own_end <= line and (
            line < view.end
            or (
                line == view.end
                and view.kind not in ("toggle", "toggle_text", "toggle_heading")
            )
        ):
            parent = view.id
            break
    if parent == doc.page_id and indent:
        raise Refused(
            f"the lines added at line {line + 1} are indented, but not as the "
            "children of the block above them"
        )
    from delta_notion.parse import dedent

    previous: str | Insert | None = None
    for v in doc.views.values():
        if (
            v.parent == parent
            and v.id != TITLE
            and v.end <= line
            and (previous is None or doc.views[str(previous)].end <= v.end)
        ):
            previous = v.id
    ops: list[Op] = []
    for b in leaf_blocks(dedent(new_lines, indent)):
        previous = insert(parent, previous, b, indent)
        ops.append(previous)
    return ops


def check_against_now(op: Op, pulled: Document, now: Document, tree: Tree) -> None:
    if isinstance(op, Insert):
        if op.after and op.after not in now.views:
            raise Refused(
                "a block that new text follows has been deleted in Notion; pull again"
            )
        if op.parent != pulled.page_id and op.parent not in now.views:
            raise Refused(
                "a block that new text goes in has been deleted in Notion; pull again"
            )
        return
    view = op.view
    current = now.views.get(view.id)
    if (
        current is None
        or current.content is None
        or view.content is None
        or (current.content.key() != view.content.key())
    ):
        raise Refused(
            f"the block at line {view.own_start + 1} has changed in Notion since "
            "the pull; pull again (commit your edits first) and redo them"
        )
    ids = [view.id] + ([view.toggle_id, view.code_id] if view.kind == "d2" else [])
    threads = sum(len(tree.live_discussions(i)) for i in ids if i != TITLE)
    if isinstance(op, Delete):
        if threads:
            raise Refused(
                f"the edit deletes the block at line {view.own_start + 1}, which has "
                f"{threads} comment thread(s) in Notion; delta-notion never deletes "
                "comment threads"
            )
        return
    op.threads = threads
    block = (
        tree.page()
        if view.id == TITLE
        else tree.blocks[view.code_id if view.kind == "d2" else view.id]
    )
    old_segments = richtext.from_notion(title_of(block))
    new_segments = richtext.from_notion(op.new.title)
    try:
        spans = richtext.kept_spans(old_segments, names(tree))
        kept = richtext.with_kept_spans(new_segments, spans)
    except LostSpan as e:
        raise Refused(
            f"the edit to the block at line {view.own_start + 1} would detach a "
            f"comment thread or mention: {e}"
        ) from e
    op.title = richtext.to_notion(kept)
