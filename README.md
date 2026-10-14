# promo-tor

Approve an event's promotion once and let it run.

[promo-kit](https://github.com/inertialabsxyz/promo-kit) generates a bundle of draft marketing
assets for an event — social copy, a poster, SEO landing content and an email — but publishes
nothing. **promo-tor** is the last mile: it takes that promo kit through review and approval, then
publishes the approved assets automatically, on schedule.

| Channel | What promo-tor does |
|---|---|
| **Landing page** | hosts the page (with schema.org `Event` JSON-LD) at a public URL; expires it after the event |
| **Email** | sends the approved email as a campaign through the email provider, to the host's list |
| **X** | posts the announce / mid-cycle / last-call variants at their scheduled times |
| **Instagram** | posts the poster and caption to a Business/Creator account at their scheduled times |

Nothing goes out without a human approval, and what goes out is byte-for-byte what was approved.
If the event's date, venue or price changes, affected approvals are voided; if it is cancelled,
everything still pending stops.

Once a campaign is live, a **campaign agent** watches post metrics, email stats and ticket sales
pace, and proposes adjustments — an extra post, a new time, a rewritten variant, a "sold out"
replacement. Nothing it proposes goes out until staff accept it; accepting is the approval.

## Status

**Phase A and Phase B.1 are built** (requirements §13). Phase A is the API: phases A.1 to A.7,
and the A.8 integration phase that checked them together. Phase B.1 is the test console: phases
B.1a to B.1c, and the B.1d integration phase.

- Campaigns, edits and versions, approvals, event-change intake, the audit trail and host webhooks
  operate end to end.
- Approved items are scheduled and published exactly once, to the landing page host, Resend, X and
  Instagram.
- The campaign agent collects aggregate metrics, reviews each live campaign and raises proposals.
  It is off by default.
- Each requirement has an implementation and a test:
  [`docs/requirements-trace.md`](docs/requirements-trace.md). The same document lists the open
  items before go-live.

- The test console has a tester login and serves one organisation (requirements D11,
  architecture §20). A tester types in an event, then reviews, approves, schedules and follows
  the campaign. The console is a client of the API and nothing more.

The console proves promo-tor before the ticket system changes. It is a test and operator tool:
its Fly app is for the test period only, and after that the operator runs it on a local machine
([`docs/deployment.md`](docs/deployment.md) §10). The review screen for staff is then built in
the ticket system. The rest of Phase B (self-service onboarding) is not planned.

| Document | Contents |
|---|---|
| [`docs/promo-tor-requirements.md`](docs/promo-tor-requirements.md) | What and why. Open decisions in §10, delivery plan in §13. |
| [`docs/promo-tor-architecture.md`](docs/promo-tor-architecture.md) | Stack, data model, API contract. |
| [`docs/requirements-trace.md`](docs/requirements-trace.md) | Each requirement, its module and its test. |
| [`docs/deployment.md`](docs/deployment.md) | Environment variables, database, encryption key, channel setup, the Fly.io host, the console. |
| [`docs/release-steps.md`](docs/release-steps.md) | The manual steps that each release still needs (steps that `fly deploy` does not do). |
| [`prompts/`](prompts/README.md) | The phased build briefs. |

## Running it locally

### The full stack, with Docker

```bash
cp .env.example .env    # set PROMOTOR_CREDENTIALS_ENCRYPTION_KEYS and PROMOTOR_PROMOKIT_API_KEY
docker compose up -d    # Postgres, the migration step, the api on :8000, the worker, the console on :8080
curl -s localhost:8000/healthz                                   # {"status":"ok"}
docker compose exec api python -m promotor.admin create-org --name "My centre"
```

The last command prints an API key one time. Without `PROMOTOR_ENABLED_CHANNELS`, the stack sends
each item to a recording fake channel, so nothing is published. promo-kit is not part of the
stack: by default the stack looks for it on your machine at port 8001
(`PROMOTOR_PROMOKIT_BASE_URL` changes this).

The console is at `http://localhost:8080`, with a test tester whose name and access code are in
`docker-compose.yml`. Give it the API key of your organisation as
[`docs/deployment.md`](docs/deployment.md) §8 tells you. Use Chrome or Firefox: Safari does not
send the session cookie to `http://localhost`.

### For development

In an activated virtualenv (Python ≥ 3.11), with Docker running:

```bash
make install            # once
make db-up && make migrate
make check              # lint + type-check + tests, including the invariants
python -m promotor.admin create-org --name "My centre"   # prints an API key, once
make run                # the API on :8000; `make worker` runs the worker
make console            # the console on :8080; it needs the PROMOTOR_CONSOLE_* settings
```

Settings come from `PROMOTOR_*` environment variables or a `.env` file; `.env.example` lists
them all.

## Configuring the channels

`PROMOTOR_ENABLED_CHANNELS` selects the channels (default `landing,email,x,instagram`). The value
`fake` sends each item to a recording fake channel; it is not permitted in production.
[`docs/deployment.md`](docs/deployment.md) §6 gives the full setup for each service.

| Channel | Server settings | How the organisation connects |
|---|---|---|
| **Landing page** | `PROMOTOR_ASSET_STORE_ENDPOINT`, `_BUCKET`, `_ACCESS_KEY`, `_SECRET_KEY` and `PROMOTOR_ASSET_PUBLIC_BASE_URL` (an S3-compatible store; Cloudflare R2 in production) | No connection is necessary. |
| **Email** | None | `PUT /v1/connections/email` with the Resend API key and a verified from-address. The host sends the Resend segment ID as `email_list_id` when it makes the campaign. |
| **X** | `PROMOTOR_X_CLIENT_ID`, `PROMOTOR_X_CLIENT_SECRET`, `PROMOTOR_OAUTH_REDIRECT_BASE_URL`, and `PROMOTOR_OAUTH_RETURN_ORIGINS` (the origins of the permitted `return_url`) | `POST /v1/connections/x/oauth/start` with a `return_url`, then X sends the browser to `GET /v1/connections/x/oauth/callback`, and the api sends it back to the `return_url` with the result (`docs/deployment.md` §6.5). |
| **Instagram** | `PROMOTOR_INSTAGRAM_APP_ID`, `PROMOTOR_INSTAGRAM_APP_SECRET`, `PROMOTOR_OAUTH_REDIRECT_BASE_URL`, `PROMOTOR_OAUTH_RETURN_ORIGINS`, and the asset store settings (Instagram downloads the poster from its public URL) | `POST /v1/connections/instagram/oauth/start`, then the callback, as for X. The account must be a Business or Creator account. |

Keys and tokens are stored encrypted (`PROMOTOR_CREDENTIALS_ENCRYPTION_KEYS`) and are never
returned. The worker refreshes the tokens. `GET /v1/connections` shows the status of each
connection; an expired connection fails only the items of that channel, with the failure code
`connection_expired`.

The **campaign agent** is off by default. `PROMOTOR_AGENT_ENABLED=true` and
`PROMOTOR_ANTHROPIC_API_KEY` set it to on. The host then reports ticket sales to
`POST /v1/events/{host_event_ref}/sales`, and staff accept or reject each proposal
(`POST /v1/proposals/{id}/accept`, `/reject`). Accepting content is the approval of that content.
The agent eval set measures the quality of the proposals
([`tests/eval/README.md`](tests/eval/README.md), `make test-eval`).

## How it fits

```
ticket system ──event + change webhooks──▶ promo-tor ──generate / regenerate──▶ promo-kit
      ▲                                        │
      └──── edit / approve (API) ──────────────┤──▶ landing page host · email provider · X · Instagram
```

The API is the complete product. promo-tor's own console (Phase B.1) is a test and operator
tool, and a client of the API: a second process of the same image, with no connection to the
database. The ticket system is the client that staff use: it has the
review screen and sends the event changes.

## Contributing

Working conventions for humans and agents are in [`CLAUDE.md`](CLAUDE.md) and `.claude/rules/`.
