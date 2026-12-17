"""Pull and push pages in Notion. Each test makes its own page under the page
"delta-notion tests", in the private page that `DELTA_NOTION_TEST_PARENT`
gives, and archives it if the test passes."""

import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from delta_notion import sync
from delta_notion.api import NotionError, Record, Session, Tree, load_tree, page_url
from delta_notion.plan import Refused
from delta_notion.render import title_of, user_name
from tests.pages import (
    B,
    Built,
    archive,
    create_database,
    create_in_notion,
    list_op,
    png,
    set_op,
)

pytestmark = pytest.mark.notion

PARENT = os.environ.get(
    "DELTA_NOTION_TEST_PARENT", "3c78fc56-7738-803c-b9d0-f10ffeadfdbd"
)
ROOT_TITLE = "delta-notion tests"


@pytest.fixture(scope="session")
def session() -> Session:
    return Session.from_chrome(os.environ.get("DELTA_NOTION_PROFILE"))


@pytest.fixture(scope="session")
def root(session: Session) -> tuple[str, str]:
    """The page the tests' pages go under, and its space."""
    parent = session.records("block", [PARENT])[PARENT]
    children = session.records("block", parent.get("content") or [])
    for bid, block in children.items():
        if block.get("alive") is not False and title_of(block) == [[ROOT_TITLE]]:
            return bid, parent["space_id"]
    built = create_in_notion(session, PARENT, parent["space_id"], ROOT_TITLE, [])
    return built.page_id, parent["space_id"]


class Page:
    def __init__(self, session: Session, built: Built, file: Path) -> None:
        self.session = session
        self.built = built
        self.file = file
        self.url = page_url(built.page_id)

    def pull(self) -> str:
        sync.pull(self.session, self.url, self.file, with_comments=False)
        return self.file.read_text()

    def edit(self, old: str, new: str) -> None:
        text = self.file.read_text()
        assert text.count(old) == 1, f"{old!r} occurs {text.count(old)} times"
        self.file.write_text(text.replace(old, new))

    def push(self) -> sync.Pushed:
        pulled, tree, now, plan = sync.plan_push(self.session, self.file)
        return sync.push(self.session, self.file, pulled, tree, now, plan)

    def tree(self) -> Tree:
        return load_tree(self.session, self.built.page_id)

    def block(self, text: str) -> Record:
        bid = self.built.ids[text]
        return self.session.records("block", [bid])[bid]


@pytest.fixture
def make_page(
    session: Session,
    root: tuple[str, str],
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> Iterator:
    made: list[str] = []
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)

    def make(
        blocks: list[B], database: str | None = None, props: dict | None = None
    ) -> Page:
        parent, table = (database, "collection") if database else (root[0], "block")
        built = create_in_notion(
            session, parent, root[1], request.node.name, blocks, table, props
        )
        made.append(built.page_id)
        return Page(session, built, tmp_path / "page.md")

    yield make
    rep = getattr(request.node, "rep_call", None)
    if rep is not None and rep.passed:
        for page_id in made:
            archive(session, page_id, root[0], root[1])


PAGE = [
    B("text", "Alpha has a comment.", threads=["comment"]),
    B("text", "Beta has a block comment.", threads=["block"]),
    B("text", "Gamma."),
    B("toggle", "A toggle", [B("text", "Inside the toggle.")]),
    B("bulleted_list", "item one", [B("bulleted_list", "nested")]),
    B("bulleted_list", "item two"),
    B("code", "print(1)", props={"language": [["Python"]]}),
]


def records_except(tree: Tree, ids: set[str]) -> dict[str, tuple]:
    """What each block holds, other than those given and the page."""
    return {
        bid: (
            b.get("type"),
            b.get("properties"),
            b.get("content"),
            b.get("discussions"),
        )
        for bid, b in tree.blocks.items()
        if bid not in ids and bid != tree.page_id
    }


def test_pulling_and_pushing_without_edits_pushes_nothing(make_page) -> None:
    page = make_page(PAGE)
    page.pull()
    _, _, _, plan = sync.plan_push(page.session, page.file)
    assert not plan


def test_edits_change_only_the_blocks_edited(make_page) -> None:
    page = make_page(PAGE)
    page.pull()
    before = page.tree()
    page.edit("Gamma.", "Gamma, **edited**.")
    page.edit("- item two\n", "- item two\n- item three\n")
    pushed = page.push()
    assert pushed.unexpected == []
    after = page.tree()
    gamma = page.built.ids["Gamma."]
    new = [b for b in after.children(page.built.page_id) if b not in before.blocks]
    assert records_except(after, {gamma, *new}) == records_except(before, {gamma})
    assert title_of(after.blocks[gamma]) == [["Gamma, "], ["edited", [["b"]]], ["."]]
    assert [title_of(after.blocks[b]) for b in new] == [[["item three"]]]


