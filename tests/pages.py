"""Pages for tests, described as nested tuples, built as Notion records: offline
as a Tree, or in Notion through the API.

A block is `(type, text, children?, threads?)`. `text` is Markdown-free plain
text, or rich text (a list) for decorations. `threads` lists comment threads:
`"block"` for one on the whole block, or the text an inline one is anchored to.
"""

import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from delta_notion.api import UUID_RE, Op, Record, Session, Tree
from delta_notion.apply import Applier

SPACE = "space"


@dataclass
class B:
    type: str
    text: Any = ""
    children: list["B"] = field(default_factory=list)
    threads: list[str] = field(default_factory=list)
    props: dict[str, Any] = field(default_factory=dict)
    format: dict[str, Any] = field(default_factory=dict)
    file: bytes = b""  # an image's PNG, uploaded when made in Notion


def rich(text: Any) -> list[Any]:
    return [[text]] if isinstance(text, str) else text


@dataclass
class Built:
    page_id: str
    records: dict[str, dict[str, Record]]  # table: id: record
    ids: dict[str, str] = field(default_factory=dict)  # block text: id
    files: dict[str, B] = field(default_factory=dict)  # image block id: its B

    def tree(self) -> Tree:
        r = self.records
        return Tree(
            self.page_id,
            SPACE,
            dict(r["block"]),
            dict(r["discussion"]),
            dict(r["comment"]),
        )


def build(
    title: str,
    blocks: list[B],
    space_id: str = SPACE,
    user_id: str = "user",
    parent_id: str = "parent",
    parent_table: str = "block",
    page_props: dict[str, Any] | None = None,
) -> Built:
    page_id = str(uuid.uuid4())
    now = int(time.time() * 1000)
    records: dict[str, dict[str, Record]] = {
        "block": {},
        "discussion": {},
        "comment": {},
    }
    built = Built(page_id, records)
    records["block"][page_id] = {
        "id": page_id,
        "type": "page",
        "alive": True,
        "space_id": space_id,
        "parent_id": parent_id,
        "parent_table": parent_table,
        "properties": {"title": [[title]], **(page_props or {})},
        "content": [],
    }

    def add(parent: str, b: B) -> None:
        bid = str(uuid.uuid4())
        title_rt = rich(b.text)
        props = {**({"title": title_rt} if b.text else {}), **b.props}
        discussions = []
        for anchor in b.threads:
            did, cid = str(uuid.uuid4()), str(uuid.uuid4())
            disc: Record = {
                "id": did,
                "parent_id": bid,
                "parent_table": "block",
                "resolved": False,
                "comments": [cid],
                "space_id": space_id,
                "type": "default",
                "alive": True,
            }
            if anchor != "block":
                disc["context"] = [[anchor, [["m", did]]]]
                props["title"] = mark(props["title"], anchor, did)
            records["discussion"][did] = disc
            records["comment"][cid] = {
                "id": cid,
                "parent_id": did,
                "parent_table": "discussion",
                "text": [[f"comment on {anchor}"]],
                "alive": True,
                "created_by_id": user_id,
                "created_by_table": "notion_user",
                "created_time": now,
                "last_edited_time": now,
                "space_id": space_id,
            }
            discussions.append(did)
        records["block"][bid] = {
            "id": bid,
            "type": b.type,
            "alive": True,
            "space_id": space_id,
            "parent_id": parent,
            "parent_table": "block",
            "properties": props,
            "format": b.format,
            "content": [],
            "discussions": discussions,
        }
        records["block"][parent]["content"].append(bid)
        built.ids[plain(title_rt) or bid] = bid
        if b.file:
            built.files[bid] = b
        for c in b.children:
            add(bid, c)

    for b in blocks:
        add(page_id, b)
    return built


def plain(rt: list[Any]) -> str:
    return "".join(seg[0] for seg in rt if seg)


def mark(title: list[Any], anchor: str, did: str) -> list[Any]:
    out = []
    for seg in title:
        text = seg[0]
        decos = seg[1] if len(seg) > 1 else []
        if anchor in text:
            a, b = text.split(anchor, 1)
            out += [[a, decos]] if a else []
            out.append([anchor, [*decos, ["m", did]]])
            out += [[b, decos]] if b else []
        else:
            out.append(seg)
    return [[s[0], s[1]] if len(s) > 1 and s[1] else [s[0]] for s in out]


