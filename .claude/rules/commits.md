# Commits

**Gate:** `make check` (lint + type-check + test) must pass before every commit. No exceptions.
(Docs-only commits made before the Makefile exists are the sole exception.)

**Auto-commit:** Commit each logical change as it is completed, without waiting to be asked. Use judgment to determine when a change is coherent and complete — do not commit mid-feature or bundle unrelated changes.

**Message format:** `type(scope): short description`

- `type` — `feat`, `fix`, `refactor`, `test`, `docs`, `chore`
- `scope` — the package or module. Common scopes:
  - App layers: `api`, `store`, `approvals`, `scheduler`, `publisher`, `config`
  - Integrations: `promokit`, `webhooks`, `hosting`
  - Channels: `landing`, `email`, `x`, `instagram`
  - Cross-cutting: `schemas`, `auth`, `invariants`, `tests`, `docs`, `repo`, `ci`
- Description — imperative, lowercase, no period. 72 characters total max.

```
feat(approvals): bind each approval to the approved content hash
fix(scheduler): skip items whose approval was voided after scheduling
feat(webhooks): void dependent approvals on event fact change
test(invariants): assert a publish retry never double-posts
docs(repo): document the campaign item status lifecycle
```

**Scope:** One logical change per commit. Don't bundle unrelated fixes.
