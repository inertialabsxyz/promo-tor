# Step 5 — Phase A.6: Instagram

**Branch:** `feat/phase-a6-instagram`
**Depends on:** A.5 merged to `main`

**Prompt:**

You are implementing Phase A.6 (Instagram) of promo-tor. The specification is
`docs/promo-tor-requirements.md` ("requirements") and `docs/promo-tor-architecture.md`
("architecture"). Read requirements **FR-7, FR-9, FR-11, D6, NFR-3, §9** and **EV-6, EV-8,
EV-9**, and architecture **§3, §5, §11, §12, §13** before writing code, then `CLAUDE.md` and
`.claude/rules/`. This phase lets an organisation connect an Instagram Business or Creator
account and publishes approved posts — poster plus caption — to it. It is the last channel.

### Context (what A.1–A.5 delivered — you can rely on this)

- Campaigns, versions, approvals, event intake, audit, host webhooks (A.1); scheduling and the
  publish pipeline (A.2); landing page and poster hosting (A.3); encrypted connections and the
  Resend email adapter (A.4); OAuth helpers and the X adapter (A.5). `make check` is green.
- `hosting.poster.ensure_public_jpeg(sha256)` (A.3) returns the public URL of the poster's
  JPEG derivative. Instagram social items carry `text` and `poster_sha256` (architecture §5).
- `connections/oauth.py` (A.5) has channel-neutral state handling and the `refresh_due` loop,
  with X as its first provider. `connections/service.py` (A.4) stores credentials.
- The pipeline calls `ChannelAdapter.validate`, `publish` and `reconcile`, passing a
  `Checkpoint` that persists across retries (architecture §11). `channels/x.py` and
  `channels/email.py` are worked examples; the email adapter shows a two-step publish with a
  checkpoint.
- Frozen contracts: `config.py` (the Instagram settings already exist), `schemas/`, `db/`,
  `channels/base.py`, `channels/registry.py`, `worker.py`, `api/app.py`.
- Your stubs, already wired in: `channels/instagram.py` (already in the registry), and the
  Instagram provider in `connections/oauth.py` and the OAuth routes, which return `501`.

### Your Task

1. **Check Meta's current documentation first** (requirements §9): the login flow for
   Instagram Business and Creator accounts, the scopes for basic access, content publishing
   and insights, the container-then-publish flow, image requirements, the publishing rate
   limit, long-lived token refresh, and whether publishing to the centre's own account through
   its own app needs app review. If something material differs from architecture §11 or §13,
   update the architecture doc in this PR and say so in the PR body.
2. Instagram provider in `connections/oauth.py` and its OAuth routes — code exchange,
   long-lived token, the account's ID as the account reference, refresh before expiry (FR-7).
   A personal account is refused with a clear error. Least-privilege scopes (NFR-3).
3. `channels/instagram.py`, using `httpx`:
   - `validate` — caption length and hashtag count; the poster exists, converts to JPEG and is
     within Instagram's aspect-ratio range (architecture §11 table).
   - `publish` — get the public JPEG URL, create the media container, save its ID to the
     checkpoint, wait for it to be ready, publish it, and return the media ID and permalink
     (FR-11).
   - `reconcile` — from the checkpointed container ID, find out whether it was already
     published; never publish a container twice and never create a second one needlessly.
   - Respect the publishing rate limit: over the limit is a `TransientError`. A revoked or
     expired token is `PermanentError("connection_expired")` and marks the connection `expired`.
   - `fetch_metrics` — aggregate insights for a published post.
4. Record the Graph API responses you rely on as test fixtures. Tests:
   - `tests/invariants/test_ev08_instagram.py` — the API receives a JPEG at a public URL and
     a caption within limits; the caption is the approved text and the image is derived from
     the approved poster hash.
   - `tests/invariants/test_ev09_instagram.py` — tokens and the app secret never appear in any
     API response or log record, including on errors.
   - Idempotency: a timeout after the container was created, and after it was published, each
     result in exactly one post.
   - Integration: OAuth start and callback, publish through the pipeline against
     `httpx.MockTransport` with the in-memory asset store, token refresh, refresh failure →
     item fails with `connection_expired`, disconnect.

### Do Not Touch

- Frozen files (listed above) — read only. If one needs changing, stop and report (or, for a
  schema change you cannot avoid, follow architecture §3.1).
- The shared and X parts of `connections/oauth.py`, and `channels/x.py` — A.5's. Add the
  Instagram provider; do not change how X works. All A.5 tests must still pass unchanged.
- `hosting/`, `channels/landing.py` — A.3's. Call `ensure_public_jpeg`; do not edit it.
- `connections/crypto.py`, `connections/service.py`, `channels/email.py` and the non-OAuth
  routes in `api/routes/connections.py` — A.4's. The X branch of the OAuth routes — A.5's.
- `scheduler/`, `publisher/`, `channels/fake.py` — A.2's. `campaigns/`, `approvals/`, `events/`,
  `audit/`, `webhooks/`, `promokit/` — A.1's.
- `metrics/`, `agent/`, `proposals/`, `evals/` — A.7's stubs.
- Existing invariant modules. Add new test files.

### Verification

```bash
make check                        # → pass
uv run pytest tests/invariants -q # → all earlier invariants plus test_ev08_instagram, test_ev09_instagram pass
grep -rn 'NotImplementedError' src/promotor/channels src/promotor/connections src/promotor/hosting
                                  # → no output (every channel is now implemented)
git diff main...HEAD -- src/promotor/channels/x.py
                                  # → no output
```

Then run the review gate and open the draft PR (`.claude/rules/review-gate.md`,
`.claude/rules/pull-requests.md`). In the PR body, state the result of the app-review check
from step 1.