def test_an_edit_keeps_comment_threads_on_their_text(make_page) -> None:
    page = make_page(PAGE)
    page.pull()
    page.edit("Alpha has a comment.", "Alpha **still** has a comment!")
    page.edit("Beta has a block comment.", "Beta still has a block comment.")
    page.push()
    alpha, beta = (
        page.block("Alpha has a comment."),
        page.block("Beta has a block comment."),
    )
    [did] = alpha["discussions"]
    assert title_of(alpha) == [
        ["Alpha "],
        ["still", [["b"]]],
        [" has a "],
        ["comment", [["m", did]]],
        ["!"],
    ]
    assert len(beta["discussions"]) == 1
    assert title_of(beta) == [["Beta still has a block comment."]]


def test_edits_that_would_lose_a_comment_thread_are_refused(make_page) -> None:
    page = make_page(PAGE)
    page.pull()
    before = page.tree()
    page.edit("Alpha has a comment.", "Alpha has nothing.")
    with pytest.raises(Refused, match="detach a comment thread"):
        sync.plan_push(page.session, page.file)
    page.edit("Alpha has nothing.", "Alpha has a comment.")
    page.edit("Beta has a block comment.\n\n", "")
    with pytest.raises(Refused, match="never deletes comment threads"):
        sync.plan_push(page.session, page.file)
    assert records_except(page.tree(), set()) == records_except(before, set())


def test_an_edit_in_notion_since_the_pull_is_kept(make_page) -> None:
    page = make_page(PAGE)
    page.pull()
    gamma = page.built.ids["Gamma."]
    page.session.save(
        [
            {
                "pointer": {
                    "table": "block",
                    "id": gamma,
                    "spaceId": page.tree().space_id,
                },
                "path": ["properties", "title"],
                "command": "set",
                "args": [["Gamma, from Notion."]],
            }
        ],
        page.tree().space_id,
    )
    page.edit("Alpha has a comment.", "Alpha has a comment, from the file.")
    page.push()
    assert title_of(page.block("Gamma.")) == [["Gamma, from Notion."]]
    assert "Gamma, from Notion." in page.file.read_text()
    page.edit("Gamma, from Notion.", "Gamma, from the file.")
    page.push()
    assert title_of(page.block("Gamma.")) == [["Gamma, from the file."]]


def test_a_block_edited_in_notion_since_the_pull_is_refused(make_page) -> None:
    page = make_page(PAGE)
    page.pull()
    gamma = page.built.ids["Gamma."]
    page.session.save(
        [
            {
                "pointer": {
                    "table": "block",
                    "id": gamma,
                    "spaceId": page.tree().space_id,
                },
                "path": ["properties", "title"],
                "command": "set",
                "args": [["Gamma, from Notion."]],
            }
        ],
        page.tree().space_id,
    )
    page.edit("Gamma.", "Gamma, from the file.")
    with pytest.raises(Refused, match="changed in Notion since the pull"):
        sync.plan_push(page.session, page.file)


@pytest.mark.skipif(not shutil.which("d2-render"), reason="needs d2-render")
def test_a_diagram_is_added_then_edited_keeping_its_comment_thread(make_page) -> None:
    page = make_page(PAGE)
    page.pull()
    page.edit("Gamma.\n", "Gamma.\n\n```d2\na -> b\n```\n")
    page.push()
    tree = page.tree()
    children = tree.children(page.built.page_id)
    image_id = children[children.index(page.built.ids["Gamma."]) + 1]
    assert tree.blocks[image_id]["type"] == "image"
    # Comment on the image, as a reviewer would.
    did, cid = str(uuid.uuid4()), str(uuid.uuid4())
    space = tree.space_id
    page.session.save(
        [
            set_op(
                "discussion",
                did,
                space,
                {
                    "id": did,
                    "version": 1,
                    "parent_id": image_id,
                    "parent_table": "block",
                    "resolved": False,
                    "comments": [cid],
                    "space_id": space,
                    "type": "default",
                    "alive": True,
                },
            ),
            set_op(
                "comment",
                cid,
                space,
                {
                    "id": cid,
                    "version": 1,
                    "parent_id": did,
                    "parent_table": "discussion",
                    "text": [["on the diagram"]],
                    "alive": True,
                    "created_by_id": page.session.user_id,
                    "created_by_table": "notion_user",
                    "created_time": int(time.time() * 1000),
                    "space_id": space,
                },
            ),
            list_op(image_id, "discussions", did, space),
        ],
        space,
    )
    page.pull()
    page.edit("a -> b", "a -> c")
    page.push()
    tree = page.tree()
    children = tree.children(page.built.page_id)
    new_image = children[children.index(page.built.ids["Gamma."]) + 1]
    assert new_image != image_id
    assert tree.blocks[new_image]["discussions"] == [did]
    toggle = tree.blocks[children[children.index(new_image) + 1]]
    [code] = toggle["content"]
    assert title_of(tree.blocks[code]) == [["a -> c"]]
    assert "```d2\na -> c\n```" in page.file.read_text()


