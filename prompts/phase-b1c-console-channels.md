# Step 9 — Phase B.1c: Console channels, proposals and host stand-in

**Branch:** `feat/phase-b1c-console-channels`
**Depends on:** B.1a merged to `main`
**Runs in parallel with:** B.1b (Console campaign pages). The two phases touch different
files. B.1b merges first; rebase on `main` after it does.

**Prompt:**

You are implementing Phase B.1c (Console channels, proposals and host stand-in) of promo-tor.
The specification is `docs/promo-tor-requirements.md` ("requirements") and
`docs/promo-tor-architecture.md` ("architecture"). Read requirements **D2, D9, D11, FR-6, FR-7,
FR-15, FR-17, FR-18, FR-20, FR-22, NFR-9** and **EV-9, EV-12, EV-13, EV-15**, and architecture
**§7, §8, §13, §14.4, §19 items 56 and 59** and all of **§20** before writing code, then
`CLAUDE.md` and `.claude/rules/`. This phase builds the pages on which a tester connects the
channels, reviews the campaign agent's proposals, and sends the notifications that the ticket
system will send later. It builds no campaign page. The console is a test and operator tool, not the screen of the centre's staff (requirements
D11): build every function, and keep the pages plain.

### Context (what Phase A and B.1a delivered — you can rely on this)

- The public API of architecture §7 is complete. The console calls it and never changes it.
- B.1a built the console process: `console/app.py`, `settings.py`, `auth.py`, `logging.py`,
  `client.py`, `urls.py`, `templates/base.html` and `static/`. **These are frozen.**
- `console/client.py` has `ApiClient`, with one typed method for each call of architecture
  §20.3 and §20.4. The two webhook methods sign the body with
  `ConsoleSettings.inbound_webhook_secret`. Use these methods. Do not call `httpx` from a page.
- `console/urls.py` has the path of every console page, also of the campaign pages that B.1b
  builds. Link to them with these names.
- The session guard and the form token check apply to every route automatically. The form
  macro of `base.html` puts the token in a form.
- `tests/console/conftest.py` gives a console app that is connected to the real api app in the
  same process, a signed-in client, a client with no session, and a fixture that submits a
  form with its token. They are built on the fixtures of `tests/conftest.py` (`rt`, `org`,
  `campaign`, `client`, `clock`), so a test can use both. The console signs with the inbound
  webhook secret of `org` and with the time of the fake clock.
- The console app has one source of the current time, which a test replaces with the fake
  clock. `ApiClient` uses it for the signature. Use it for `as_of`, not the system time.
- The campaign pages are stubs while you work: B.1b builds them in parallel. Make a campaign
  with the `campaign` fixture, and approve an item with `tests/helpers.py` `approve`, not
  through the console.
- `tests/agenting.py` makes proposals for the tests: `propose` and `propose_new_post` make one
  with no model, and `run_agent` runs the scripted model of `tests/fakes/agent_model.py`. A
  test module that uses them replaces the `settings` fixture with `agent_on(settings)`.
- B.1a's style sheet has the general parts of a page, and `base.html` has a block for the
  styles of one page.
- Your stubs, already registered: `console/pages/connections.py`, `console/pages/proposals.py`
  and `console/pages/standin.py`. Each of their routes answers `501`.

### Your Task

1. `console/pages/connections.py` and templates in `console/templates/connections/` — the
   "Connections" row of the table in architecture §20.3:
   - the status of each connection;
   - connect email: a form with the Resend API key and the from-address. The key goes to the
     api and is never shown again, also not in the form after an error (EV-9);
   - connect X or Instagram: call `oauth/start` and send the browser to the
     `authorization_url`. The platform sends the browser to the api's callback, not to the
     console (architecture §19 item 59). Tell the tester on the page to come back and load the
     connections page again;
   - disconnect a channel.
