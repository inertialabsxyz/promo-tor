# Step 6 — Phase A.7: Campaign agent

**Branch:** `feat/phase-a7-campaign-agent`
**Depends on:** A.6 merged to `main`

**Prompt:**

You are implementing Phase A.7 (Campaign agent) of promo-tor. The specification is
`docs/promo-tor-requirements.md` ("requirements") and `docs/promo-tor-architecture.md`
("architecture"). Read requirements **D2, D5, D9, D10, FR-15 to FR-19, NFR-8** and **§12**
(EV-10 to EV-14 and "Agent evals"), and architecture **§3.2, §4, §5, §14, §15** before writing
code, then `CLAUDE.md` and `.claude/rules/`. This phase adds metrics intake, an LLM-backed
agent that reviews live campaigns, and the proposals staff accept or reject. The agent only
ever proposes: it never approves, publishes, schedules, cancels or edits anything.

### Context (what A.1–A.6 delivered — you can rely on this)

- The full publisher: campaigns, versions, approvals, event intake, audit, host webhooks
  (A.1); scheduling, the publish pipeline, pause/resume and the kill switch (A.2); landing
  page and poster hosting (A.3); email (A.4); X (A.5); Instagram (A.6). `make check` is green
  with EV-1 to EV-10 covered.
- Every channel adapter implements `fetch_metrics`, returning aggregate integers or `None`.
- `promokit/client.py` has `regenerate(asset, event, tweak_hint)`; `tests/fakes/promokit.py`
  fakes it.
- `campaigns/service.py`, `campaigns/lifecycle.py`, `approvals/service.py` and
  `scheduler/service.py` expose the operations that accepting a proposal needs: add an item,
  add a version, approve against a content hash, set a slot, pause, cancel.
- Frozen contracts: `config.py` (every agent and metrics setting already exists), `schemas/`
  (sales and proposal models already exist), `db/` (`sales_snapshots`, `metric_samples`,
  `agent_runs` and `proposals` already exist), `worker.py`, `api/app.py`.
- Your stubs, already wired in:
  - `metrics/service.py`, `proposals/service.py`, and `agent/model.py`, `tools.py`,
    `prompt.py`, `runner.py`, `triggers.py`
  - `api/routes/sales.py`, `api/routes/proposals.py` — routes exist and return `501`
  - `metrics.service.collect_due`, `proposals.service.expire_stale` and
    `agent.triggers.run_due` — already in the worker's `PERIODIC_TASKS`
  - `agent.triggers.enqueue` — a **hook** that currently does nothing and is already called
    when an event sells out, an item is published and an item fails
  - `tests/eval/` is empty and `make test-eval` already exists
- Sold-out already pauses the pending items (A.1). You add the replacement proposal.

### Your Task

**Part A — Metrics (FR-15; architecture §14.1)**

1. `metrics/service.py` and `api/routes/sales.py` — the signed sales webhook, and
   `collect_due`. Store aggregate integers only; reject any other shape.

**Part B — Proposals (FR-17, FR-18, FR-19; architecture §14.4)**

2. `proposals/service.py` — create (with the open-proposal cap and the snapshot of what the
   proposal was based on), the freshness rule, `expire_stale`, accept and reject. Accept runs
   in one transaction, re-checks freshness, and records the approval for the acting user
   against the content hash sent with the call. Write the `proposal.created` and
   `proposal.expired` outbox events and audit entries (FR-13, FR-14).
3. `api/routes/proposals.py` — the A.7 routes in architecture §7.

**Part C — The agent (FR-16, D9, NFR-8; architecture §14.2, §14.3)**

4. `agent/model.py` — the `AgentModel` protocol and `AnthropicAgentModel`. Check the current
   Anthropic Python SDK documentation for tool use before coding. The model name comes from
   `Settings.agent_model`. Add `tests/fakes/agent_model.py`, a scripted fake.
5. `agent/tools.py` — exactly the tools in architecture §14.3 and no others. The dispatcher
   is given read functions, `proposals.service.create` and `promokit.regenerate`, and nothing
   else.
6. `agent/prompt.py` — the system prompt: the agent's role, that raising no proposal is a
   valid outcome, the proposal kinds, the organisation's past rejection reasons, and the
   sold-out instruction (FR-19).
7. `agent/runner.py` — the bounded loop, with the turn, token and time limits from `Settings`,
   recording the outcome and token use on the `agent_runs` row and an audit entry for every
   run (FR-14).
