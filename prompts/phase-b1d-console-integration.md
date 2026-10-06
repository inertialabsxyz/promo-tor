# Step 10 — Phase B.1d: Console integration and verification

**Branch:** `feat/phase-b1d-console-integration`
**Depends on:** B.1b and B.1c merged to `main`

**Prompt:**

You are implementing Phase B.1d (Console integration and verification) of promo-tor. The
specification is `docs/promo-tor-requirements.md` ("requirements") and
`docs/promo-tor-architecture.md` ("architecture"). Read requirements **§3, D11, FR-20, FR-21,
FR-22, NFR-7, NFR-9, §12 and §13**, and architecture **§3, §15, §17, §18, §19 items 52 to 62**
and all of **§20**, then `docs/deployment.md`, `docs/requirements-trace.md`, `CLAUDE.md` and
`.claude/rules/`. This phase proves the console pages together, makes the console deployable,
and brings the documents up to date. It adds no page and no feature.

### Context (what earlier phases delivered — you can rely on this)

- Phase A: the public API, the worker and the four channels. `fly.toml` runs the api and the
  worker on Fly.io as one app (`docs/deployment.md` §9).
- B.1a: the console process, the login, `ApiClient`, the page frame, and the invariant tests
  EV-15, EV-16 and EV-9 for the console.
- B.1b: the campaign pages. B.1c: the connection, proposal and host stand-in pages. The two
  were built in parallel and each linked to the other's pages by the names in
  `console/urls.py`. Nothing has yet proved those links, or a full flow across the two.
- `tests/console/conftest.py` gives a console app that is connected to the real api app in the
  same process, on the fixtures of `tests/conftest.py` (`rt`, `org`, `clock`).
  `tests/integration/test_end_to_end.py` shows how the Phase A tests run the worker's tick
  with a controlled clock. `tests/scheduling.py` has `fake_only`, `tick` and `fake_channel`;
  `tests/agenting.py` has `agent_on` and `run_agent` for the scripted agent model.
- `pyproject.toml` has the console's templates and static files as package data, so the image
  holds them.

### Your Task

1. `tests/console/test_console_end_to_end.py` — through the console only. The test makes no
   direct call to the api. It can advance the clock, run the worker's tick and run the
   scripted agent model with the helpers above, because the console has no page for these:
   - the test of architecture §20.6: an event typed in the form, each item approved, the
     worker's tick, and each item published on the recording fake channel, with its link on
     the campaign page;
   - a date change sent with the stand-in form, the items shown as `needs_reapproval`,
     approved again and published;
   - a `sold_out` change, a proposal from the scripted agent model, accepted on the proposals
     page, and the replacement published;
   - the kill switch, and nothing published after it.
2. Follow every link between the pages of B.1b and B.1c in a test, and assert that no route of
   the console answers `501`. Remove any stub that is left.
3. `docker-compose.yml` — add a `console` service that runs the console command of the same
   image (architecture §18) against the `api` service, on port 8080 of the local machine,
   with test values for the tester and the session key that are clearly not for production.
   Do not give it the environment of the `x-app` block: the console gets no database URL and
   no encryption key (architecture §18). Update the comment at the top of the `Dockerfile` for
   the third command. Extend `tests/unit/test_packaging.py`.
4. `fly.console.toml` — the console as a second Fly app from the same image (architecture §18,
   §19 item 55): one process, an HTTP service with a `GET /healthz` check, no release command
   and no secret in the file. Extend `tests/unit/test_packaging.py`. **Do not create the app
   and do not deploy**: the owner does the first release.
5. `docs/deployment.md` — add the console: its variables, how to make a tester's access code
   and the session key, how to get the API key and the inbound webhook secret for it
   (`docs/deployment.md` §7), and the Fly commands for the second app. Say that the tester
   console is a test and operator tool, that its Fly app is for the test period only, and how
   the operator runs it on a local machine after that (requirements D11, §10 item 12).
6. `docs/requirements-trace.md` — add the rows for FR-20, FR-21, FR-22, NFR-9, EV-15 and
   EV-16, and update the scope line. Update the status in `README.md`, `CLAUDE.md` and the
   architecture document (its header, and the "not built yet" lines of §20 and §20.6): B.1 is
   built. Update `.claude/rules/testing.md` for the `make test` directories and for the EV-15
   modules, one for each area.
7. Scope sweep — compare the console with requirements §3 "Out of scope", with FR-20 to FR-22
   and with architecture §20.5. Remove what the specification does not ask for. Report in the
   PR body each point of architecture §19 items 52 to 62 that the build changed.

### Do Not Touch

- The public API and every file of Phase A under `src/promotor/`.
- The behaviour of the console pages. Correct a defect that a test of this phase finds, with
  a regression test, and name it in the PR body. Do not add a page or an action.
- `fly.toml` — the api and the worker do not change. The api, worker and `migrate` services
  of `docker-compose.yml` do not change.
- Do not run `fly` commands that create, change or deploy an app.

### Verification

```bash
make check                                   # → pass
pytest tests/console tests/invariants -q     # → pass
ls tests/invariants | sed -nE 's/^test_(ev[0-9]+).*/\1/p' | sort -u | wc -l
                                             # → 16 (EV-1 to EV-16 each have a module)
grep -rn "501\|stub — owner implements" src/promotor/console/pages/
                                             # → no output
docker compose up -d --build && curl -s --retry 10 --retry-connrefused localhost:8080/healthz
                                             # → the health answer of the console
curl -s -o /dev/null -w "%{http_code}\n" localhost:8080/login
                                             # → 200 (the image holds the templates)
docker compose down
grep -c "FR-20\|FR-21\|FR-22\|NFR-9\|EV-15\|EV-16" docs/requirements-trace.md
                                             # → 6 or more
```

State in the PR body the result of the Compose run, and the exact commands that the owner
must run for the first release of the console. Then run the review gate and open the draft PR
(`.claude/rules/review-gate.md`, `.claude/rules/pull-requests.md`).
