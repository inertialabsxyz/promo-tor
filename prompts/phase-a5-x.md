# Step 4 — Phase A.5: X

**Branch:** `feat/phase-a5-x`
**Depends on:** A.3 and A.4 merged to `main`

**Prompt:**

You are implementing Phase A.5 (X) of promo-tor. The specification is
`docs/promo-tor-requirements.md` ("requirements") and `docs/promo-tor-architecture.md`
("architecture"). Read requirements **FR-7, FR-11, NFR-3, §9** and **EV-6, EV-8, EV-9**, and
architecture **§3, §5, §11, §13** before writing code, then `CLAUDE.md` and `.claude/rules/`.
This phase lets an organisation connect an X account through OAuth and publishes approved
social posts to it. It does not build Instagram.

### Context (what A.1–A.4 delivered — you can rely on this)

- Campaigns, versions, approvals, event intake, audit, host webhooks (A.1); scheduling and the
  publish pipeline (A.2); landing page and poster hosting (A.3); encrypted connections and the
  Resend email adapter (A.4). `make check` is green.
- `connections/crypto.py` and `connections/service.py` (A.4) store, read, expire and disconnect
  credentials per organisation and channel. Use them; do not change their behaviour.
- The pipeline calls `ChannelAdapter.validate`, `publish` and `reconcile` (architecture §11)
  and handles retries, idempotency and status changes. An adapter only talks to its channel,
  and reports failures as `TransientError` or `PermanentError` with a `failure_code`.
  `channels/email.py` is a worked example of an adapter and its tests.
- X social items have content `text` only; X posts are text only (architecture §5, §19 item 2).
- Frozen contracts: `config.py` (the X and OAuth settings already exist), `schemas/`, `db/`
  (the `connections` and `oauth_states` tables already exist), `channels/base.py`,
  `channels/registry.py`, `worker.py`, `api/app.py`.
- Your stubs, already wired in:
  - `connections/oauth.py` — `refresh_due` is already in the worker's `PERIODIC_TASKS`
  - `channels/x.py` — already in the channel registry
  - the OAuth routes in `api/routes/connections.py` (`/oauth/start`, `/oauth/callback`)
- Instagram (A.6) will reuse `connections/oauth.py`. Build the shared parts — state handling,
  the token-refresh loop — channel-neutral, with X as the first provider.

### Your Task

1. **Check X's current API documentation and pricing first** (requirements §9): the OAuth 2.0
   PKCE flow, scopes, the post-creation endpoint, how post metrics are read, the rate limits,
   and whether the access tier assumed covers both posting and metrics. If something material
   differs from architecture §11 or §13, update the architecture doc in this PR and say so in
   the PR body.
2. `connections/oauth.py` — OAuth state creation and verification (single use, expiring,
   bound to the organisation), the X authorisation-code exchange with PKCE, and `refresh_due`:
   refresh tokens near expiry; on failure mark the connection `expired` and count it (NFR-5).
3. OAuth routes for `x` in `api/routes/connections.py` — start returns the authorise URL;
   callback stores the encrypted tokens and the account reference (FR-7). Least-privilege
   scopes (NFR-3).
4. `channels/x.py`, using `httpx`:
   - `validate` — within X's weighted 280-character limit.
   - `publish` — create the post; return its ID and permalink (FR-11).
   - `reconcile` — X has no idempotency key: look for the text among the account's recent
     posts, and treat X's duplicate-content rejection as "already published".
   - A rate-limit response is a `TransientError`; a revoked or expired token is
     `PermanentError("connection_expired")` and marks the connection `expired`.
   - `fetch_metrics` — aggregate public metrics for a published post.
5. Record the X responses you rely on as test fixtures. Tests:
   - `tests/invariants/test_ev08_x.py` — over-length text is rejected at approval and never
     reaches the API; the text sent is the approved text.
   - `tests/invariants/test_ev09_x.py` — tokens, client secret and PKCE verifier never appear
     in any API response or log record, including on errors.
   - Idempotency: a timeout after X accepted the post results in exactly one post.
   - Integration: OAuth start and callback, publish through the pipeline against
     `httpx.MockTransport`, token refresh with the fake clock, refresh failure → `expired` →
     the next due item fails with `connection_expired`, disconnect.
   - A callback with an unknown, expired or reused state is rejected.

### Do Not Touch

- Frozen files (listed above) — read only. If one needs changing, stop and report (or, for a
  schema change you cannot avoid, follow architecture §3.1).
- `connections/crypto.py`, `connections/service.py`, `channels/email.py` and the non-OAuth
  routes in `api/routes/connections.py` — A.4's.
- `hosting/`, `channels/landing.py` — A.3's. `scheduler/`, `publisher/`, `channels/fake.py` —
  A.2's. `campaigns/`, `approvals/`, `events/`, `audit/`, `webhooks/`, `promokit/` — A.1's.
- `channels/instagram.py` and the Instagram branch of the OAuth routes — A.6's. Leave them as
  stubs returning `501`.
- `metrics/`, `agent/`, `proposals/`, `evals/` — A.7's stubs.
- Existing invariant modules. Add new test files.

### Verification

```bash
make check                        # → pass
uv run pytest tests/invariants -q # → all earlier invariants plus test_ev08_x, test_ev09_x pass
grep -rn 'NotImplementedError' src/promotor/channels/x.py
                                  # → no output
grep -n 'NotImplementedError' src/promotor/connections/oauth.py
                                  # → only lines marked "Phase A.6 stub"
```

Confirm `POST /v1/connections/instagram/oauth/start` still returns `501`. Then run the review
gate and open the draft PR (`.claude/rules/review-gate.md`, `.claude/rules/pull-requests.md`).