8. `agent/triggers.py` — `enqueue` and `run_due` for the five triggers in architecture §14.2.
   Nothing runs when `Settings.agent_enabled` is false.
9. Metrics for agent runs, proposals by outcome and tokens used (NFR-5).

**Part D — Tests** (the agent's model is always the scripted fake)

10. Invariant modules:
    - `test_ev11_agent_only_proposes.py` — a fake model scripted to call every tool, and to
      ask for tools that do not exist, changes nothing except proposals; an open or rejected
      proposal never publishes; and an import check enforces architecture §3.2.
    - `test_ev12_acceptance_is_approval.py` — accepting records an approval by the acting user
      for exactly the accepted hash, including staff-edited content; a wrong hash is refused.
    - `test_ev13_stale_proposals_expire.py` — each staleness cause in architecture §14.4 makes
      accept fail: slot passed, base content changed, base slot changed, fact change,
      cancellation, sell-out, kill switch. The sold-out replacement is not expired by the
      sell-out that caused it.
    - `test_ev14_agent_failure_isolated.py` — a model that raises, hangs or exhausts its
      budget does not delay or block a due item's publish in the same tick.
    - Add a metrics module for EV-10: `test_ev10_metrics.py` — a sales or metric payload with
      recipient-level data is rejected and nothing of it is stored.
11. Integration tests: each trigger creates one pending run; the full path from a sales
    milestone to a proposal to acceptance to a published post; the sold-out path, where
    accepting the replacement cancels the paused original; rejection reasons appear in the
    next run's tool results; and `test_agent_disabled`: with `Settings.agent_enabled` false,
    no runs are created and publishing is unaffected.

**Part E — Evals (requirements §12; architecture §14.5)**

12. `tests/eval/golden/` — the golden set. At least: slow sales, an underperforming post, a
    sell-out, a failed publish, a healthy campaign (no proposal expected), a campaign already
    at the proposal cap, and a campaign where staff rejected the same idea before.
13. `tests/eval/` — pytest tests that run every scenario through the real
    `AnthropicAgentModel`, once per model in `EVAL_MODELS`, with promo-kit faked. Every
    assertion is code-checkable: no LLM judge and no manual scoring. Write a per-model summary
    (scenarios passed, tokens, cost, latency). Skip with a clear message when
    `PROMOTOR_ANTHROPIC_API_KEY` is not set. `make test-eval` runs them; `make check` does not.
14. Document in `tests/eval/README.md` what each assertion checks and how to read the
    comparison. If `PROMOTOR_ANTHROPIC_API_KEY` is available, run
    `EVAL_MODELS=claude-opus-5-5,claude-sonnet-5-5,claude-haiku-4-5-20251001 make test-eval`
    and put the summary in the PR body. If it is not, say so in the PR body; do not invent
    results.

### Do Not Touch

- Frozen files (listed above) — read only. If one needs changing, stop and report (or, for a
  schema change you cannot avoid, follow architecture §3.1).
- `approvals/`, `scheduler/`, `publisher/`, `campaigns/`, `events/`, `audit/`, `webhooks/`,
  `promokit/` — call them from `proposals/` and `metrics/`; do not edit them. If an earlier
  phase fails to call `agent.triggers.enqueue` where architecture §3.1 says it should, fix the
  call site in a separate `fix(...)` commit with a regression test and say so in the PR body.
- `channels/`, `hosting/`, `connections/` — the channel phases'. `agent/` must not import
  them at all (architecture §3.2).
- Existing invariant modules EV-1 to EV-9. They must pass unchanged.

### Verification

```bash
make check                        # → pass
pytest tests/invariants -q # → EV-1 to EV-14 all pass
grep -rn 'NotImplementedError("Phase A' src/promotor
                                  # → no output (no stubs remain)
grep -rnE '^(from|import) promotor\.(approvals|scheduler|publisher|channels)' src/promotor/agent
                                  # → no output
PROMOTOR_AGENT_ENABLED=false pytest tests/integration -q -k agent_disabled
                                  # → pass: no runs are created and publishing is unaffected
make test-eval                    # → pass, with a per-model summary (needs PROMOTOR_ANTHROPIC_API_KEY;
                                  #   skipped without it; not part of make check)
```

Then run the review gate — its prompt must ask for the agent eval result — and open the draft
PR (`.claude/rules/review-gate.md`, `.claude/rules/pull-requests.md`).
