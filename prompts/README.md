# Project Schedule — promo-tor

Self-contained phased prompts implementing `docs/promo-tor-requirements.md` ("requirements") and
`docs/promo-tor-architecture.md` ("architecture"). Each phase file is a complete brief; agents
never read each other's prompts. The two spec documents are the single source of truth — the
briefs reference them by section and do not restate them.

Phase IDs are the delivery phases in requirements §13 (A.1–A.7). A.8 is the final integration
phase the methodology requires (`.claude/templates/agent-coordination.md`, Step H); it is not a
delivery phase in §13 and adds no features.

Phase B.1 (the review console, requirements D11 and §13) has four briefs: B.1a to B.1d. The
letters are parts of the one delivery phase B.1, not new delivery phases. B.1d is the
integration phase of B.1.

## Sequencing Overview

```
Step 1 (single agent):   A.1 — Foundation
                              │
Step 2 (single agent):   A.2 — Scheduler and publish pipeline
                              │
              ┌───────────────┴───────────────┐
Step 3 (parallel):  A.3 — Landing page       A.4 — Email
                    and poster hosting       (Resend) and connections
              └───────────────┬───────────────┘
                 merge A.3, then A.4, to main
                              │
Step 4 (single agent):   A.5 — X
                              │
Step 5 (single agent):   A.6 — Instagram
                              │
Step 6 (single agent):   A.7 — Campaign agent
                              │
Step 7 (single agent):   A.8 — Integration and verification
                              │
Step 8 (single agent):   B.1a — Console foundation
                              │
              ┌───────────────┴───────────────┐
Step 9 (parallel):  B.1b — Console          B.1c — Console channels,
                    campaign pages          proposals and host stand-in
              └───────────────┬───────────────┘
                merge B.1b, then B.1c, to main
                              │
Step 10 (single agent):  B.1d — Console integration and verification
```

**Dispatch rules**

- Do not start a step until every phase it depends on is merged to `main`.
- Steps 3 and 9 are the parallel steps. A.3 and A.4 use separate branches and touch disjoint files.
  Merge A.3 before A.4 so channels ship in the order D8 requires (landing page → email → X →
  Instagram).
- A.5, A.6 and A.7 are sequential. A.5 and A.6 share the OAuth helpers; A.7 reads metrics
  from every channel.
- In step 9, B.1b and B.1c use separate branches and own different page modules, template
  directories and test files. Each changes only its own stub modules and adds new files; each
  brief has a command that proves this. Each links to the other's pages by the names that
  B.1a froze in `console/urls.py`. Merge B.1b first; B.1c then rebases. B.1d proves the links.
- Step 9 is safe only if B.1a is complete: all `ApiClient` methods, all paths in `urls.py`,
  the shared fixtures and the shared template parts. Check the list in the PR body of B.1a
  before step 9 starts. If B.1b or B.1c stops because a frozen file needs a change, make that
  change in one small PR to `main`, and let the two branches rebase.

## Phase summary

| Phase | File | Owns (writes) | Depends on | Parallel? |
|---|---|---|---|---|
| A.1 Foundation | `phase-a1-foundation.md` | project scaffold (from the `python-claude` template); every frozen file; `campaigns/`, `approvals/`, `events/`, `audit/`, `webhooks/`, `promokit/`, A.1 routes; all stubs | nothing | no |
| A.2 Scheduler and publish pipeline | `phase-a2-scheduler.md` | `scheduler/`, `publisher/`, `channels/fake.py`, `api/routes/schedule.py` | A.1 | no |
| A.3 Landing page and poster hosting | `phase-a3-hosting.md` | `hosting/`, `channels/landing.py` | A.2 | with A.4 |
| A.4 Email | `phase-a4-email.md` | `connections/crypto.py`, `connections/service.py`, `channels/email.py`, `api/routes/connections.py` (non-OAuth) | A.2 | with A.3 |
| A.5 X | `phase-a5-x.md` | `connections/oauth.py`, `channels/x.py`, OAuth routes in `api/routes/connections.py` | A.3, A.4 | no |
| A.6 Instagram | `phase-a6-instagram.md` | `channels/instagram.py`, Instagram parts of `connections/oauth.py` and of the OAuth routes in `api/routes/connections.py` | A.5 | no |
| A.7 Campaign agent | `phase-a7-campaign-agent.md` | `metrics/`, `agent/`, `proposals/`, `tests/eval/`, `api/routes/sales.py`, `api/routes/proposals.py` | A.6 | no |
| A.8 Integration | `phase-a8-integration.md` | end-to-end tests, docs, scope sweep | A.7 | no |
| B.1a Console foundation | `phase-b1a-console-foundation.md` | `signing.py`; `console/` app, settings, login, logging, `client.py`, `urls.py`, page frame and static files; stubs of every page; `pyproject.toml`, `Makefile`, `.env.example`; `tests/console/conftest.py`; EV-15, EV-16 and EV-9 for the console; the layout change in architecture §3, §17 and §20.6 | A.8 | no |
| B.1b Console campaign pages | `phase-b1b-console-campaigns.md` | `console/pages/campaigns.py`, `console/templates/campaigns/`, `tests/console/test_campaign_pages.py`, `test_ev15_console_campaigns.py` | B.1a | with B.1c |
| B.1c Console channels, proposals and host stand-in | `phase-b1c-console-channels.md` | `console/pages/connections.py`, `proposals.py`, `standin.py` and their templates; `tests/console/test_connection_pages.py`, `test_proposal_pages.py`, `test_standin_pages.py`; `test_ev15_console_channels.py` | B.1a | with B.1b |
| B.1d Console integration | `phase-b1d-console-integration.md` | console end-to-end tests, `fly.console.toml`, Compose service, docs, scope sweep | B.1b, B.1c | no |

