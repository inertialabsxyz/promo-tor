# Step 3 — Phase A.3: Landing page and poster hosting

**Branch:** `feat/phase-a3-hosting`
**Depends on:** A.2 merged to `main`
**Runs in parallel with:** A.4 (Email). Merge this phase first (requirements D8).

**Prompt:**

You are implementing Phase A.3 (Landing page and poster hosting) of promo-tor. The
specification is `docs/promo-tor-requirements.md` ("requirements") and
`docs/promo-tor-architecture.md` ("architecture"). Read requirements **FR-8, FR-9, D6, D10**
and **EV-8**, and architecture **§3, §5, §11, §12** before writing code, then `CLAUDE.md` and
`.claude/rules/`. This phase publishes approved landing pages and posters to a public,
S3-compatible asset store and expires them. It does not build email or social channels.

### Context (what A.1 and A.2 delivered — you can rely on this)

- Campaigns, versions, approvals, event intake, audit and host webhooks (A.1); scheduling and
  the publish pipeline with a recording fake channel (A.2). `make check` is green.
- Poster images are already stored by content hash in the `blobs` table. Landing items carry
  `poster_sha256` and `template_version` in their content (architecture §5).
- The pipeline calls `ChannelAdapter.validate`, `publish` and `reconcile` (architecture §11)
  and handles retries, idempotency and status changes. An adapter only talks to its channel.
- Frozen contracts: `config.py` (the asset-store and landing settings already exist),
  `schemas/`, `db/` (the `hosted_assets` table already exists), `channels/base.py`,
  `channels/registry.py`, `worker.py`, `api/app.py`.
- Your stubs, already wired in:
  - `hosting/store.py`, `hosting/landing.py`, `hosting/poster.py`, `hosting/expiry.py`
  - `channels/landing.py` — already in the channel registry
  - `hosting.expiry.expire_due` — already in the worker's `PERIODIC_TASKS`
  - `hosting.expiry.replace_with_cancelled` — a **hook** that currently does nothing and is
    already called by A.1's event-cancellation code
- `hosting.poster.ensure_public_jpeg` is used later by the Instagram phase. Keep its signature.

### Your Task

1. `hosting/store.py` — the `AssetStore` protocol and `R2AssetStore` over the S3 API
   (architecture §12). Add `tests/fakes/asset_store.py` (in memory). Test `R2AssetStore`
   offline against a mocked S3 endpoint.
2. `hosting/poster.py` — publish the PNG; `ensure_public_jpeg` produces the JPEG derivative at
   a fixed quality (FR-9). Record both in `hosted_assets`. Unit-test the conversion.
3. `hosting/landing.py` — render the landing page from a versioned Jinja2 template: meta title
   and description, sanitised body HTML, the poster, and the `Event` JSON-LD (FR-8). The same
   content and template version must always produce the same bytes.
4. `channels/landing.py` — `validate` (architecture §11 table), `publish` (upload poster, render,
   upload page; return the public URL), `reconcile`, and `fetch_metrics` returning `None`.
5. `hosting/expiry.py` — `expire_due` and `replace_with_cancelled` per architecture §12, using
   `Settings.landing_expiry_days` and `Settings.landing_expiry_action`. Add the "event has
   ended" and "cancelled" page templates.
6. Tests:
   - `tests/invariants/test_ev08_landing.py` — the adapter rejects content that breaks its
     constraints, and what it uploads is exactly what the approved content renders to.
   - Integration: approve and publish a landing page through the pipeline with the in-memory
     store; expiry at the configured time with the fake clock; replacement on cancellation.
   - Script injection in `body_html` does not reach the published page.

### Do Not Touch

- Frozen files (listed above) — read only. If one needs changing, stop and report.
- `pyproject.toml`, `uv.lock` — every dependency you need is already declared. If one is
  missing, stop and report; a lockfile edit would conflict with the parallel phase.
- `connections/`, `channels/email.py`, `api/routes/connections.py` — Phase A.4 is working on
  these right now, in parallel. Do not open them.
- `scheduler/`, `publisher/`, `channels/fake.py` — A.2's. `campaigns/`, `approvals/`, `events/`,
  `audit/`, `webhooks/`, `promokit/` — A.1's. Call them; do not edit them.
- `channels/x.py`, `channels/instagram.py`, `metrics/`, `agent/`, `proposals/`, `evals/` — later
  phases' stubs. Leave them as stubs.
- Shared test files from earlier phases. Add new test files; do not edit existing invariant
  modules.

### Verification

```bash
make check                        # → pass
uv run pytest tests/invariants -q # → all earlier invariants plus test_ev08_landing pass
grep -rn 'NotImplementedError' src/promotor/hosting src/promotor/channels/landing.py
                                  # → no output
git diff --name-only main...HEAD | grep -E 'connections/|channels/email|routes/connections'
                                  # → no output (nothing of A.4's was touched)
```

End to end, with the in-memory store: create a campaign, approve the landing item, run a
worker tick, and confirm the item is `published` with a public URL and the stored HTML contains
the JSON-LD. Then run the review gate and open the draft PR (`.claude/rules/review-gate.md`,
`.claude/rules/pull-requests.md`).
