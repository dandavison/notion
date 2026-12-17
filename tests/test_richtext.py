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
    visible,
    with_kept_spans,
)

B = frozenset({("b", "")})
I = frozenset({("i", "")})
C = frozenset({("c", "")})
NONE: frozenset[tuple[str, str]] = frozenset()


def NO_NAMES(code: str, arg: str) -> None:
    return None


def NAMES(code: str, arg: str) -> str | None:
    return {"u": "@Ada Lovelace", "d": "@2026-12-31"}.get(code)


MENTION = [
    ["‣", [["u", "ada"]]],
    [" said so on "],
    ["‣", [["d", {"start_date": "2026-12-31", "type": "date"}]]],
]


def test_every_argument_of_a_decoration_is_kept() -> None:
    title = [["‣", [["p", "page-id", "space-id"]]], ["x", [["d", {"start_date": "d"}]]]]
    assert to_notion(from_notion(title)) == title


def test_mentions_show_as_names() -> None:
    shown = visible(from_notion(MENTION), NAMES)
    assert to_markdown(shown) == "@Ada Lovelace said so on @2026-12-31"


def test_an_edit_keeps_mentions_live() -> None:
    old = from_notion(MENTION)
    new = from_markdown("Yes, @Ada Lovelace said so on @2026-12-31!")
    assert to_notion(with_kept_spans(new, kept_spans(old, NAMES))) == [
        ["Yes, "],
        ["‣", [["u", "ada"]]],
        [" said so on "],
        ["‣", [["d", {"start_date": "2026-12-31", "type": "date"}]]],
        ["!"],
    ]


def test_an_edit_removing_a_mention_is_refused() -> None:
    old = from_notion(MENTION)
    with pytest.raises(LostSpan, match="the mention '@Ada Lovelace' no longer occurs"):
        with_kept_spans(
            from_markdown("Someone said so on @2026-12-31"), kept_spans(old, NAMES)
        )


def test_a_mention_delta_notion_cannot_name_is_refused() -> None:
    with pytest.raises(Unrepresentable):
        visible(from_notion([["‣", [["p", "page-id"]]]]), NAMES)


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
    new = with_kept_spans(
        from_markdown("Alpha was **EDITED** twice."), kept_spans(old, NO_NAMES)
    )
    assert to_notion(new) == [
        ["Alpha was "],
        ["EDITED", [["b"], ["m", "d1"]]],
        [" twice."],
    ]


def test_an_edit_removing_a_comments_text_is_refused() -> None:
    old = from_notion([["Alpha "], ["EDITED", [["m", "d1"]]]])
    with pytest.raises(LostSpan):
        with_kept_spans(from_markdown("Alpha changed"), kept_spans(old, NO_NAMES))


def test_an_edit_repeating_a_comments_text_is_refused() -> None:
    old = from_notion([["x "], ["EDITED", [["m", "d1"]]]])
    with pytest.raises(LostSpan):
        with_kept_spans(from_markdown("EDITED x EDITED"), kept_spans(old, NO_NAMES))


def test_a_mark_spanning_decorations_is_kept() -> None:
    span = KeptSpan("a b", frozenset({("m", "d1")}))
    new = with_kept_spans([("a", B), (" b", NONE)], [span])
    assert new == [("a", B | span.decorations), (" b", span.decorations)]


@pytest.mark.parametrize("md", ["**unclosed", "a ] b", "[x] y", "`code"])
def test_markdown_that_is_not_notion_text_is_refused(md: str) -> None:
    with pytest.raises(Unrepresentable):
        from_markdown(md)
