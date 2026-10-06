# Step 9 — Phase B.1b: Console campaign pages

**Branch:** `feat/phase-b1b-console-campaigns`
**Depends on:** B.1a merged to `main`
**Runs in parallel with:** B.1c (Console channels, proposals and host stand-in). The two
phases touch different files. B.1b merges first; B.1c then rebases on `main`.

**Prompt:**

You are implementing Phase B.1b (Console campaign pages) of promo-tor. The specification is
`docs/promo-tor-requirements.md` ("requirements") and `docs/promo-tor-architecture.md`
("architecture"). Read requirements **D2, D11, FR-1 to FR-5, FR-12, FR-20, NFR-9** and **EV-2,
EV-3, EV-9, EV-10, EV-15**, and architecture **§5, §6, §7, §10.1** and all of **§20** before
writing code, then `CLAUDE.md` and `.claude/rules/`. This phase builds the pages on which a tester
makes a campaign, reviews it, approves it and schedules it. It builds no connection, proposal or
host stand-in page. The console is a test and operator tool, not the screen of the centre's staff (requirements
D11): build every function, and keep the pages plain.

### Context (what Phase A and B.1a delivered — you can rely on this)

- The public API of architecture §7 is complete. The console calls it and never changes it.
- B.1a built the console process: `console/app.py`, `settings.py`, `auth.py`, `logging.py`,
  `client.py`, `urls.py`, `templates/base.html` and `static/`. **These are frozen.**
- `console/client.py` has `ApiClient`, with one typed method for each call of architecture
  §20.3. Use these methods. Do not call `httpx` from a page.
- `console/urls.py` has the path of every console page, also of the pages that B.1c builds.
  Link to them with these names; the pages exist as stubs until B.1c merges.
- The session guard and the form token check apply to every route automatically. The form
  macro of `base.html` puts the token in a form.
- `tests/console/conftest.py` gives a console app that is connected to the real api app in the
  same process, a signed-in client, a client with no session, and a fixture that submits a
  form with its token. They are built on the fixtures of `tests/conftest.py` (`rt`, `org`,
  `campaign`, `promokit`, `clock`), so a test can use both. To send every item to the
  recording fake channel, a test module replaces the `settings` fixture with
  `tests/scheduling.py` `fake_only`.
- B.1a's style sheet has the general parts of a page, and `base.html` has a block for the
  styles of one page.
- Your stub, already registered: `console/pages/campaigns.py`. Each of its routes answers `501`.

### Your Task

1. `console/pages/campaigns.py` and templates in `console/templates/campaigns/` — the rows of
   the table in architecture §20.3 from "Campaign list" to "Kill switch for an event":
   - the campaign list;
   - the new campaign form (manual event entry, architecture §20.3 and §19 item 61);
   - one campaign, with each item, its content, poster, status, slot, the link to the
     published post and the failure code of a failed item;
   - edit an item, and regenerate an asset with an optional hint;
   - approve an item;
   - set or change a slot, and publish now;
   - pause, resume and cancel an item;
   - the kill switch for the event.
2. The poster — the console route for it, with the path that `urls.py` gives. It reads
   `GET /v1/blobs/{sha256}` through `ApiClient` and passes the image on (architecture §19
   item 58). The browser never gets the API key.
3. Approval — obey the rule of architecture §20.3 exactly. The form carries the `content_hash`
   and the `facts_version` that the page showed, and the console sends those values. It does
   not read the item again before the call. Show a `409` as "the content changed, look again",
   with the current content.
4. The api is the judge of each action (architecture §6). When it refuses one, show its
   error code and details (architecture §20.3, "Errors").
5. Dates — `eventDate` and each slot are typed as a local date and time with a time zone, and
   sent with a UTC offset. Show each time with its zone.
6. On the campaign page, link to the proposals page and to the host stand-in forms of that
   campaign with the names in `urls.py`. Do not build those pages.
7. Tests:
   - `tests/console/test_campaign_pages.py` — each page and each action against the real api
     app: the happy path, a refused action, a `502` from promo-kit shown as "try again", and an
     item with `asset_status: error`.
   - `tests/invariants/test_ev15_console_campaigns.py` — for each action of this phase, the
     request that reaches the api is the one in the table of architecture §20.3. Include this
     case: the item changes after the page was shown; the approve call still carries the old
     hash, the api answers `409`, and nothing is approved (D2, EV-2).
   - In `tests/console/test_campaign_pages.py`, a test that the event form has only the fields
     of architecture §7, and that an added field is refused (EV-10).
   Add only files with these names. Do not add a helper module in `tests/`: B.1c could add
   one with the same name.

### Do Not Touch

- Frozen files of B.1a: `console/app.py`, `settings.py`, `auth.py`, `logging.py`, `client.py`,
  `urls.py`, each file directly in `console/templates/` (`base.html` and the shared parts),
  `static/`, `tests/console/conftest.py`, `pyproject.toml`, `Makefile`, `.env.example`,
  `signing.py`. If one needs a change — for example, a missing `ApiClient` method, a missing
  path in `urls.py` or a missing fixture — stop and report. An edit would conflict with the
  parallel phase. A style that only your pages need goes in the style block of your template.
- `console/pages/connections.py`, `console/pages/proposals.py`, `console/pages/standin.py` and
  their templates — Phase B.1c is working on these right now, in parallel. Do not open them.
- Every file of Phase A under `src/promotor/`. The public API is frozen.
- The invariant test files of B.1a (`test_ev15_console_is_a_client.py`,
  `test_ev16_console_login.py`, `test_ev09_console.py`). Their loops cover your routes with no
  change. Add new test files.
- `fly.toml`, `Dockerfile`, `docker-compose.yml`, `docs/` — B.1d's.

### Verification

```bash
make check                                   # → pass
pytest tests/console/test_campaign_pages.py tests/invariants/test_ev15_console_campaigns.py \
  tests/invariants/test_ev16_console_login.py tests/invariants/test_ev09_console.py -q
                                             # → pass
grep -n "501\|B.1b stub" src/promotor/console/pages/campaigns.py
                                             # → no output
git diff --name-only --diff-filter=a main...HEAD
                                             # → src/promotor/console/pages/campaigns.py only (the one
                                             #   file of `main` that you changed; all others are new)
git diff --name-only main...HEAD | grep -vE '^(src/promotor/console/(pages/campaigns\.py|templates/campaigns/)|tests/(console|invariants)/test_)'
                                             # → no output (nothing frozen or of B.1c was touched)
```

Then run the review gate and open the draft PR (`.claude/rules/review-gate.md`,
`.claude/rules/pull-requests.md`).
