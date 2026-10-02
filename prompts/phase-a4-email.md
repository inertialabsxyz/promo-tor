# Step 3 — Phase A.4: Email

**Branch:** `feat/phase-a4-email`
**Depends on:** A.2 merged to `main`
**Runs in parallel with:** A.3 (Landing page and poster hosting). A.3 merges first
(requirements D8); rebase on `main` after it does.

**Prompt:**

You are implementing Phase A.4 (Email) of promo-tor. The specification is
`docs/promo-tor-requirements.md` ("requirements") and `docs/promo-tor-architecture.md`
("architecture"). Read requirements **FR-7, FR-10, D5, D10, NFR-3, NFR-4** and **EV-8, EV-9,
EV-10**, and architecture **§3, §5, §11, §13** before writing code, then `CLAUDE.md` and
`.claude/rules/`. This phase stores channel credentials encrypted and sends an approved email
as a Resend broadcast to a provider audience ID. It does not build OAuth or social channels.

### Context (what A.1 and A.2 delivered — you can rely on this)

- Campaigns, versions, approvals, event intake, audit and host webhooks (A.1); scheduling and
  the publish pipeline with a recording fake channel (A.2). `make check` is green.
- A campaign carries the host's `email_list_id`. Email content is `subject` and `body_html`,
  with promo-kit's `{{unsubscribe}}` placeholder in the body (architecture §5).
- The pipeline calls `ChannelAdapter.validate`, `publish` and `reconcile` (architecture §11)
  and handles retries, idempotency and status changes. An adapter only talks to its channel,
  and reports failures as `TransientError` or `PermanentError` with a `failure_code`.
- Frozen contracts: `config.py`, `schemas/` (connection models already exist), `db/` (the
  `connections` table already exists), `channels/base.py`, `channels/registry.py`, `worker.py`,
  `api/app.py`. `observability.py` already redacts secrets from logs.
- Your stubs, already wired in:
  - `connections/crypto.py`, `connections/service.py`
  - `channels/email.py` — already in the channel registry
  - `api/routes/connections.py` — the non-OAuth routes are yours; the OAuth routes are stubs
    for A.5 and A.6
- `connections/oauth.py` is A.5's stub. X and Instagram will reuse your `connections/service.py`,
  so keep it channel-neutral.

### Your Task

1. `connections/crypto.py` — encrypt and decrypt with `MultiFernet` from
   `Settings.credentials_encryption_keys`, so keys can be rotated (architecture §13). Unit-test
   rotation.
2. `connections/service.py` — store, read, list, mark `expired` or `revoked`, and disconnect a
   connection per organisation and channel (FR-7). Credentials are returned only to adapters,
   never to the API layer.
3. `api/routes/connections.py` — `GET /v1/connections`, `PUT /v1/connections/email` (API key
   and from-address) and `DELETE /v1/connections/{channel}` (architecture §7). Responses show
   status, account reference and scopes only.
4. `channels/email.py` — the Resend adapter, using `httpx` (architecture §11 table):
   - `validate` — subject, body and unsubscribe placeholder present.
   - `publish` — create a broadcast for the audience ID, save its ID to the checkpoint, then
     send it. Map `{{unsubscribe}}` to Resend's unsubscribe merge tag (D5).
   - `reconcile` — read the broadcast's status from the checkpointed ID; never send twice.
   - A missing connection is `PermanentError("connection_missing")`; a rejected key is
     `PermanentError("connection_expired")` and marks the connection `expired` (FR-7).
   - `fetch_metrics` — aggregate counts only. **Check Resend's current API documentation
     first.** If it exposes only per-recipient events, return `None`, ingest nothing, and say
     so in the PR body (architecture §19 item 7).
5. Check every Resend endpoint, field name and the merge tag against Resend's current
   documentation before coding; record the responses you rely on as test fixtures.
6. Tests:
   - `tests/invariants/test_ev08_email.py` — constraints enforced; the body sent is the
     approved body with only the unsubscribe mapping applied.
   - `tests/invariants/test_ev09_email.py` — the Resend key never appears in any API response
     or log record, including on errors.
   - `tests/invariants/test_ev10_email.py` — the adapter sends to an audience ID only; no
     request it makes contains a recipient address.
   - Idempotency: a timeout after the broadcast was created, and after it was sent, each
     result in exactly one send.
   - Integration: connect, publish an approved email through the pipeline against
     `httpx.MockTransport`, disconnect; an expired key fails the item with a clear status.

### Do Not Touch

- Frozen files (listed above) — read only. If one needs changing, stop and report.
- `pyproject.toml`, `uv.lock` — every dependency you need is already declared. If one is
  missing, stop and report; a lockfile edit would conflict with the parallel phase.
- `hosting/`, `channels/landing.py` — Phase A.3 is working on these right now, in parallel. Do
  not open them.
- `connections/oauth.py` and the OAuth routes in `api/routes/connections.py` — A.5's and
  A.6's. Leave them as stubs.
- `scheduler/`, `publisher/`, `channels/fake.py` — A.2's. `campaigns/`, `approvals/`, `events/`,
  `audit/`, `webhooks/`, `promokit/` — A.1's. Call them; do not edit them.
- `channels/x.py`, `channels/instagram.py`, `metrics/`, `agent/`, `proposals/`, `evals/` — later
  phases' stubs.
- Shared test files from earlier phases. Add new test files; do not edit existing invariant
  modules.

### Verification

```bash
make check                        # → pass
uv run pytest tests/invariants -q # → all earlier invariants plus the three *_email modules pass
grep -rn 'NotImplementedError' src/promotor/connections/crypto.py \
  src/promotor/connections/service.py src/promotor/channels/email.py
                                  # → no output
git diff --name-only main...HEAD | grep -E 'hosting/|channels/landing'
                                  # → no output (nothing of A.3's was touched)
```

Confirm `GET /v1/connections` after connecting email returns no key material. Then run the
review gate and open the draft PR (`.claude/rules/review-gate.md`,
`.claude/rules/pull-requests.md`).
