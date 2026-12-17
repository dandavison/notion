test:
	uv run pytest -q

# Prints each test as it finishes; the whole run takes several minutes.
test-notion:
	uv run pytest -v -m notion

lint:
	uv run ruff format --check src tests
	uv run ruff check src tests
	uv run ty check src tests

.PHONY: test test-notion lint

# The owner's copy of the skill.
skill:
	uv run notion skill > ~/.claude-personal/skills/delta-notion/SKILL.md

.PHONY: skill