def create_in_notion(
    session: Session,
    parent_id: str,
    space_id: str,
    title: str,
    blocks: list[B],
    parent_table: str = "block",
    page_props: dict[str, Any] | None = None,
) -> Built:
    """Create the page under `parent_id`, a block or a database, with ids made
    here. Images' files are uploaded to the page once it exists."""
    built = build(
        title, blocks, space_id, session.user_id, parent_id, parent_table, page_props
    )
    now = int(time.time() * 1000)
    files = {bid: b.file for bid, b in built.files.items()}

    def block_ops(bid: str) -> list[Op]:
        rec = dict(built.records["block"][bid])
        rec.pop("content")
        discussions = rec.pop("discussions", [])
        rec.update(
            version=1,
            created_time=now,
            last_edited_time=now,
            created_by_id=session.user_id,
            created_by_table="notion_user",
        )
        if bid in files:
            url = Applier(session, built.page_id, space_id).upload(
                files[bid], "image.png", "image/png"
            )
            rec["properties"] = {"source": [[url]]}
            rec["format"] = {"display_source": url}
            rec["file_ids"] = [UUID_RE.findall(url)[-1]]
            built.records["block"][bid]["properties"] = rec["properties"]
        ops = [set_op("block", bid, space_id, rec)]
        if rec["parent_table"] == "block":
            ops.append(list_op(rec["parent_id"], "content", bid, space_id))
        for did in discussions:
            disc = {
                k: v
                for k, v in built.records["discussion"][did].items()
                if k != "comments"
            }
            disc.update(
                version=1, nav_parent_table="block", nav_parent_id=built.page_id
            )
            ops.append(set_op("discussion", did, space_id, disc))
            for cid in built.records["discussion"][did]["comments"]:
                comment = {**built.records["comment"][cid], "version": 1}
                ops.append(set_op("comment", cid, space_id, comment))
                ops.append(
                    {
                        "pointer": {
                            "table": "discussion",
                            "id": did,
                            "spaceId": space_id,
                        },
                        "path": ["comments"],
                        "command": "listAfter",
                        "args": {"id": cid},
                    }
                )
            ops.append(list_op(bid, "discussions", did, space_id))
        return ops

    session.save(block_ops(built.page_id), space_id)
    ops: list[Op] = []
    for bid in built.records["block"]:
        if bid != built.page_id:
            ops += block_ops(bid)
    session.save(ops, space_id)
    return built


def create_database(
    session: Session,
    parent_id: str,
    space_id: str,
    title: str,
    schema: dict[str, Any],
) -> str:
    """A database under the page, with the given properties. Returns the id of
    its collection, under which its pages go."""
    block_id, collection_id, view_id = (str(uuid.uuid4()) for _ in range(3))
    now = int(time.time() * 1000)
    session.save(
        [
            set_op(
                "block",
                block_id,
                space_id,
                {
                    "id": block_id,
                    "version": 1,
                    "type": "collection_view_page",
                    "collection_id": collection_id,
                    "view_ids": [view_id],
                    "parent_id": parent_id,
                    "parent_table": "block",
                    "alive": True,
                    "space_id": space_id,
                    "created_time": now,
                    "last_edited_time": now,
                },
            ),
            set_op(
                "collection",
                collection_id,
                space_id,
                {
                    "id": collection_id,
                    "version": 1,
                    "name": [[title]],
                    "schema": schema,
                    "parent_id": block_id,
                    "parent_table": "block",
                    "alive": True,
                    "space_id": space_id,
                    "format": {
                        "collection_page_properties": [
                            {"property": k, "visible": True}
                            for k in schema
                            if k != "title"
                        ]
                    },
                },
            ),
            {
                "pointer": {
                    "table": "collection_view",
                    "id": view_id,
                    "spaceId": space_id,
                },
                "path": [],
                "command": "set",
                "args": {
                    "id": view_id,
                    "version": 1,
                    "type": "table",
                    "name": "Table",
                    "parent_id": block_id,
                    "parent_table": "block",
                    "alive": True,
                    "space_id": space_id,
                },
            },
            list_op(parent_id, "content", block_id, space_id),
        ],
        space_id,
    )
    return collection_id


def set_op(table: str, rid: str, space_id: str, args: Record) -> Op:
    return {
        "pointer": {"table": table, "id": rid, "spaceId": space_id},
        "path": [],
        "command": "set",
        "args": args,
    }


def list_op(parent: str, path: str, child: str, space_id: str) -> Op:
    return {
        "pointer": {"table": "block", "id": parent, "spaceId": space_id},
        "path": [path],
        "command": "listAfter",
        "args": {"id": child},
    }


def archive(session: Session, page_id: str, parent_id: str, space_id: str) -> None:
    session.save(
        [
            {
                "pointer": {"table": "block", "id": page_id, "spaceId": space_id},
                "path": [],
                "command": "update",
                "args": {"alive": False},
            },
            {
                "pointer": {"table": "block", "id": parent_id, "spaceId": space_id},
                "path": ["content"],
                "command": "listRemove",
                "args": {"id": page_id},
            },
        ],
        space_id,
    )


def png(rgb: tuple[int, int, int] = (200, 30, 30), size: int = 8) -> bytes:
    """A small one-colour PNG."""
    import struct
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    row = b"\x00" + bytes(rgb) * size
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(row * size))
        + chunk(b"IEND", b"")
    )