2. `console/pages/proposals.py` and templates in `console/templates/proposals/` — the
   "Proposals" row:
   - the proposals of one campaign, each with its kind, the proposed change, the rationale,
     the evidence and its status;
   - accept. Obey the rule of architecture §20.3: the form carries the
     `proposed_content_hash` that the page showed, and the console sends that value;
   - reject, with an optional reason;
   - a proposal that is not open shows its status. When the api refuses an accept with a
     `409`, show its error code and details (architecture §20.3, "Errors"). Nothing is
     approved (EV-13).
3. `console/pages/standin.py` and templates in `console/templates/standin/` — the two forms of
   architecture §20.4:
   - event change: `updated` (the form shows the current event fields for the tester to change, and
     sends the complete event with the same `host_event_ref`), `cancelled`, `sold_out`. Each
     submission has a new `delivery_id`;
   - sales snapshot: tickets sold and capacity. The console sets `as_of`.
   Mark the two forms on the page as test tools that stand in for the ticket system.
4. Tests:
   - `tests/console/test_connection_pages.py`, `test_proposal_pages.py`,
     `test_standin_pages.py` — each page and each action against the real api app: the happy
     path and a refused action. For the stand-in forms, assert the effect in the api: a changed
     fact sets the dependent items to `needs_reapproval`, `cancelled` cancels the pending
     items, `sold_out` pauses them.
   - `tests/invariants/test_ev15_console_channels.py` — for each action of this phase, the
     request that reaches the api is the one in the tables of architecture §20.3 and §20.4.
     Include these cases: the stand-in calls carry a valid signature and the api accepts them;
     accepting a proposal after its content changed is refused, and nothing is approved (EV-12).
   - In `tests/console/test_connection_pages.py`, a test that the Resend key is in no page, no
     response and no log line after a successful connect and after a failed one (EV-9).
   Add only files with these names. Do not add a helper module in `tests/`: B.1b could add
   one with the same name.

### Do Not Touch

- Frozen files of B.1a: `console/app.py`, `settings.py`, `auth.py`, `logging.py`, `client.py`,
  `urls.py`, each file directly in `console/templates/` (`base.html` and the shared parts),
  `static/`, `tests/console/conftest.py`, `pyproject.toml`, `Makefile`, `.env.example`,
  `signing.py`. If one needs a change — for example, a missing `ApiClient` method, a missing
  path in `urls.py` or a missing fixture — stop and report. An edit would conflict with the
  parallel phase. A style that only your pages need goes in the style block of your template.
- `console/pages/campaigns.py` and `console/templates/campaigns/` — Phase B.1b is working on
  these right now, in parallel. Do not open them.
- Every file of Phase A under `src/promotor/`. The public API is frozen. Do not add a return
  address to the OAuth flow: that is a change to the API contract (requirements §10 item 13).
- The invariant test files of B.1a (`test_ev15_console_is_a_client.py`,
  `test_ev16_console_login.py`, `test_ev09_console.py`). Their loops cover your routes with no
  change. Add new test files.
- `fly.toml`, `Dockerfile`, `docker-compose.yml`, `docs/` — B.1d's.

### Verification

```bash
make check                                   # → pass
pytest tests/console/test_connection_pages.py tests/console/test_proposal_pages.py \
  tests/console/test_standin_pages.py tests/invariants/test_ev15_console_channels.py \
  tests/invariants/test_ev16_console_login.py tests/invariants/test_ev09_console.py -q
                                             # → pass
grep -n "501\|B.1c stub" src/promotor/console/pages/connections.py \
  src/promotor/console/pages/proposals.py src/promotor/console/pages/standin.py
                                             # → no output
git diff --name-only --diff-filter=a main...HEAD
                                             # → the three stub modules only (the files of `main` that
                                             #   you changed; all others are new)
git diff --name-only main...HEAD | grep -vE '^(src/promotor/console/(pages/(connections|proposals|standin)\.py|templates/(connections|proposals|standin)/)|tests/(console|invariants)/test_)'
                                             # → no output (nothing frozen or of B.1b was touched)
```

Then run the review gate and open the draft PR (`.claude/rules/review-gate.md`,
`.claude/rules/pull-requests.md`).
