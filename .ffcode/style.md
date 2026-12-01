# Project style (deviations and additions to ffcode-core)

Only what differs from the general rules in `ffcode-core`. Empty = general rules apply.

## Deviations
<!-- rule id from checklist.md -> what applies here and why -->
- N4: no formatter; the limit is 120 (`config.toml`), older lines may exceed it (in the lint baseline).
- U2: the UI is Italian only: texts are written inline, no i18n layer.

## Project conventions
<!-- naming, layering, where things live, language of comments/docs -->
- UI texts, code comments, docstrings and docs in Italian; identifiers and commit messages in English.
- Simple and readable, no speculative abstraction; comments only for the *why*.
- Logic in `app/services/`, thin `app/api/`; reuse `forms.parse` and the shared React components (`frontend/src/components/`).
- Unit tests for `services/` and parsing, smoke tests of the main flows with the Flask client; bug fixes start from a regression test.
- A change to commands, layers, env variables or conventions updates `.ffcode/context.md` and `README.md` in the same task.
