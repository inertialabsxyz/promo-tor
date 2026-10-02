# Step 1 — Phase A.1: Foundation

**Branch:** `feat/phase-a1-foundation`
**Depends on:** nothing (first phase)

**Prompt:**

You are implementing Phase A.1 (Foundation) of promo-tor. The specification is two documents:
`docs/promo-tor-requirements.md` ("requirements") and `docs/promo-tor-architecture.md`
("architecture"). Read both in full before writing code, then `CLAUDE.md` and every file in
`.claude/rules/`. This phase scaffolds the project, freezes the shared contracts, stubs every
later module, and implements campaigns, edits, approvals, event-change intake, the audit trail
and host webhooks. It does not schedule or publish anything.

### Context (what exists when you start)

- The repo is docs-only: `README.md`, `CLAUDE.md`, `docs/`, `.claude/`, `prompts/`. There is no
  code, no `Makefile` and no `.gitignore`.
- promo-kit is a separate, existing service. Its API contract is in its own repo
  (`github.com/inertialabsxyz/promo-kit`, `docs/promo-kit-architecture.md` §5) and summarised in
  architecture §9. You build a client for it and a fake of it; you never call the real one.
- Later phases depend on what you freeze here. Seven more agents will build against your
  contracts without being able to change them, so follow architecture §3–§8 and §11 exactly.

### Your Task

**Part A — Scaffold**

1. Create the project per architecture §2: `pyproject.toml` (Python 3.13, `uv`, `src/promotor`)
   declaring every dependency in §2, including those only later phases use, so that no later
   phase edits `pyproject.toml` or `uv.lock`; `ruff`, `mypy --strict` and `pytest` configuration, `.gitignore`, `Dockerfile`,
   `docker-compose.yml` with a Postgres 17 service, and `.env.example` listing every setting in
   architecture §15 with no real values.
2. Create the `Makefile` with the targets in `.claude/rules/testing.md` (`check`, `lint`,
   `typecheck`, `test`, `test-unit`, `fix`) plus `db-up`, `migrate`, `run`, `worker` and
   `evals` (the last runs `python -m evals.run`, a Phase A.7 stub).
3. Add a GitHub Actions workflow that runs `make check` against a Postgres service container.

**Part B — Frozen contracts**

4. `config.py` — `Settings` with every field in architecture §15, including the ones later
   phases use.
5. `clock.py`, `hashing.py` — architecture §5. Unit-test the canonical form and the hash.
6. `db/models.py`, `db/session.py` and one initial Alembic migration containing **every** table
   in architecture §4, including the tables later phases use.
7. `schemas/` — Pydantic models for every request and response in architecture §7, including
   later phases' endpoints. Unknown fields are rejected. No model has a credential field or a
   field for recipient personal data.
8. `channels/base.py` and `channels/registry.py` — architecture §11.
9. `api/app.py`, `api/deps.py`, `api/errors.py` — the app factory, every router registered,
   the error shape and status codes in architecture §7 (validation errors are `400`;
   `NotImplementedError` is `501`).
10. `worker.py` — the tick loop and `PERIODIC_TASKS` in architecture §10.4.

**Part C — Stubs for later phases** (architecture §3.1)

11. Create every later-phase file in architecture §3 with final typed signatures. Service
    functions raise `NotImplementedError("Phase A.N")` and carry a
    `# Phase A.N stub — owner implements` comment. The five hooks in the architecture §3.1
    table do nothing instead of raising. Later phases' route files exist and call their stubs.

**Part D — Phase A.1 features**

12. `auth.py` and `admin.py` — API-key auth (only the key's hash is stored), the `X-Actor`
    header, webhook signing and verification (architecture §7, §8), and the CLI that creates
    an organisation and issues a key (shown once). NFR-3.
13. `promokit/client.py` — architecture §9. Add `tests/fakes/promokit.py`.
14. `campaigns/service.py`, `campaigns/lifecycle.py` and the campaign and item routes — FR-1,
    FR-2; architecture §5, §6, §9. Includes downloading the poster into `blobs` and creating
    `derived` versions of dependent items when the poster changes. Also expose the two
    operations proposal acceptance (A.7, architecture §14.4) will call: add one item to a
    campaign (origin `proposal`) and add a version with source `proposal`.
15. `approvals/service.py` and the approve route — FR-3; architecture §5. Approval calls the
    `on_approved` hook and, once adapters exist, `ChannelAdapter.validate`.
16. `events/service.py` and the changes route — FR-6, D4; architecture §8.1.
17. `webhooks/outbound.py` — FR-13; architecture §8.2. Add `tests/fakes/host.py`.
18. `audit/service.py` and `GET /v1/audit` — FR-14.
19. `observability.py` — architecture §16, including redaction of secrets from logs.

**Tests** (architecture §17)

20. Unit and integration tests for everything in Part D, plus `tests/fakes/clock.py`.
21. Invariant modules: `test_ev03_edits_void_approval.py`, `test_ev04_fact_changes_void_approval.py`,
    `test_ev09_secrets.py` (API keys and webhook secrets never appear in any response or log
    record), `test_ev10_no_recipient_pii.py` (a request carrying recipient data is rejected;
    no model or table has such a field).

### Do Not Touch

- Do not implement any stub owned by A.2–A.7: `scheduler/`, `publisher/`, `channels/fake.py`,
  `channels/landing.py`, `channels/email.py`, `channels/x.py`, `channels/instagram.py`,
  `hosting/`, `connections/`, `metrics/`, `agent/`, `proposals/`, `evals/`. Create them as
  stubs only.
- `docs/promo-tor-requirements.md` — read only. If the architecture doc is wrong or
  incomplete for this phase, fix it in the same PR and say so in the PR body.
- `.claude/` and `prompts/` — read only.

### Verification

```bash
make db-up && make migrate        # → migration applies cleanly to an empty database
make check                        # → pass (lint + type-check + tests incl. invariants)
uv run pytest tests/invariants -q # → EV-3, EV-4, EV-9, EV-10 modules pass
uv run python -m promotor.admin create-org --name "Test centre"
                                  # → prints an organisation ID and an API key, once
make run &                        # then, with that key:
curl -s localhost:8000/healthz    # → {"status":"ok"}
curl -s -o /dev/null -w '%{http_code}' localhost:8000/v1/campaigns
                                  # → 401
curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $KEY" \
  -X PUT localhost:8000/v1/items/00000000-0000-0000-0000-000000000000/schedule \
  -H 'content-type: application/json' -d '{"scheduled_at":"2030-01-01T10:00:00+00:00"}'
                                  # → 501 (Phase A.2 stub)
grep -rn 'NotImplementedError("Phase A' src/promotor | wc -l
                                  # → greater than 0; none of them in A.1-owned modules
```

Confirm that every table in architecture §4 and every path in architecture §7 exists (the
generated OpenAPI document lists all of them). Then run the review gate and open the draft PR
(`.claude/rules/review-gate.md`, `.claude/rules/pull-requests.md`).
