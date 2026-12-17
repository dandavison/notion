"""Asking before a push. Separate so that it can be replaced."""

import sys

from delta_notion.plan import Plan
from delta_notion.render import Document
from delta_notion.sync import describe


def confirm(pulled: Document, plan: Plan, title: str) -> bool:
    for line in describe(pulled, plan):
        print(line, file=sys.stderr)
    if not sys.stdin.isatty():
        print(
            "not asking: stdin is not a terminal; pass --yes to push", file=sys.stderr
        )
        return False
    answer = input(f"Push {len(plan.ops)} change(s) to Notion page {title!r}? [y/N] ")
    return answer.strip().lower() == "y"
