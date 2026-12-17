"""Notion's private API, as the web app uses it, authenticated by the `token_v2`
cookie of a Chrome profile logged into Notion."""

import json
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn

from pycookiecheat import chrome_cookies

API = "https://www.notion.so/api/v3"
UUID_RE = re.compile(
    r"[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}", re.IGNORECASE
)

Record = dict[str, Any]
Op = dict[str, Any]


class NotionError(Exception):
    pass


def die(msg: str) -> NoReturn:
    raise NotionError(msg)


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


@dataclass
class Session:
    token: str
    user_id: str
    file_token: str = ""

    @classmethod
    def from_chrome(cls, profile: str | None = None) -> "Session":
        cookie_file = None
        if profile:
            cookie_file = (
                Path.home()
                / "Library/Application Support/Google/Chrome"
                / profile
                / "Cookies"
            )
        cookies = chrome_cookies("https://www.notion.so", cookie_file=cookie_file)
        if not isinstance(cookies, dict) or not cookies.get("token_v2"):
            die(
                "no token_v2 cookie for www.notion.so; log into Notion in Chrome"
                + (f" ({profile})" if profile else "")
            )
        return cls(
            cookies["token_v2"],
            cookies.get("notion_user_id", ""),
            cookies.get("file_token", ""),
        )

    def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        req = urllib.request.Request(
            f"{API}/{path}",
            data=json.dumps(body).encode(),
            headers={
                "Content-Type": "application/json",
                "Cookie": f"token_v2={self.token}",
            },
            method="POST",
        )
        for attempt in range(6):
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    raw = resp.read()
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < 5:
                    log(f"rate limited on {path}; retrying")
                    time.sleep(2**attempt * 5)
                    continue
                die(
                    f"POST {path} -> {e.code} {e.reason}: "
                    f"{e.read().decode(errors='replace')[:500]}"
                )
        die(f"POST {path}: rate limited")

    def records(
        self, table: str, ids: list[str], missing_ok: bool = False
    ) -> dict[str, Record]:
        """The current records of the given ids, failing on any that is missing
        or that the user can't read, unless `missing_ok`."""
        out: dict[str, Record] = {}
        for i in range(0, len(ids), 100):
            batch = ids[i : i + 100]
            resp = self.post(
                "syncRecordValues",
                {
                    "requests": [
                        {"pointer": {"table": table, "id": r}, "version": -1}
                        for r in batch
                    ]
                },
            )
            recs = (resp.get("recordMap") or {}).get(table) or {}
            for r in batch:
                rec = unwrap(recs.get(r))
                if rec:
                    out[r] = rec
                elif not missing_ok:
                    die(f"{table} not found: {r}")
        return out

    def save(self, ops: list[Op], space_id: str) -> None:
        """Apply the operations as one transaction."""
        self.post(
            "saveTransactions",
            {
                "requestId": str(uuid.uuid4()),
                "transactions": [
                    {"id": str(uuid.uuid4()), "spaceId": space_id, "operations": ops}
                ],
            },
        )


@dataclass
class Tree:
    """A page's blocks, down to (not into) its subpages, with their comment threads."""

    page_id: str
    space_id: str
    blocks: dict[str, Record]
    discussions: dict[str, Record] = field(default_factory=dict)
    comments: dict[str, Record] = field(default_factory=dict)
    collection: Record | None = None  # the database the page is a row of
    users: dict[str, Record] = field(default_factory=dict)  # mentioned, or authors
    mentioned_pages: dict[str, Record] = field(default_factory=dict)

    def page(self) -> Record:
        return self.blocks[self.page_id]

    def children(self, block_id: str) -> list[str]:
        block = self.blocks[block_id]
        if block_id != self.page_id and block.get("type") == "page":
            return []
        return [
            c
            for c in block.get("content") or []
            if c in self.blocks and self.blocks[c].get("alive") is not False
        ]

    def live_discussions(self, block_id: str) -> list[str]:
        """The block's comment threads that Notion shows: alive and unresolved, or
        resolved (which can be reopened). Deleted threads are not counted."""
        return [
            d
            for d in self.blocks[block_id].get("discussions") or []
            if d in self.discussions and self.discussions[d].get("alive") is not False
        ]


def load_tree(session: Session, page_id: str) -> Tree:
    """Load the page's blocks with syncRecordValues, level by level. loadPageChunk
    would be fewer requests, but it leaves out blocks of collapsed toggles."""
    page = session.records("block", [page_id])[page_id]
    blocks: dict[str, Record] = {page_id: page}
    level = [page_id]
    while level:
        child_ids: list[str] = []
        for bid in level:
            block = blocks[bid]
            if bid != page_id and block.get("type") == "page":
                continue
            child_ids += [c for c in block.get("content") or [] if c not in blocks]
        if not child_ids:
            break
        blocks.update(session.records("block", child_ids))
        level = child_ids
    discussion_ids = [d for b in blocks.values() for d in b.get("discussions") or []]
    discussions = session.records("discussion", discussion_ids)
    comment_ids = [c for d in discussions.values() for c in d.get("comments") or []]
    comments = session.records("comment", comment_ids)
    collection = None
    if page.get("parent_table") == "collection":
        collection = session.records("collection", [page["parent_id"]])[
            page["parent_id"]
        ]
    user_ids = sorted(
        {str(c.get("created_by_id")) for c in comments.values()}
        | mentions([page, *blocks.values()], "u")
    )
    users = session.records("notion_user", user_ids) if user_ids else {}
    records = [page, *blocks.values()]
    page_ids = sorted(mentions(records, "p"))
    pages = session.records("block", page_ids, missing_ok=True) if page_ids else {}
    return Tree(
        page_id,
        page["space_id"],
        blocks,
        discussions,
        comments,
        collection,
        users,
        pages,
    )


def mentions(records: list[Record], code: str) -> set[str]:
    out = set()
    for rec in records:
        for value in (rec.get("properties") or {}).values():
            for seg in value if isinstance(value, list) else []:
                for d in seg[1] if isinstance(seg, list) and len(seg) > 1 else []:
                    if isinstance(d, list) and len(d) > 1 and d[0] == code:
                        out.add(d[1])
    return out


def unwrap(rec: Any) -> Record | None:
    """Peel record wrappers ({spaceId/value/role: ...}) down to the record itself,
    which is the first nested dict carrying an `id`."""
    while (
        isinstance(rec, dict) and "id" not in rec and isinstance(rec.get("value"), dict)
    ):
        rec = rec["value"]
    return rec if isinstance(rec, dict) and "id" in rec else None


def page_id_of(url: str) -> str:
    ids = UUID_RE.findall(url.split("#", 1)[0].split("?", 1)[0])
    if not ids:
        die(f"no page id found in URL: {url}")
    raw = ids[-1].replace("-", "").lower()
    return f"{raw[0:8]}-{raw[8:12]}-{raw[12:16]}-{raw[16:20]}-{raw[20:32]}"


def page_url(page_id: str) -> str:
    return f"https://www.notion.so/{page_id.replace('-', '')}"
