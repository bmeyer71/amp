# AMP Copilot instructions

## Project shape

- The Python package lives under `src/amp`, and tests live under `tests` with `pytest`.
- AMP is configuration-first. When a change touches mirror behavior or runtime settings, update the config model, validation, docs, and tests together.
- Shared test fixtures and builders live in `tests/conftest.py`; prefer extending those over duplicating setup in individual test modules.

## Contributor workflow

- Install contributor tooling with `uv sync --extra dev`.
- Run the full validation suite with `uv run tox`.
- Run targeted checks with `uv run tox -e py313`, `uv run tox -e ruff`, or `uv run tox -e mypy`.
- For focused test work, pass pytest selectors through tox, for example `uv run tox -e py313 -- tests/test_mirror_workflow.py -k rsync`.

## Mirror transport guidance

- Treat `rsync` as the primary differentiator for remote mirror work and keep the remote mirror examples centered on `rsync`.
- Keep `http`, `https`, and `file` support working, but do not redirect `rsync` work back into unrelated HTTP/HTTPS investigations unless the task explicitly asks for that.
- When changing transport behavior, review `src/amp/config.py`, `src/amp/transport.py`, `src/amp/mirror_sync.py`, `docs/configuration.md`, `docs/transport-support.md`, and the mirror workflow tests together.

## Test expectations

- Prefer temporary on-disk repositories in tests over external network dependencies.
- Use pytest fixtures and plain `assert` statements instead of `unittest.TestCase` helpers.
- For CLI behavior, assert both the exit code and the important JSON payload fields.