def test_notions_own_export_matches_the_pushed_file(make_page) -> None:
    """Notion's Markdown export, made by Notion, as a check independent of how
    delta-notion reads the page."""
    if not shutil.which("notion-fetch"):
        pytest.skip("needs notion-fetch")
    page = make_page(PAGE)
    page.pull()
    page.edit("Gamma.", "Gamma, **edited**.")
    page.edit("Inside the toggle.\n", "Inside the toggle.\n\nAlso inside.\n")
    page.push()
    export = subprocess.run(
        ["notion-fetch", page.url, "--no-comments"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "Gamma, **edited**." in export
    assert (
        export.index("Inside the toggle.")
        < export.index("Also inside.")
        < export.index("item one")
    )


def test_pull_refuses_to_overwrite_edits(make_page) -> None:
    page = make_page(PAGE)
    page.pull()
    page.edit("Gamma.", "Gamma, edited.")
    with pytest.raises(NotionError, match="has edits since it was last pulled"):
        page.pull()


PLAIN = [["Plain Text"]]

RICH = [
    B("header", "Heading one"),
    B("text", "Intro."),
    B(
        "sub_header",
        "A toggle heading",
        [
            B("text", "Under the heading."),
            B("image", file=png((30, 30, 200))),
            B("toggle", "d2 source", [B("code", "x -> y", props={"language": PLAIN})]),
        ],
        format={"toggleable": True},
    ),
    B(
        "text",
        "A toggleable paragraph",
        [B("bulleted_list", "child item")],
        format={"toggleable": True},
    ),
    B("toggle", "A toggle list", [B("text", "In the toggle.")]),
    B("image", file=png((30, 200, 30))),
    B("toggle", "diagram code", [B("code", "p -> q", props={"language": PLAIN})]),
    B("image", file=png()),
    B("text", "After the image."),
    B("code", "print(1)", props={"language": [["Python"]]}),
    B("code", "plain words", props={"language": PLAIN}),
    B("numbered_list", "first"),
    B("numbered_list", "second"),
    B("to_do", "task", props={"checked": [["Yes"]]}),
    B("quote", "quoted"),
    B("divider"),
    B("text", "End."),
]


def test_a_page_of_every_kind_of_block_pulls_and_pushes_nothing(make_page) -> None:
    page = make_page(RICH)
    text = page.pull()
    for fragment in [
        (
            "## Heading one\n\nIntro.\n\n<details><summary><h2>A toggle heading</h2>"
            "</summary>\n\nUnder the heading.\n\n```d2\nx -> y\n```\n\n</details>"
        ),
        "<details><summary>A toggleable paragraph</summary>\n\n- child item\n\n</details>",
        "<details><summary>A toggle list</summary>\n\nIn the toggle.\n\n</details>",
        "```d2\np -> q\n```",
        "```python\nprint(1)\n```\n\n```text\nplain words\n```",
        "1. first\n2. second\n- [x] task",
        "> quoted\n\n---\n\nEnd.",
    ]:
        assert fragment in text
    [image] = [ln for ln in text.splitlines() if ln.startswith("![")]
    assert (page.file.parent / image[image.index("(") + 1 : -1]).read_bytes() == png()
    _, _, _, plan = sync.plan_push(page.session, page.file)
    assert not plan


def test_a_diagram_in_a_toggle_heading_is_edited(make_page) -> None:
    page = make_page(RICH)
    page.pull()
    before = page.tree()
    heading = page.built.ids["A toggle heading"]
    old_image = before.children(heading)[1]
    page.edit("x -> y", "x -> z")
    pushed = page.push()
    assert pushed.unexpected == []
    after = page.tree()
    _, new_image, toggle = after.children(heading)
    assert new_image != old_image and after.blocks[new_image]["type"] == "image"
    [code] = after.children(toggle)
    assert title_of(after.blocks[code]) == [["x -> z"]]
    assert records_except(after, {old_image, new_image, code, heading}) == (
        records_except(before, {old_image, code, heading})
    )


def test_blocks_under_toggles_are_edited_and_added(make_page) -> None:
    page = make_page(RICH)
    page.pull()
    page.edit("Under the heading.", "Under the heading, edited.")
    page.edit("- child item\n", "- child item\n- child two\n")
    page.edit("<summary>A toggle list</summary>", "<summary>A renamed toggle</summary>")
    page.edit("In the toggle.\n", "In the toggle.\n\nAlso in the toggle.\n")
    pushed = page.push()
    assert pushed.unexpected == []
    tree = page.tree()
    toggleable = page.built.ids["A toggleable paragraph"]
    assert [title_of(tree.blocks[c]) for c in tree.children(toggleable)] == [
        [["child item"]],
        [["child two"]],
    ]
    toggle = page.built.ids["A toggle list"]
    assert title_of(tree.blocks[toggle]) == [["A renamed toggle"]]
    assert [title_of(tree.blocks[c]) for c in tree.children(toggle)] == [
        [["In the toggle."]],
        [["Also in the toggle."]],
    ]
    assert title_of(page.block("Under the heading.")) == [
        ["Under the heading, edited."]
    ]


def test_editing_an_image_is_refused(make_page) -> None:
    page = make_page(RICH)
    text = page.pull()
    [image] = [ln for ln in text.splitlines() if ln.startswith("![")]
    page.edit(image, image.replace("![]", "![a caption]"))
    with pytest.raises(Refused, match="can't edit image blocks"):
        sync.plan_push(page.session, page.file)


SCHEMA = {
    "title": {"name": "Name", "type": "title"},
    "st": {
        "name": "Status",
        "type": "select",
        "options": [{"id": "o1", "value": "Draft", "color": "gray"}],
    },
    "ow": {"name": "Owner", "type": "person"},
    "dt": {"name": "Due", "type": "date"},
    "tx": {"name": "Notes", "type": "text"},
}


@pytest.fixture(scope="session")
def database(session: Session, root: tuple[str, str]) -> str:
    """The test database's collection, made once under the root page."""
    page = session.records("block", [root[0]])[root[0]]
    children = session.records("block", page.get("content") or [])
    for block in children.values():
        if (
            block.get("type") == "collection_view_page"
            and block.get("alive") is not False
        ):
            return block["collection_id"]
    return create_database(
        session, root[0], root[1], "delta-notion test database", SCHEMA
    )


def test_a_database_pages_properties_are_shown_and_kept(
    make_page, database, session
) -> None:
    props = {
        "st": [["Draft"]],
        "ow": [["‣", [["u", session.user_id]]]],
        "dt": [["‣", [["d", {"type": "date", "start_date": "2026-12-31"}]]]],
        "tx": [["some notes"]],
    }
    page = make_page(PAGE, database=database, props=props)
    text = page.pull()
    user = session.records("notion_user", [session.user_id])[session.user_id]
    assert (
        "notion-properties:\n"
        '  "Status": "Draft"\n'
        f'  "Owner": "@{user_name(user)}"\n'
        '  "Due": "2026-12-31"\n'
        '  "Notes": "some notes"\n'
        "---\n"
    ) in text
    _, _, _, plan = sync.plan_push(page.session, page.file)
    assert not plan
    page.edit("Gamma.", "Gamma, edited.")
    page.edit("# test_a_database", "# Renamed test_a_database")
    page.push()
    tree = page.tree()
    assert {k: v for k, v in tree.page()["properties"].items() if k != "title"} == props
    assert tree.page()["properties"]["title"][0][0].startswith(
        "Renamed test_a_database"
    )
    page.edit('"Status": "Draft"', '"Status": "Done"')
    with pytest.raises(Refused, match="frontmatter"):
        sync.plan_push(page.session, page.file)


def test_an_edit_keeps_mentions_live(make_page, session, root) -> None:
    date = {"type": "date", "start_date": "2026-12-31"}
    mentions = [
        ["‣", [["u", session.user_id]]],
        [" wrote about "],
        ["‣", [["p", root[0]]]],
        [" on "],
        ["‣", [["d", date]]],
    ]
    page = make_page([B("text", mentions), *PAGE])
    text = page.pull()
    first = page.tree().children(page.built.page_id)[0]
    as_stored = title_of(page.tree().blocks[first])
    user = user_name(session.records("notion_user", [session.user_id])[session.user_id])
    line = f"@{user} wrote about @{ROOT_TITLE} on @2026-12-31"
    assert line in text
    page.edit(line, f"Yes: @{user} wrote about @{ROOT_TITLE} on @2026-12-31.")
    page.push()
    assert title_of(page.tree().blocks[first]) == [["Yes: "], *as_stored, ["."]]
    page.edit(f"@{ROOT_TITLE}", "the tests")
    with pytest.raises(Refused, match="would detach a comment thread or mention"):
        sync.plan_push(page.session, page.file)
