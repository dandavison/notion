"""Apply a plan to the page as one Notion transaction, after uploading the
images of changed diagrams."""

import shutil
import subprocess
import time
import urllib.request
import uuid
from typing import Any

from delta_notion.api import UUID_RE, Op, Session, die
from delta_notion.plan import Delete, Insert, Plan, Update
from delta_notion.render import TITLE, Content, View

BLOCK_TYPE = {
    "text": "text",
    "header": "header",
    "sub_header": "sub_header",
    "sub_sub_header": "sub_sub_header",
    "bulleted_list": "bulleted_list",
    "numbered_list": "numbered_list",
    "to_do": "to_do",
    "quote": "quote",
    "code": "code",
    "divider": "divider",
}
D2_SOURCE_TOGGLE = "d2 source"


def apply(session: Session, page_id: str, space_id: str, plan: Plan) -> None:
    a = Applier(session, page_id, space_id)
    inserted: dict[int, str] = {}  # id() of an Insert: the last block it inserted
    for op in plan.ops:
        if isinstance(op, Update):
            a.update(op)
        elif isinstance(op, Delete):
            a.delete(op.view)
        else:
            after = inserted[id(op.after_insert)] if op.after_insert else op.after
            inserted[id(op)] = a.insert(op.parent, after, op.new)
    session.save(a.ops, space_id)


