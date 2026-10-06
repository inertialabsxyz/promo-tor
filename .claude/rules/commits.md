# Commits

**Gate:** `make check` (lint + type-check + test) must pass before every commit. No exceptions.
(Docs-only commits made before the Makefile exists are the sole exception.)

**Auto-commit:** Commit each logical change as it is completed, without waiting to be asked. Use judgment to determine when a change is coherent and complete — do not commit mid-feature or bundle unrelated changes.

**Message format:** `type(scope): short description`

- `type` — `feat`, `fix`, `refactor`, `test`, `docs`, `chore`
- `scope` — the package or module. Common scopes:
  - App layers: `api`, `store`, `approvals`, `scheduler`, `publisher`, `config`
  - Campaign agent: `agent`, `proposals`, `metrics`, `evals`
  - Review console: `console`
  - Integrations: `promokit`, `webhooks`, `hosting`
  - Channels: `landing`, `email`, `x`, `instagram`
  - Cross-cutting: `schemas`, `auth`, `invariants`, `tests`, `docs`, `repo`, `ci`
- Description — imperative, lowercase, no period. 72 characters total max.

```
feat(approvals): bind each approval to the approved content hash
fix(scheduler): skip items whose approval was voided after scheduling
feat(webhooks): void dependent approvals on event fact change
feat(proposals): expire open proposals when the event is cancelled
test(invariants): assert a publish retry never double-posts
docs(repo): document the campaign item status lifecycle
```

**Scope:** One logical change per commit. Don't bundle unrelated fixes.

**Branches:** Work on a branch, never directly on `main`. Name it `type/short-name`
(e.g. `feat/scheduler-grace-window`, `docs/campaign-agent`); phased builds use
`feat/phase-<id>-<short-name>` with the phase ID from requirements §13 (e.g. `feat/phase-a2-scheduler`).
