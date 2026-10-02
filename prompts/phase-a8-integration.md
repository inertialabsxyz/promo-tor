# Step 7 — Phase A.8: Integration and verification

**Branch:** `feat/phase-a8-integration`
**Depends on:** A.7 merged to `main`

**Prompt:**

You are running the final integration phase of promo-tor's Phase A build. The specification
is `docs/promo-tor-requirements.md` ("requirements") and `docs/promo-tor-architecture.md`
("architecture"). Read both in full, then `CLAUDE.md` and `.claude/rules/`. Phases A.1 to A.7
are merged. This phase adds no features. It proves the pieces work together, checks every
requirement against the code, removes anything out of scope, and brings the docs up to date.

### Context (what A.1–A.7 delivered — you can rely on this)

- A.1 — scaffold, frozen contracts, campaigns, edits, approvals, event intake, audit, host
  webhooks.
- A.2 — scheduling, the publish pipeline, pause/resume, the kill switch, the fake channel.
- A.3 — landing page and poster hosting on an S3-compatible store.
- A.4 — encrypted connections and email through Resend.
- A.5 — OAuth helpers and X. A.6 — Instagram.
- A.7 — metrics intake, the campaign agent, proposals, the eval set.
- `make check` is green with one invariant module per EV-1 to EV-14 (plus per-channel modules
  for EV-8 and EV-9). No `NotImplementedError` stubs remain.
- Parts of the system were built against each other's stubs and mocks: A.3 and A.4 in
  parallel, and every adapter against a mocked pipeline contract. Those seams are what this
  phase validates.

### Your Task

1. **End-to-end tests** in `tests/integration/test_end_to_end.py`, through the public API
   only, with the fake clock, fake promo-kit, in-memory asset store, `httpx.MockTransport`
   for Resend, X and Instagram, and the scripted agent model:
   - the user story in requirements §7: one approval session, then the landing page, email,
     and announce, mid-cycle and last-call posts on both platforms all go out at their times;
   - a date change mid-campaign: unpublished items need re-approval and nothing stale goes
     out; published items are untouched and the host is told;
   - cancellation mid-campaign: nothing further publishes and the landing page is replaced;
   - sell-out: pending items pause, the agent proposes a replacement, accepting it publishes
     the replacement and cancels the original;
   - a worker restart between ticks loses nothing and duplicates nothing;
   - an expired connection fails only that channel's items, with a clear status.
2. **Requirements trace.** Add `docs/requirements-trace.md`: one row for every FR-1 to FR-19,
   NFR-1 to NFR-8 and EV-1 to EV-14, naming the module that implements it and the test that
   proves it. For any row you cannot fill, fix the gap with a `fix(...)` commit and a
   regression test — or, if it cannot be done in this phase, list it under "Gaps".
3. **Contract check against promo-kit.** Compare `promokit/client.py` and
   `tests/fakes/promokit.py` with promo-kit's published contract
   (`github.com/inertialabsxyz/promo-kit`, `docs/promo-kit-architecture.md` §5). Fix any drift.
4. **Scope sweep.** Check the code against requirements §3 "Out of scope" and §2 "Non-goals",
   and against architecture §3.2. Remove anything that is out of scope: any agent action that
   takes effect without acceptance, any recipient-level data, any analytics beyond what
   FR-15 names, any UI.
5. **Secrets and PII sweep.** Search the repo, fixtures and recorded responses for real
   credentials, tokens and email addresses. Remove any found and report them in the PR body.
6. **Run it for real, locally.** `docker compose up` the API, the worker and Postgres with
   `PROMOTOR_ENABLED_CHANNELS=fake`; create an organisation, a campaign, approve, and watch an
   item publish. Fix anything that only shows up outside the tests.
7. **Docs.** Update `README.md` (status, how to run, how to configure each channel),
   `CLAUDE.md` (status line), the architecture doc wherever the build diverged from it, and
   add `docs/deployment.md`: environment variables, the Neon pooled and direct URLs, the
   migration step, running the worker, rotating the encryption key, and the R2, Resend, X and
   Meta setup each need.
8. **Evals.** If `PROMOTOR_ANTHROPIC_API_KEY` is available, run `make test-eval` across the candidate
   models (`EVAL_MODELS`) and record the comparison table in the PR body. If not, say so; do not invent
   results.

### Do Not Touch

- Do not add features, endpoints, settings or channels. A gap against the requirements is a
  `fix(...)`; anything else is out of scope for this phase.
- `docs/promo-tor-requirements.md` — read only. If the build shows a requirement is wrong or
  unclear, list it in the PR body for the owner to decide.
- `.claude/` and `prompts/` — read only.
- Do not weaken, skip or delete an invariant test to make something pass.

### Verification

```bash
make check                        # → pass
pytest tests/invariants -q # → EV-1 to EV-14 all pass
pytest tests/integration/test_end_to_end.py -q
                                  # → all six scenarios pass
grep -rn 'NotImplementedError("Phase A' src/promotor
                                  # → no output
grep -c '^| \(FR\|NFR\|EV\)-' docs/requirements-trace.md
                                  # → 41 (19 FR + 8 NFR + 14 EV)
docker compose up -d && curl -s localhost:8000/healthz
                                  # → {"status":"ok"}
```

The definition of done is requirements §12: every invariant exists as a test and is green
under `make check`, and every requirement in the trace has an implementation and a test. Then
run the review gate and open the draft PR (`.claude/rules/review-gate.md`,
`.claude/rules/pull-requests.md`). List under "Gaps" in the PR body anything Phase A still
lacks before it can go live.
