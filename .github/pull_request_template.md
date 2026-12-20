## What and why

<!-- What changes for the person using pepo, and why it is needed. -->

## How it was checked

<!-- The test commands you ran and what you tried by hand (inside tmux, outside tmux). -->

## Checklist

- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] Tests for the change, run with `uv run pytest <paths>` (they use temp dirs, never `~/.pepo`)
- [ ] UI text is English and lives in `src/pepo/tui/i18n/en.d/*.json`
- [ ] Rules taken from orca cite the orca `path:line`; a nearly verbatim port is listed in `THIRD_PARTY_NOTICES.md`
- [ ] A daemon RPC or schema change updates `src/pepo/contracts` (version, models, migration) and its tests
- [ ] `CHANGELOG.md` has a line under Unreleased for anything a user would notice
