"""`notion`: work on Notion pages as Markdown files."""

import os
import sys
from pathlib import Path
from typing import Annotated

import typer

from delta_notion import comments, sync
from delta_notion.api import NotionError, Session, load_tree, page_id_of, page_url
from delta_notion.confirm import confirm
from delta_notion.render import display

app = typer.Typer(
    help="Work on Notion pages as Markdown files: pull a page to a file, edit it, "
    "and push the edits back as changes to just the blocks you edited.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
    rich_markup_mode=None,
    context_settings={"help_option_names": ["-h", "--help"], "max_content_width": 88},
)

Profile = Annotated[
    str | None, typer.Option(help='Chrome profile logged into Notion, e.g. "Profile 1"')
]


@app.command()
def show(
    url: Annotated[str, typer.Argument(help="the page's URL")],
    profile: Profile = None,
) -> None:
    """Print a page as Markdown, followed by its comment threads. Writes no file."""
    session = Session.from_chrome(profile)
    tree = load_tree(session, page_id_of(url))
    doc = sync.document(session, tree, url, None)
    print(doc.markdown(), end="")
    threads = comments.threads_json(session, tree, doc)["threads"]
    if threads:
        print("\n## Comments\n")
    for t in threads:
        heading = (
            f'On "{t["quote"]}"'
            if "quote" in t
            else (f'On "{t["context"][:60]}"' if "context" in t else "On the page")
        )
        print(f"### {heading}{' (resolved)' if t['resolved'] else ''}\n")
        for c in t["comments"]:
            print(f"- **{c['author']}** ({c.get('created_at', '')}): {c['body']}")
        print()


@app.command()
def pull(
    url_or_file: Annotated[
        str, typer.Argument(help="the page's URL, or a file pulled before")
    ],
    file: Annotated[
        Path | None, typer.Argument(help="the Markdown file to write")
    ] = None,
    with_comments: Annotated[
        bool,
        typer.Option(
            "--comments",
            help="import the page's comment threads "
            "into delta tui's threads on the file",
        ),
    ] = False,
    profile: Profile = None,
) -> None:
    """Write a page to a Markdown file in a git repository, and its images to a
    directory beside it named after it. Refuses to overwrite edits made since the
    last pull that git has not committed."""
    if file is None:
        file = Path(url_or_file)
        url = sync.url_in_frontmatter(file)
        if not url:
            raise NotionError(f"no URL given and no `notion-url` in {file}")
    else:
        url = url_or_file
    sync.pull(Session.from_chrome(profile), url, file.resolve(), with_comments)


@app.command()
def push(
    file: Annotated[Path, typer.Argument(help="a file written by `notion pull`")],
    yes: Annotated[bool, typer.Option("--yes", help="push without asking")] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="print the changes and stop")
    ] = False,
    profile: Profile = None,
) -> None:
    """Push the file's edits since the pull to the page, as changes to the blocks
    edited. Prints the changes and asks first. Refuses:

    \b
    - a block changed in Notion since the pull;
    - deleting a block that has comment threads;
    - an edit that drops the text a comment thread is anchored to;
    - edits delta-notion can't make exactly (mentions, tables, images, ...).

    After pushing it checks that no other block changed and that every comment
    thread is still anchored, then rewrites the file as Notion now has it."""
    file = file.resolve()
    session = Session.from_chrome(profile)
    pulled, tree, now, plan = sync.plan_push(session, file)
    if not plan:
        print("nothing to push", file=sys.stderr)
        return
    title = display((tree.page().get("properties") or {}).get("title"))
    if dry_run:
        sync.log_plan(pulled, plan)
        return
    if not yes and not confirm(pulled, plan, title):
        raise NotionError("not pushed")
    pushed = sync.push(session, file, pulled, tree, now, plan)
    print(
        f"pushed {len(plan.ops)} change(s) to {page_url(pulled.page_id)}",
        file=sys.stderr,
    )
    if pushed.unexpected:
        print("Notion renders the page differently from your file:", file=sys.stderr)
        for line in pushed.unexpected:
            print(line, file=sys.stderr)


@app.command()
def review(
    url_or_file: Annotated[
        str, typer.Argument(help="the page's URL, or a file pulled before")
    ],
    file: Annotated[
        Path | None, typer.Argument(help="the Markdown file to pull the page to")
    ] = None,
    profile: Profile = None,
) -> None:
    """Open a pulled file in delta tui. Given a URL, first pull the page to the
    file with its comment threads, as `notion pull --comments` does."""
    if file is None:
        file = Path(url_or_file)
        if not file.is_file():
            raise NotionError(
                f"no file {file}; to pull a page, give its URL and a file"
            )
    else:
        sync.pull(Session.from_chrome(profile), url_or_file, file.resolve(), True)
    root, _ = sync.worktree(file.resolve())
    os.chdir(root)
    os.execvp("delta", ["delta", "tui", str(file.resolve())])


@app.command()
def skill() -> None:
    """Print the skill for agents using these commands."""
    print(skill_text(), end="")


def skill_text() -> str:
    import re
    from importlib.resources import files

    group = typer.main.get_group(app)
    root = group.make_context("notion", [], resilient_parsing=True)

    def help_of(match: re.Match[str]) -> str:
        name = match.group(1)
        if not name:
            text = group.get_help(root)
        else:
            cmd = group.get_command(root, name)
            if cmd is None:
                raise NotionError(f"the skill refers to no command {name!r}")
            ctx = cmd.make_context(name, [], parent=root, resilient_parsing=True)
            text = cmd.get_help(ctx)
        return f"```\n{text}\n```"

    template = (files("delta_notion") / "skill.md").read_text()
    return re.sub(r"\{\{help ?(\w*)\}\}", help_of, template)


def main() -> None:
    try:
        app()
    except NotionError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
