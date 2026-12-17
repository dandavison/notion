from delta_notion.cli import skill_text


def test_the_skill_includes_every_commands_help() -> None:
    text = skill_text()
    assert "{{" not in text
    for command in ("show", "pull", "push", "review"):
        assert f"Usage: notion {command} " in text