class Applier:
    def __init__(self, session: Session, page_id: str, space_id: str) -> None:
        self.session = session
        self.page_id = page_id
        self.space_id = space_id
        self.ops: list[Op] = []
        self.now = int(time.time() * 1000)

    def pointer(self, block_id: str) -> dict[str, str]:
        return {"table": "block", "id": block_id, "spaceId": self.space_id}

    def set_property(self, block_id: str, name: str, value: Any) -> None:
        self.ops.append(
            {
                "pointer": self.pointer(block_id),
                "path": ["properties", name],
                "command": "set",
                "args": value,
            }
        )

    def update(self, op: Update) -> None:
        view, new = op.view, op.new
        if view.kind == "d2":
            self.set_property(view.code_id, "title", op.title)
            self.replace_image(view, render_d2(source_of(new)))
            return
        block_id = self.page_id if view.id == TITLE else view.id
        self.set_property(block_id, "title", op.title)
        if view.kind == "to_do":
            self.set_property(block_id, "checked", [["Yes" if new.checked else "No"]])
        if view.kind == "code" and new.language != op.old.language:
            self.set_property(block_id, "language", [[new.language]])

    def delete(self, view: View) -> None:
        ids = [view.id, view.toggle_id] if view.kind == "d2" else [view.id]
        for block_id in ids:
            self.ops += [
                {
                    "pointer": self.pointer(block_id),
                    "path": [],
                    "command": "update",
                    "args": {"alive": False},
                },
                {
                    "pointer": self.pointer(view.parent),
                    "path": ["content"],
                    "command": "listRemove",
                    "args": {"id": block_id},
                },
            ]

    def new_block(
        self,
        parent: str,
        after: str | None,
        kind: str,
        properties: dict[str, Any],
        first: bool = False,
    ) -> str:
        block_id = str(uuid.uuid4())
        self.ops.append(
            {
                "pointer": self.pointer(block_id),
                "path": [],
                "command": "set",
                "args": {
                    "type": kind,
                    "id": block_id,
                    "version": 1,
                    "alive": True,
                    "parent_id": parent,
                    "parent_table": "block",
                    "space_id": self.space_id,
                    "properties": properties,
                    "created_time": self.now,
                    "last_edited_time": self.now,
                    "created_by_id": self.session.user_id,
                    "created_by_table": "notion_user",
                    "last_edited_by_id": self.session.user_id,
                    "last_edited_by_table": "notion_user",
                },
            }
        )
        if after:
            command, args = "listAfter", {"id": block_id, "after": after}
        elif first:
            command, args = "listBefore", {"id": block_id}
        else:
            command, args = "listAfter", {"id": block_id}
        self.ops.append(
            {
                "pointer": self.pointer(parent),
                "path": ["content"],
                "command": command,
                "args": args,
            }
        )
        return block_id

    def insert(self, parent: str, after: str | None, new: Content) -> str:
        """Insert a block after `after`, or first under `parent`. Return the id of
        the last block inserted."""
        first = after is None
        if new.kind == "d2":
            png = render_d2(source_of(new))
            image_id = self.new_image(parent, after, png, first=first)
            toggle_id = self.new_block(
                parent, image_id, "toggle", {"title": [[D2_SOURCE_TOGGLE]]}
            )
            self.new_block(
                toggle_id,
                None,
                "code",
                {"title": new.title, "language": [["Plain Text"]]},
            )
            return toggle_id
        properties: dict[str, Any] = {}
        if new.kind != "divider":
            properties["title"] = new.title
        if new.kind == "to_do":
            properties["checked"] = [["Yes" if new.checked else "No"]]
        if new.kind == "code":
            properties["language"] = [[new.language]]
        return self.new_block(
            parent, after, BLOCK_TYPE[new.kind], properties, first=first
        )

    def new_image(
        self, parent: str, after: str | None, png: bytes, first: bool = False
    ) -> str:
        url = self.upload(png, "diagram.png", "image/png")
        ids = UUID_RE.findall(url)
        if not ids:
            die(f"no file id in upload URL: {url}")
        block_id = self.new_block(
            parent, after, "image", {"source": [[url]]}, first=first
        )
        self.ops[-2]["args"]["format"] = {"display_source": url}
        self.ops[-2]["args"]["file_ids"] = [ids[-1]]
        return block_id

    def replace_image(self, view: View, png: bytes) -> None:
        """Notion rejects changing an image block's file, so put a new image block
        in its place, and move the old one's comment threads to it."""
        old = self.session.records("block", [view.id])[view.id]
        new_id = self.new_image(view.parent, view.id, png)
        for discussion_id in old.get("discussions") or []:
            self.ops += [
                {
                    "pointer": {
                        "table": "discussion",
                        "id": discussion_id,
                        "spaceId": self.space_id,
                    },
                    "path": [],
                    "command": "update",
                    "args": {"parent_id": new_id, "parent_table": "block"},
                },
                {
                    "pointer": self.pointer(new_id),
                    "path": ["discussions"],
                    "command": "listAfter",
                    "args": {"id": discussion_id},
                },
            ]
        self.ops += [
            {
                "pointer": self.pointer(view.id),
                "path": [],
                "command": "update",
                "args": {"alive": False},
            },
            {
                "pointer": self.pointer(view.parent),
                "path": ["content"],
                "command": "listRemove",
                "args": {"id": view.id},
            },
        ]

    def upload(self, data: bytes, name: str, content_type: str) -> str:
        upload = self.session.post(
            "getUploadFileUrl",
            {
                "bucket": "secure",
                "name": name,
                "contentType": content_type,
                "record": {
                    "table": "block",
                    "id": self.page_id,
                    "spaceId": self.space_id,
                },
            },
        )
        headers = {h["name"]: h["value"] for h in upload.get("putHeaders") or []}
        req = urllib.request.Request(
            upload["signedPutUrl"],
            data=data,
            headers={"Content-Type": content_type, **headers},
            method="PUT",
        )
        with urllib.request.urlopen(req, timeout=120) as resp:
            if resp.status != 200:
                die(f"upload failed: {resp.status}")
        return upload["url"]


def source_of(content: Content) -> str:
    return "".join(seg[0] for seg in content.title if seg)  # type: ignore[index]


def render_d2(source: str) -> bytes:
    exe = shutil.which("d2-render")
    if not exe:
        die("d2-render is not on PATH; it renders d2 diagrams")
    result = subprocess.run(
        [exe, "--png"], input=source.encode(), capture_output=True, check=False
    )
    if result.returncode != 0:
        die(f"d2-render failed: {result.stderr.decode(errors='replace')}")
    return result.stdout
