"""Pull a page into a Markdown file, and push the file's edits back.

The file can be anywhere in a git worktree. Its images go in a directory beside
it named after it (`dir/name/` for `dir/name.md`). Pull also writes a snapshot,
the Markdown as pulled and which lines each block wrote, under the worktree's git
directory (`.git/delta-notion/dir/name.md.json`); push compares the file with it.
"""

import difflib
import json
import re
import subprocess
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from delta_notion import apply as applying
from delta_notion import comments, richtext
from delta_notion.api import Session, Tree, die, load_tree, log, page_id_of
from delta_notion.parse import mark_read_only
from delta_notion.plan import Delete, Insert, Plan, Update, plan
from delta_notion.render import TITLE, Content, Document, display, render, title_of


def worktree(file: Path) -> tuple[Path, Path]:
    """The root and git directory of the worktree the file is in."""
    out = subprocess.run(
        [
            "git",
            "-C",
            str(file.parent),
            "rev-parse",
            "--show-toplevel",
            "--absolute-git-dir",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if out.returncode != 0:
        die(f"{file} is not in a git repository; delta-notion works in one")
    root, git_dir = out.stdout.split("\n")[:2]
    return Path(root), Path(git_dir)


def snapshot_path(file: Path) -> Path:
    root, git_dir = worktree(file)
    return (
        git_dir / "delta-notion" / f"{file.resolve().relative_to(root.resolve())}.json"
    )


def url_in_frontmatter(file: Path) -> str | None:
    if not file.is_file():
        return None
    m = re.match(r"---\n(.*?)\n---\n", file.read_text(), re.DOTALL)
    if not m:
        return None
    url = re.search(r"^notion-url:\s*(\S+)\s*$", m.group(1), re.MULTILINE)
    return url.group(1) if url else None


def check_overwritable(file: Path) -> None:
    """Refuse to overwrite edits that neither the snapshot nor git can restore."""
    if not file.exists():
        return
    snapshot = snapshot_path(file)
    if (
        snapshot.exists()
        and file.read_text() == json.loads(snapshot.read_text())["markdown"]
    ):
        return
    git = ["git", "-C", str(file.parent)]
    tracked = subprocess.run(
        [*git, "ls-files", "--error-unmatch", file.name],
        capture_output=True,
        check=False,
    )
    unmodified = subprocess.run(
        [*git, "diff", "--quiet", "HEAD", "--", file.name],
        capture_output=True,
        check=False,
    )
    if tracked.returncode == 0 and unmodified.returncode == 0:
        return
    die(
        f"{file} has edits since it was last pulled that git has not committed; "
        "commit them, or delete the file to discard them"
    )


def document(
    session: Session, tree: Tree, url: str, media_dir: Path | None
) -> Document:
    doc = render(tree, url)
    if media_dir:
        images = [v.id for v in doc.views.values() if v.kind == "image"]
        doc = render(tree, url, download_media(session, tree, images, media_dir))
    mark_read_only(doc)
    return doc


def pull(session: Session, url: str, file: Path, with_comments: bool) -> Document:
    file.parent.mkdir(parents=True, exist_ok=True)
    check_overwritable(file)
    tree = load_tree(session, page_id_of(url))
    file.parent.mkdir(parents=True, exist_ok=True)
    doc = document(session, tree, url, file.with_suffix(""))
    write(file, doc)
    if with_comments:
        comments.import_into_delta(file, comments.threads_json(session, tree, doc))
    return doc


def write(file: Path, doc: Document) -> None:
    file.write_text(doc.markdown())
    snapshot = snapshot_path(file)
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_text(json.dumps(doc.to_json(), indent=1) + "\n")


def download_media(
    session: Session, tree: Tree, images: list[str], media_dir: Path
) -> dict[str, str]:
    out: dict[str, str] = {}
    for bid in images:
        block = tree.blocks[bid]
        source = ((block.get("properties") or {}).get("source") or [[""]])[0][0]
        name = re.split(r"[:/]", source)[-1].split("?")[0] or "image"
        signed = session.post(
            "getSignedFileUrls",
            {
                "urls": [
                    {
                        "url": source,
                        "permissionRecord": {
                            "table": "block",
                            "id": bid,
                            "spaceId": tree.space_id,
                        },
                    }
                ]
            },
        )["signedUrls"][0]
        req = urllib.request.Request(
            signed,
            headers={
                "Cookie": f"token_v2={session.token}; file_token={session.file_token}"
            },
        )
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = resp.read()
        media_dir.mkdir(parents=True, exist_ok=True)
        path = media_dir / f"{bid[:8]}-{name}"
        path.write_bytes(data)
        out[bid] = f"{media_dir.name}/{path.name}"
    return out


@dataclass
class Pushed:
    plan: Plan
    unexpected: list[str]  # differences between the file and Notion after the push


def load_snapshot(file: Path) -> Document:
    snapshot = snapshot_path(file)
    if not snapshot.exists():
        die(f"{file} was not pulled with `notion pull` ({snapshot} is missing)")
    return Document.from_json(json.loads(snapshot.read_text()))


def plan_push(session: Session, file: Path) -> tuple[Document, Tree, Document, Plan]:
    pulled = load_snapshot(file)
    if url_in_frontmatter(file) != pulled.url:
        die(f"the notion-url in {file} is not the page it was pulled from")
    tree = load_tree(session, pulled.page_id)
    now = document(session, tree, pulled.url, None)
    return pulled, tree, now, plan(pulled, file.read_text(), now, tree)


def push(
    session: Session,
    file: Path,
    pulled: Document,
    tree: Tree,
    now: Document,
    the_plan: Plan,
) -> Pushed:
    applying.apply(session, pulled.page_id, pulled.space_id, the_plan)
    after_tree = load_tree(session, pulled.page_id)
    after = document(session, after_tree, pulled.url, file.with_suffix(""))
    problems = verify(the_plan, tree, now, after_tree, after)
    edited = file.read_text()
    write(file, after)
    if problems:
        die("after the push: " + "; ".join(problems))
    unexpected = list(
        difflib.unified_diff(
            edited.splitlines(), after.lines, "your file", "Notion now", lineterm=""
        )
    )
    return Pushed(the_plan, unexpected)


def verify(
    the_plan: Plan, tree: Tree, now: Document, after_tree: Tree, after: Document
) -> list[str]:
    """Check that only the planned blocks changed, and that every comment thread
    is still on the page, anchored to its text."""
    problems = []
    touched = {op.view.id for op in the_plan.ops if not isinstance(op, Insert)}
    for vid, view in now.views.items():
        if vid in touched:
            continue
        a = after.views.get(vid)
        if a is None:
            problems.append(f"block {vid} is no longer on the page")
        elif (a.content and a.content.key()) != (view.content and view.content.key()):
            problems.append(f"block {vid} changed although the plan didn't change it")

    def properties(t: Tree) -> dict:
        return {
            k: v for k, v in (t.page().get("properties") or {}).items() if k != "title"
        }

    if properties(after_tree) != properties(tree):
        problems.append("the page's properties changed")
    for did, disc in tree.discussions.items():
        if disc.get("alive") is False:
            continue
        a = after_tree.discussions.get(did)
        parent = after_tree.blocks.get(str((a or {}).get("parent_id")))
        if (
            not a
            or a.get("alive") is False
            or not parent
            or parent.get("alive") is False
        ):
            problems.append(f"comment thread {did} is no longer on the page")
            continue
        if disc.get("context") and ["m", did] not in [
            d for seg in title_of(parent) if len(seg) > 1 for d in seg[1]
        ]:
            problems.append(f"comment thread {did} is no longer anchored to its text")
    return problems


def describe(pulled: Document, the_plan: Plan) -> list[str]:
    """The plan, one change per paragraph, for a person to check."""
    out = []
    for op in the_plan.ops:
        if isinstance(op, Update):
            v = op.view
            what = "diagram" if v.kind == "d2" else "title" if v.id == TITLE else v.kind
            threads = (
                f" ({op.threads} comment thread(s) stay attached)" if op.threads else ""
            )
            out.append(f"Update {what} at line {v.own_start + 1}{threads}:")
            if v.kind == "d2":
                out.append(
                    "  re-render its image, replacing the image block"
                    " (its comment threads move to the new one)"
                )
            old, new = text_of(op.old).split("\n"), text_of(op.new).split("\n")
            diff = difflib.unified_diff(old, new, n=2, lineterm="")
            out += [f"  {line}" for line in list(diff)[2:]]
        elif isinstance(op, Delete):
            v = op.view
            out.append(f"Delete {v.kind} at line {v.own_start + 1}:")
            out += [f"  - {line}" for line in pulled.lines[v.own_start : v.own_end]]
        else:
            where = (
                "after the previous new block"
                if op.after_insert
                else (f"after block {op.after}" if op.after else "first in its parent")
            )
            out.append(f"Insert {op.new.kind} {where}:")
            out += [f"  + {line}" for line in text_of(op.new).split("\n")]
        out.append("")
    return out


def text_of(content: Content) -> str:
    """The content as the file shows it."""
    if content.kind in ("code", "d2"):
        return display(content.title)
    return richtext.to_markdown(richtext.from_notion(content.title))


def log_plan(pulled: Document, the_plan: Plan) -> None:
    for line in describe(pulled, the_plan):
        log(line)
