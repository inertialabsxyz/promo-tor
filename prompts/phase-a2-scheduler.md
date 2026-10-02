# Step 2 — Phase A.2: Scheduler and publish pipeline

**Branch:** `feat/phase-a2-scheduler`
**Depends on:** A.1 merged to `main`

**Prompt:**

You are implementing Phase A.2 (Scheduler and publish pipeline) of promo-tor. The
specification is `docs/promo-tor-requirements.md` ("requirements") and
`docs/promo-tor-architecture.md` ("architecture"). Read requirements **FR-4, FR-5, FR-12,
NFR-2, D2** and **§12**, and architecture **§3, §5, §6, §10, §11** before writing code, then
`CLAUDE.md` and `.claude/rules/`. This phase schedules approved items and publishes them
through a fake channel, exactly once. It does not build any real channel.

### Context (what A.1 delivered — you can rely on this)

- A working FastAPI app, Postgres schema, `make check`, and the test fakes for the clock,
  promo-kit and the host webhook receiver.
- Campaigns, content versions, approvals, event-change intake, audit trail and the host
  webhook outbox are implemented. Status changes go through `campaigns/lifecycle.py`.
- Frozen contracts you build against and must not change: `config.py`, `clock.py`,
  `hashing.py`, `schemas/`, `db/`, `api/app.py`, `worker.py`, `channels/base.py`,
  `channels/registry.py`.
- Your stubs, already wired in:
  - `scheduler/offsets.py`, `scheduler/service.py` — includes three **hooks** that currently
    do nothing and are already called by A.1's code: `assign_default_slots`,
    `recompute_default_slots`, `on_approved`.
  - `publisher/pipeline.py` — `run_due` is already in the worker's `PERIODIC_TASKS`.
  - `channels/fake.py` — already in the channel registry.
  - `api/routes/schedule.py` — routes exist and return `501` until your services work.
- `agent.triggers.enqueue` is a Phase A.7 hook that does nothing yet. You call it; you do not
  implement it.

### Your Task

1. `scheduler/offsets.py` — default slot calculation per architecture §10.1, as pure functions
   of the campaign's creation time, the offset-aware `eventDate` and `Settings`. Unit-test it,
   including an event in a non-UTC offset and an event with no `eventDate`.
2. `scheduler/service.py` — implement the three hooks, slot overrides and "publish now"
   (FR-4), the late-approval rule in architecture §6, pause, resume and cancel for one item,
   and the kill switch for an event and for the whole organisation (FR-12).
3. `api/routes/schedule.py` — make the A.2 routes in architecture §7 work.
4. `channels/fake.py` — the recording fake in architecture §11: records every `publish` call
   with the content it received, and can be told to raise `TransientError` or `PermanentError`,
   to time out, or to succeed on the channel without returning (to simulate a crash).
5. `publisher/pipeline.py` — `run_due` exactly as architecture §10.2, and recovery as §10.3.
   Call `agent.triggers.enqueue` when an item is published and when it fails. Write the
   `item.published` and `item.failed` outbox events and audit entries.
6. Metrics for scheduled, published and failed items and publish latency (NFR-5).
7. Invariant modules, each driving the pipeline with the fake clock and the fake channel:
   - `test_ev01_no_publish_without_approval.py`
   - `test_ev02_approved_bytes_only.py`
   - `test_ev05_cancellation_is_final.py` (event cancellation and both kill switches)
   - `test_ev06_idempotent_publishing.py` (timeout, crash after the channel accepted, two
     workers ticking at once)
   - `test_ev07_schedule_correctness.py` (time zones, the grace window, a restart mid-schedule)
8. Integration tests for the schedule routes, and a test that a failing task in the worker
   loop does not stop the others.

### Do Not Touch

- Frozen files (listed above) — read only. If one needs changing, stop and report.
- `campaigns/`, `approvals/`, `events/`, `audit/`, `webhooks/`, `promokit/`, `auth.py` — A.1's
  modules. Call them; do not edit them. If A.1 fails to call one of your hooks where
  architecture §3.1 says it should, that is an A.1 bug: fix the call site in a separate
  `fix(...)` commit with a regression test, and say so in the PR body.
- `channels/landing.py`, `channels/email.py`, `channels/x.py`, `channels/instagram.py`,
  `hosting/`, `connections/`, `metrics/`, `agent/`, `proposals/`, `evals/` — later phases'
  stubs. Leave them as stubs.

### Verification

```bash
make check                        # → pass
uv run pytest tests/invariants -q # → EV-1, EV-2, EV-3, EV-4, EV-5, EV-6, EV-7, EV-9, EV-10 pass
grep -rn 'NotImplementedError("Phase A' src/promotor/scheduler src/promotor/publisher src/promotor/channels/fake.py
                                  # → no output (the pipeline's own handling of an unbuilt adapter does not match)
grep -rn '\.publish(' src/promotor --include='*.py' | grep -v 'publisher/pipeline.py' | grep -v 'channels/'
                                  # → no output (only the pipeline calls an adapter's publish)
```

End to end, with `PROMOTOR_ENABLED_CHANNELS=fake` and the fake promo-kit: create a campaign,
approve an item, set its slot to now, run one worker tick, and confirm the item is `published`
and the audit trail shows the approval and the publish. Then run the review gate and open the
draft PR (`.claude/rules/review-gate.md`, `.claude/rules/pull-requests.md`).
