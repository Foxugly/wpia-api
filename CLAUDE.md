# CLAUDE.md

wpia-api: Django/DRF API of **WPIA**, a RAG assistant on the water-polo rules. SPA:
`wpia-frontend`. Fleet rules: `~/.claude/CLAUDE.md`, `OPERATIONS.md`. Copied from
`Flashcards_server`; mirror it when in doubt.

**Public repo:** no secret, no personal data, no real rulebook text (copyright).

- Accounts: self-registration or invitation, both by a mailed link that sets the password
  (`apps/accounts/services`); TOTP for the superadmin. Each account has a plan (« formule »)
  capping its questions per day (`apps/chat/quota.py`), plus a global daily cap.
- Errors are `{code, detail}`: raise `apps.api.errors.ServiceError`.
- PostgreSQL + pgvector everywhere (no SQLite).
- Tests: `STATE=DEV DB_PORT=5433 .venv/Scripts/python.exe -m pytest -q --basetemp=.pytest_tmp`
- Lint: `ruff check .` / `ruff format .`
- Schema: `manage.py spectacular --file openapi-schema.yaml --validate`
- Lock: `uv pip compile requirements.in --generate-hashes --universal --python-version 3.14 -o requirements.txt`
