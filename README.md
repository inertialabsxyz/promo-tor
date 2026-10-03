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

**Phases A.1 (foundation), A.2 (scheduler and publish pipeline), A.3 (landing page and poster
hosting), A.4 (email), A.5 (X), A.6 (Instagram) and A.7 (campaign agent) are built.** Campaigns, edits and versions, approvals, event-change
intake, the audit trail and host webhooks work end to end. Approved items are scheduled and
published exactly once. An approved landing page is rendered to static HTML and published, with
its poster, to the S3-compatible asset store set by the `PROMOTOR_ASSET_*` variables; it is
replaced with an "event has ended" page after the event, and with a "cancelled" page if the event
is cancelled. An approved email is sent as a Resend broadcast to the provider list ID once the
organisation has connected its Resend API key (`PUT /v1/connections/email`; the key is stored
encrypted and never returned). An approved social post is published to X once the organisation
has connected its X account through OAuth (`POST /v1/connections/x/oauth/start`, then X's
redirect to `GET /v1/connections/x/oauth/callback`; this needs `PROMOTOR_X_CLIENT_ID`,
`PROMOTOR_X_CLIENT_SECRET` and `PROMOTOR_OAUTH_REDIRECT_BASE_URL`). An approved Instagram post —
the poster as a JPEG, with the approved text as its caption — is published to an Instagram Business
or Creator account once the organisation has connected it in the same way
(`/v1/connections/instagram/oauth/...`; this needs `PROMOTOR_INSTAGRAM_APP_ID`,
`PROMOTOR_INSTAGRAM_APP_SECRET`, `PROMOTOR_OAUTH_REDIRECT_BASE_URL` and the asset store, because
Instagram downloads the image from its public URL). The tokens are stored
encrypted and refreshed by the worker. The campaign agent is off by default
(`PROMOTOR_AGENT_ENABLED=true` turns it on; it needs `PROMOTOR_ANTHROPIC_API_KEY`). When it is on,
the host reports ticket sales to `POST /v1/events/{host_event_ref}/sales`, the worker collects
aggregate metrics for published items, and the agent reviews each live campaign and raises
proposals (`GET /v1/campaigns/{id}/proposals`). Staff accept or reject each one
(`POST /v1/proposals/{id}/accept`, `/reject`); accepting content is the approval of that content.
The quality of the proposals is measured by the agent eval set
([`tests/eval/README.md`](tests/eval/README.md)), run with `make test-eval`. With `PROMOTOR_ENABLED_CHANNELS=fake` (never in production) every item goes to a
recording fake channel instead. The spec is
[`docs/promo-tor-requirements.md`](docs/promo-tor-requirements.md) (open decisions in §10, delivery
plan in §13) and [`docs/promo-tor-architecture.md`](docs/promo-tor-architecture.md). The phased
build briefs are in [`prompts/`](prompts/README.md).

## Running it locally

In an activated virtualenv (Python ≥ 3.11), with Docker running:

```bash
make install            # once
make db-up && make migrate
make check              # lint + type-check + tests, including the invariants
python -m promotor.admin create-org --name "My centre"   # prints an API key, once
make run                # the API on :8000; `make worker` runs the worker
```

Settings come from `PROMOTOR_*` environment variables or a `.env` file; `.env.example` lists
them all.

## How it fits

```
ticket system ──event + change webhooks──▶ promo-tor ──generate / regenerate──▶ promo-kit
      ▲                                        │
      └──── edit / approve (API) ──────────────┤──▶ landing page host · email provider · X · Instagram
```

promo-tor starts embedded in the ticket system, which hosts the review UI and is its only client.
Its API is designed so it can later run standalone with its own UI.

## Contributing

Working conventions for humans and agents are in [`CLAUDE.md`](CLAUDE.md) and `.claude/rules/`.
