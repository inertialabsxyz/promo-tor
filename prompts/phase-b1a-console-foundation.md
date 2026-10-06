# Step 8 — Phase B.1a: Console foundation

**Branch:** `feat/phase-b1a-console-foundation`
**Depends on:** Phase A (A.1 to A.8) merged to `main`

**Prompt:**

You are implementing Phase B.1a (Console foundation) of promo-tor. The specification is
`docs/promo-tor-requirements.md` ("requirements") and `docs/promo-tor-architecture.md`
("architecture"). Read requirements **D3, D11, FR-20, FR-21, FR-22, NFR-3, NFR-9** and **EV-9,
EV-15, EV-16**, and architecture **§3.2, §7, §8, §15, §17, §19 items 52 to 62** and all of
**§20** before writing code, then `CLAUDE.md` and `.claude/rules/`. This phase builds the
console process, its login, its one client of the api and the frame of its pages. It builds no
campaign, connection, proposal or host stand-in page: it creates them as stubs for B.1b and B.1c.

### Context (what Phase A delivered — you can rely on this)

- The public API of architecture §7 is complete and in operation. `make check` is green.
- `src/promotor/api/app.py` has `create_app(runtime)`. `tests/conftest.py` shows how to build
  the api app with the fakes of `tests/fakes/`: its fixtures `rt` (the `Runtime`, with the
  fake clock and the fake promo-kit), `client` (the api app in the same process), `org` (an
  organisation with its API key and its inbound webhook secret) and `campaign`. A test module
  changes the channels or the agent with its own `settings` fixture (`tests/scheduling.py`
  `fake_only`, `tests/agenting.py` `agent_on`).
- `src/promotor/schemas/` holds every request and response model of the API. It imports
  without the database and without `config`.
- `src/promotor/auth.py` has `sign`, its helper `_signature` and the constant
  `SIGNATURE_HEADER` (the webhook signature of architecture §8). They use only `hmac` and
  `hashlib`. `webhooks/outbound.py` and some tests get these names from `auth`.
- The console does not exist. There is no `src/promotor/console/` and no `tests/console/`.
- The promo-kit console (`github.com/inertialabsxyz/promo-kit`, directory `devtool/`) is the
  model for the login and for the look. Read its `auth.py` and its static files. Copy nothing
  that imports promo-kit code.

### Your Task

1. `src/promotor/signing.py` — move `sign`, `_signature` and `SIGNATURE_HEADER` here from
   `auth.py` (architecture §19 item 60). `auth.py` imports them from the new module and exports
   `sign` and `SIGNATURE_HEADER` again explicitly (`from promotor.signing import sign as sign`):
   `mypy` in strict mode refuses an implicit export, and `webhooks/outbound.py` must not change.
   The signature format does not change, and no existing test changes.
2. `pyproject.toml` — add `python-multipart` (FastAPI needs it to read forms), and add the
   files of `console/static/` to the package data: the image installs the package with
   `pip install .`, and today only `*.html` files are package data. `Makefile` — add
   `tests/console` to `make test`, and add a `console` target that runs the console command of
   architecture §18 (see also §20.6).
3. `src/promotor/console/settings.py` — `ConsoleSettings`, prefix `PROMOTOR_CONSOLE_`, with the
   fields of architecture §15. Add the variables to `.env.example`, with no real value.
4. `src/promotor/console/logging.py` — the console's own log configuration (architecture §19
   item 62). It masks each configured secret in every log record.
5. `src/promotor/console/auth.py` — the tester login of architecture §20.2 and §19 item 52:
   the check of a name and a code, the signed session cookie, the form token, and the
   start-up refusal. Nothing outside this module knows how a tester signs in.
6. `src/promotor/console/client.py` — `ApiClient`, the only module that calls the api
   (architecture §20.1). Write **one typed method for each call** in the tables of architecture
   §20.3 and §20.4, the signed webhooks included. Each method takes and returns the models of
   `schemas/`. Each call for a signed-in tester carries the tester's name as `X-Actor`
   (architecture §19 item 53). An error answer of the api becomes one exception type that
   carries the status, the error code and the details. B.1b and B.1c call these methods and do
   not edit this file, so it must be complete.
7. `src/promotor/console/urls.py` — the path of every console page and action, as constants or
   functions. This is the frozen contract between B.1b and B.1c: each links to the other's
   pages. Include a path for each row of the two tables, for each form page (for example the
   new campaign form) and for the poster image (architecture §19 item 58). B.1b and B.1c
   cannot add a path.
8. `src/promotor/console/app.py` — `create_app()` with: the session guard and the form token
   check for every route (architecture §20.2); `GET /login`, `POST /login`, `POST /logout`,
   `GET /healthz`, `/static/*`; and the routers of the four page modules below. With no
   argument, `create_app()` reads `ConsoleSettings` from the environment. A test can give it
   the settings, the `httpx` transport of `ApiClient` and the source of the current time. The
   console cannot import `clock.py` (architecture §3.2), so the time source is a function.
   The session expiry, the webhook signature and `as_of` all use it.
