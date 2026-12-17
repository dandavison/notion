import pytest

from delta_notion.richtext import (
    KeptSpan,
    LostSpan,
    Unrepresentable,
    from_markdown,
    from_notion,
    kept_spans,
    to_markdown,
    to_notion,
    with_kept_spans,
)

B = frozenset({("b", "")})
I = frozenset({("i", "")})
C = frozenset({("c", "")})
NONE: frozenset[tuple[str, str]] = frozenset()


@pytest.mark.parametrize(
    "title",
    [
        [["plain"]],
        [["Problem:", [["b"]]], [" We want"]],
        [["a "], ["code", [["c"]]], [" and "], ["it", [["i"]]]],
        [["bold code", [["b"], ["c"]]]],
        [["struck", [["s"]]]],
        [["link", [["a", "https://x.y/z"]]]],
        [["bold link", [["b"], ["a", "https://x.y"]]]],
        [["5 * 3 [x] ~ \\ `"]],
        [["new\nline"]],
    ],
)
def test_markdown_round_trips(title: list) -> None:
    segments = from_notion(title)
    assert from_markdown(to_markdown(segments)) == segments


def test_adjacent_segments_with_equal_decorations_are_merged() -> None:
    assert from_notion([["a"], ["b"], ["c", [["b"]]]]) == [("ab", NONE), ("c", B)]


@pytest.mark.parametrize(
    "title",
    [
        [["‣", [["u", "user-id"]]]],
        [["‣", [["d", {"type": "date"}]]]],
        [["x`y", [["c"]]]],
    ],
)
def test_text_markdown_cannot_hold_is_refused(title: list) -> None:
    with pytest.raises(Unrepresentable):
        to_markdown(from_notion(title))


def test_comment_marks_are_left_out_of_markdown() -> None:
    segments = from_notion([["Alpha "], ["EDITED", [["m", "d1"]]], [" by set."]])
    assert to_markdown(segments) == "Alpha EDITED by set."


def test_an_edit_keeps_a_comment_mark_on_its_text() -> None:
    old = from_notion([["Alpha "], ["EDITED", [["m", "d1"]]], [" by set."]])
    new = with_kept_spans(from_markdown("Alpha was **EDITED** twice."), kept_spans(old))
    assert to_notion(new) == [
        ["Alpha was "],
        ["EDITED", [["b"], ["m", "d1"]]],
        [" twice."],
    ]


def test_an_edit_removing_a_comments_text_is_refused() -> None:
    old = from_notion([["Alpha "], ["EDITED", [["m", "d1"]]]])
    with pytest.raises(LostSpan):
        with_kept_spans(from_markdown("Alpha changed"), kept_spans(old))


def test_an_edit_repeating_a_comments_text_is_refused() -> None:
    old = from_notion([["x "], ["EDITED", [["m", "d1"]]]])
    with pytest.raises(LostSpan):
        with_kept_spans(from_markdown("EDITED x EDITED"), kept_spans(old))


def test_a_mark_spanning_decorations_is_kept() -> None:
    span = KeptSpan("a b", frozenset({("m", "d1")}))
    new = with_kept_spans([("a", B), (" b", NONE)], [span])
    assert new == [("a", B | span.decorations), (" b", span.decorations)]


@pytest.mark.parametrize("md", ["**unclosed", "a ] b", "[x] y", "`code"])
def test_markdown_that_is_not_notion_text_is_refused(md: str) -> None:
    with pytest.raises(Unrepresentable):
        from_markdown(md)