## Conventions shared by every phase

- **Rules.** `CLAUDE.md` and `.claude/rules/` apply to every phase. Read them first.
- **Environment.** On a fresh checkout, create and activate a virtualenv (Python ≥ 3.11) and run
  `make install` once. The briefs' verification commands assume it is active
  (`.claude/rules/testing.md`).
- **Quality gate.** `make check` must pass before every commit (`.claude/rules/testing.md`).
- **Tests.** Every feature commit ships a test. No test publishes to a real platform or sends a
  real email, and nothing in `make check` calls a real LLM; the suite runs offline. The one
  exception is the agent eval set (`make test-eval`, A.7), which calls the real model and is not
  part of `make check`.
- **Commits.** `type(scope): description`, one logical change each (`.claude/rules/commits.md`).
- **Branches.** `feat/phase-<id>-<short-name>`, e.g. `feat/phase-a2-scheduler`.
- **Finishing.** Every phase ends with the review gate and a draft PR to `main` with the agent
  run report (`.claude/rules/review-gate.md`, `.claude/rules/pull-requests.md`).
- **Frozen files.** The files marked frozen in architecture §3 are changed only by A.1. If a
  phase finds it needs a change to one, it stops and reports rather than editing it. The one
  exception is in architecture §3.1: a sequential phase may add a new Alembic migration and
  update the architecture doc in the same PR.
- **Stubs.** A stub is implemented only by its owner. A consumer mocks it.
- **Phase B.1.** The public API (architecture §7) and every Phase A file are read-only for
  B.1, except `auth.py` in B.1a. The files that B.1a makes are frozen for B.1b and B.1c. If a
  console phase needs a change to the API or to a frozen file, it stops and reports.
- **Scope.** Implement exactly what the two spec documents say. Requirements §3 "Out of scope"
  and §2 "Non-goals" apply to every phase.
- **Secrets.** Never put a real credential in the repo, a test, a fixture or a log.

## Before dispatching

- **Confirm architecture §19.** It lists eleven choices the briefs build on that go beyond the
  requirements. Changing one after A.1 is merged is more expensive than changing it now.
- **Platform checks (requirements §9).** Before A.5: confirm the X API tier covers posting and
  reading post metrics. Before A.6: confirm the centre's Instagram account is a Business or
  Creator account and re-check Meta's app review rules.
- **Accounts needed for live use, not for the build:** a Neon database, a Resend account with a
  verified sending domain, a Cloudflare R2 bucket with a public domain, X and Meta developer
  apps, an Anthropic API key (also needed to run `make test-eval` in A.7).
- **Before B.1a:** confirm architecture §19 items 52 to 62, the choices that the console
  briefs build on. For live use of the console, not for the build: a second Fly app, an access
  code for each tester, a session key, and the organisation's API key and inbound webhook secret.

## How to dispatch

1. Run A.1; review; merge.
2. Run A.2; review; merge.
3. Launch A.3 and A.4 concurrently; review; merge A.3, then A.4.
4. Run A.5, then A.6, then A.7 — each reviewed and merged before the next starts.
5. Run A.8; Phase A is then complete.
6. Run B.1a; review; merge.
7. Launch B.1b and B.1c concurrently; review; merge B.1b, then B.1c.
8. Run B.1d; Phase B.1 is then complete. The owner then makes the first release of the console.

To dispatch a phase, give the agent the file's contents from **Prompt:** onwards, on a fresh
checkout of `main`.