9. `src/promotor/console/pages/` — a package, one module for each area, so that B.1b and B.1c
   own different files:
   - `campaigns.py` — **stub for B.1b**
   - `connections.py`, `proposals.py`, `standin.py` — **stubs for B.1c**
   Each stub registers the routes of its area from `urls.py`, and each route answers `501` with
   the comment `# Phase B.1b stub — owner implements` (or `B.1c`).
   This layout is a change to the architecture, and the briefs of B.1b and B.1c build on it.
   Update `docs/promo-tor-architecture.md` in this PR, in these places only:
   - §3, the layout: `console/pages.py` becomes the package `console/pages/` with its four
     modules. Add `console/urls.py` and `console/logging.py`, which the layout does not show.
   - §17 "Invariants" and §20.6 "EV-15": EV-15 has one module for each area, as EV-8, EV-9 and
     EV-10 have. The modules are `test_ev15_console_is_a_client.py` (this phase),
     `test_ev15_console_campaigns.py` (B.1b) and `test_ev15_console_channels.py` (B.1c).
10. `src/promotor/console/templates/base.html` and `console/static/` — the frame of every
    page: the navigation to each area, the signed-in tester's name, the sign-out form, one
    place for a message or an error, and the style sheet with the design tokens of the
    promo-kit console. Add shared template parts that B.1b and B.1c need: a form macro that
    puts the form token in each form, and the display of an api error (architecture §20.3,
    "Errors"). Put `base.html` and the shared parts directly in `console/templates/`; B.1b and
    B.1c add files only in a sub-directory of their own. They cannot edit `static/`. Thus give
    the style sheet the general parts that a page needs (table, form, button, status label,
    message), and give `base.html` a block in which a page can add styles of its own.
11. Tests:
    - `tests/console/conftest.py` — the shared fixtures: a console app whose `ApiClient` uses
      `httpx.ASGITransport` to the real api app in the same process, with the fakes of
      architecture §17; a signed-in client and a client with no session. Build them on the
      fixtures `rt` and `org` of `tests/conftest.py`: the console uses the API key and the
      inbound webhook secret of `org`, and the time of the fake clock of `rt`. Thus the
      `campaign` fixture and the helpers of `tests/scheduling.py` and `tests/agenting.py` act
      on the same organisation, and the api accepts the console's webhook signature. Add a
      fixture that submits a form of a page with its form token. B.1b and B.1c use these
      fixtures, do not edit this file and cannot add a helper module, so it must be complete.
    - `tests/invariants/test_ev16_console_login.py` — all of EV-16 (architecture §20.6). Write
      the route check as a loop over every route that the app registers, so that it covers
      the pages of B.1b and B.1c with no change to this file.
    - `tests/invariants/test_ev15_console_is_a_client.py` — the import rule of architecture
      §3.2, in both directions; and for each `ApiClient` method, the request that reaches the
      api is the one in the tables of §20.3 and §20.4, with the tester's name as `X-Actor`.
    - `tests/invariants/test_ev09_console.py` — no configured secret is in a page, a response
      header, a cookie value or a log line, also when the api answers with an error. Write
      the page check as a loop over every `GET` route, as for EV-16. Fill the path parameters
      from the `campaign` fixture, so that the loop reads the pages of a real campaign after
      B.1b and B.1c merge.
    - Unit tests for `signing.py`, `ConsoleSettings`, the cookie and the form token.

### Do Not Touch

- Every file of Phase A under `src/promotor/`, except `auth.py` for task 1. The public API is
  frozen: B.1 adds no path and changes no model. If the console needs a change to the API,
  stop and report.
- `fly.toml`, `Dockerfile`, `docker-compose.yml` — B.1d adds the console to them.
- `docs/`, except the changes to the architecture that task 9 names. B.1d updates the other
  documents.
- Existing test files. Add new files.
- Do not write the body of a page that is a stub for B.1b or B.1c.

### Verification

```bash
make check                                   # → pass; the count of tests is larger than before
pytest tests/console tests/invariants/test_ev15_console_is_a_client.py \
  tests/invariants/test_ev16_console_login.py tests/invariants/test_ev09_console.py -q
                                             # → pass
python -c "import promotor.console.app, sys; \
  print([m for m in sys.modules if m.startswith(('sqlalchemy', 'promotor.db', \
  'promotor.config', 'promotor.runtime', 'promotor.auth'))])"
                                             # → []
PROMOTOR_CONSOLE_API_BASE_URL=http://localhost:8000 PROMOTOR_CONSOLE_API_KEY=test-key \
  PROMOTOR_CONSOLE_INBOUND_WEBHOOK_SECRET=test-secret \
  PROMOTOR_CONSOLE_SESSION_SECRET=0123456789abcdef0123456789abcdef \
  PROMOTOR_CONSOLE_TESTERS= \
  python -c "from promotor.console.app import create_app; create_app()"
                                             # → an error that names the testers: all other values
                                             #   are valid, so the empty list is the only cause
grep -c "B.1[bc] stub" src/promotor/console/pages/campaigns.py \
  src/promotor/console/pages/connections.py src/promotor/console/pages/proposals.py \
  src/promotor/console/pages/standin.py
                                             # → four lines, each with a count of 1 or more
pip install --no-deps --target /tmp/promotor-wheel . -q && ls /tmp/promotor-wheel/promotor/console/static
                                             # → the style sheet (the static files are in the package)
git diff --name-only main...HEAD -- docs     # → docs/promo-tor-architecture.md only
```

State in the PR body which `ApiClient` methods and which fixtures of `tests/console/conftest.py`
exist, because B.1b and B.1c build on them. Then run the review gate and open the draft PR (`.claude/rules/review-gate.md`,
`.claude/rules/pull-requests.md`).
