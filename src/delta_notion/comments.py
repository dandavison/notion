"""A page's comment threads, as `delta tui threads import` reads them."""

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from delta_notion.api import Record, Session, Tree, die
from delta_notion.render import Document, display, title_of


def threads_json(session: Session, tree: Tree, doc: Document) -> dict[str, Any]:
    author_ids = sorted({str(c.get("created_by_id")) for c in tree.comments.values()})
    users = session.records("notion_user", author_ids) if author_ids else {}
    order = {vid: n for n, vid in enumerate(tree.blocks)}
    threads = []
    for did, disc in sorted(
        tree.discussions.items(),
        key=lambda kv: order.get(str(kv[1].get("parent_id")), 0),
    ):
        if disc.get("alive") is False:
            continue
        items = []
        for cid in disc.get("comments") or []:
            c = tree.comments.get(cid)
            if not c or c.get("alive") is False:
                continue
            item: dict[str, Any] = {
                "id": cid,
                "author": user_name(users.get(str(c.get("created_by_id"))) or {}),
                "body": display(c.get("text")).strip(),
            }
            if c.get("created_time"):
                item["created_at"] = rfc3339(c["created_time"])
            items.append(item)
        if not items:
            continue
        thread: dict[str, Any] = {
            "id": did,
            "resolved": bool(disc.get("resolved")),
            "comments": items,
        }
        if quote := display(disc.get("context")).strip():
            thread["quote"] = quote
        parent = tree.blocks.get(str(disc.get("parent_id")))
        context = display(title_of(parent)).strip() if parent else ""
        if parent and parent["id"] != tree.page_id and context:
            thread["context"] = context
        threads.append(thread)
    return {"threads": threads}


def user_name(user: Record) -> str:
    name = " ".join(p for p in (user.get("given_name"), user.get("family_name")) if p)
    return name or user.get("name") or user.get("email") or "unknown"


def rfc3339(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def import_into_delta(file: Path, threads: dict[str, Any]) -> None:
    """Into the git worktree's workspace threads, or outside git those of the
    file's directory, as `delta tui <file>` reads them."""
    top = subprocess.run(
        ["git", "-C", str(file.parent), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    if top.returncode == 0:
        root = Path(top.stdout.strip())
        target = ["--workspace"]
    else:
        root = file.parent
        target = ["--root", str(root)]
    result = subprocess.run(
        [
            "delta",
            "tui",
            "threads",
            "import",
            *target,
            "--path",
            str(file.resolve().relative_to(root.resolve())),
        ],
        input=json.dumps(threads),
        text=True,
        cwd=root,
        check=False,
    )
    if result.returncode != 0:
        die("delta tui threads import failed")
