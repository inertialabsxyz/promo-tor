# Promo-tor — Architecture

**Project:** promo-tor
**Version:** 0.4 (Phase A and Phase B.1 as built)
**Date:** 2026-10-06
**Companion to:** `promo-tor-requirements.md` (referred to below as "requirements")

This document fixes *how* promo-tor is built: the stack, the package layout, the data model and
the API contract. The requirements remain the source of truth for *what* and *why*. Where this
document makes a choice the requirements leave open, it is listed in §19 for confirmation.

Phase A (A.1 to A.8) is built, and this document describes it as built. `requirements-trace.md`
names the module and the test for each requirement. `deployment.md` tells how to put it into
operation.

Phase B.1 (the test console, requirements D11) is built too (B.1a to B.1d). §20 describes it
as built.

---

## 1. Overview

promo-tor is one Python codebase run as two processes from the same image:

- **api** — a FastAPI app. Every action a client performs is a call to it (D3).
- **worker** — a loop that, on each tick, runs the periodic tasks: publish due items, deliver
  host webhooks, expire landing pages, refresh tokens, collect metrics, run the campaign agent.

```
ticket system ──API + signed webhooks──▶ api ──▶ Postgres (Neon) ◀── worker ──▶ channels
      ▲                                   │                             │       (landing · email · X · Instagram)
      └────────── signed webhooks ────────┼─────────────────────────────┤
                                          └──▶ promo-kit ◀──────────────┘ (regenerate, via the agent)
                                                                        └──▶ Anthropic API (agent only)
```

All state is in Postgres. Neither process holds state in memory between requests or ticks, so
both survive restarts (NFR-2).

Phase B.1 adds a third process from the same image (§20):

- **console** — the test and operator tool. It is a client of the api like any other: it calls `/v1`
  over HTTP and has no connection to Postgres (D11, NFR-9).

```
tester browser ──pages + forms──▶ console ──API + signed webhooks──▶ api
```

---

## 2. Technology choices

| Concern | Choice | Notes |
|---|---|---|
| Project scaffold | the `inertialabsxyz/python-claude` template: `Makefile`, `pyproject.toml`, `.gitignore`, `src/` layout, `tests/` layout | package renamed from `app` to `promotor` |
| Language / packaging | Python (`requires-python >= 3.11`; CI and the Docker image run 3.13), setuptools, `pip install -e ".[dev]"` via `make install` | D7 |
| API | FastAPI, uvicorn, Pydantic v2 | |
| Config | `pydantic-settings` (environment variables) | NFR-6; §15 |
| Database | Postgres 17 (Neon in production) | D10 |
| DB access | SQLAlchemy 2 (async) with `psycopg` 3; Alembic migrations | psycopg works through Neon's pooled endpoint; migrations use the direct endpoint |
| Scheduler | Own worker polling Postgres with `FOR UPDATE SKIP LOCKED` | D10; §10 |
| Outbound HTTP | `httpx.AsyncClient` for promo-kit, Resend, X, Instagram and host webhooks | no vendor SDKs, so every call can be faked with `httpx.MockTransport` |
| Asset store | `boto3` against the S3 API (Cloudflare R2), behind an `AssetStore` protocol | D6, D10 |
| Images | Pillow (PNG → JPEG) | FR-9 |
| Landing HTML | Jinja2 template; `nh3` to sanitise body HTML | FR-8 |
| Credential encryption | `cryptography` (`MultiFernet`) | NFR-3 |
| Agent LLM | `anthropic` (`AsyncAnthropic`), behind an `AgentModel` protocol | D9, D10 |
| Logging / metrics | `structlog`, `prometheus-client` | NFR-5 |
| Quality gate | `ruff`, `mypy --strict`, `pytest` + `pytest-asyncio`, via `make check` | `.claude/rules/testing.md` |
| Local / test database | Postgres in Docker Compose | the test suite runs offline against it; the same Compose file also runs the migration step, the api and the worker (§18) |
| Console (B.1) | A second FastAPI app that serves Jinja2 pages, with the admin design tokens that the three staff tools share (§20.7); a session cookie signed with HMAC (standard library); `httpx` to call the api; `python-multipart` to read the forms (a new dependency) | D11; §20. No JavaScript build step |
| Packaging | Docker (one image; two commands, and a third for the console) | NFR-7 |

---

## 3. Package layout and ownership

"Owner" is the delivery phase (requirements §13) that implements the module. Phase A.1 creates
**every** file below — implemented if A.1 owns it, otherwise as a stub (§3.1).

```
src/promotor/
  config.py                 Settings (§15)                                  A.1  frozen
  clock.py                  Clock protocol, SystemClock                     A.1  frozen
  runtime.py                Runtime: settings, clock, sessions, HTTP client A.1  frozen
  hashing.py                canonical JSON + content_hash (§5)              A.1  frozen
  observability.py          logging setup, secret redaction, metrics (§16)  A.1
  auth.py                   API-key auth, webhook signing/verification      A.1
  admin.py                  CLI: organisations, API keys, language          A.1
  worker.py                 tick loop over PERIODIC_TASKS (§10.4)           A.1  frozen
  schemas/                  Pydantic request/response models (§7)           A.1  frozen
  db/models.py, session.py  SQLAlchemy models (§4)                          A.1  frozen
  db/migrations/            Alembic                                         A.1  frozen
  api/app.py, deps.py, errors.py                                            A.1  frozen
  api/routes/campaigns.py, items.py, blobs.py, events.py, audit.py, health.py   A.1
  api/routes/schedule.py                                                    A.2
  api/routes/connections.py                                                 A.4 (OAuth parts: A.5, A.6)
  api/routes/sales.py, proposals.py                                         A.7
  promokit/client.py        promo-kit HTTP client (§9)                      A.1
  campaigns/service.py      create, edit, regenerate, versions              A.1
  campaigns/lifecycle.py    item status transitions (§6)                    A.1
  approvals/service.py      approve, void, validity (§5)                    A.1
  events/service.py         event-change intake (§8.1)                      A.1
  audit/service.py          audit trail                                     A.1
  webhooks/outbound.py      host notifications outbox (§8.2)                A.1
  scheduler/offsets.py, service.py   slots, overrides, pause, kill switch   A.2
  publisher/pipeline.py     run_due, publish, recovery (§10)                A.2
  channels/base.py          adapter protocol and types (§11)                A.1  frozen
  channels/registry.py      channel name → adapter                          A.1  frozen
  channels/fake.py          recording fake channel                          A.2
  channels/landing.py                                                       A.3
  channels/email.py                                                         A.4
  channels/x.py                                                             A.5
  channels/instagram.py                                                     A.6
  hosting/store.py, landing.py, poster.py, expiry.py   (§12)                A.3
  connections/crypto.py, service.py   (§13)                                 A.4
  connections/oauth.py      shared OAuth helpers, token refresh             A.5 (Instagram provider: A.6)
  metrics/service.py        sales intake, metric collection (§14.1)         A.7
  agent/model.py, tools.py, prompt.py, runner.py, triggers.py  (§14)        A.7
  proposals/service.py      create, accept, reject, expire (§14.4)          A.7
  signing.py                webhook signature (§8), no database import      B.1
  console/app.py, settings.py, auth.py, client.py  (§20)                    B.1
  console/logging.py        the console's own log configuration (§19 item 62)   B.1
  console/urls.py           the path of every console page and action       B.1
  console/pages/            one module for each area, so that the parts of B.1 own different files:
    __init__.py             what every page module uses (the template renderer)
    campaigns.py            campaigns, items and the poster (§20.3)
    connections.py, proposals.py   (§20.3)
    standin.py              the host stand-in forms (§20.4)
  console/templates/, console/static/                                       B.1
tests/unit/, tests/integration/, tests/invariants/, tests/fakes/            each phase adds its own files
tests/eval/                 agent golden set and eval tests (§14.5)         A.7
tests/console/              console tests (§20.6)                           B.1
```

### 3.1 Stubs and pre-wiring

A.1 wires everything once so that no later phase edits a shared file:

- **Runtime.** `runtime.py` holds what every function needs — `settings`, `clock`,
  `sessionmaker`, the shared `httpx.AsyncClient` (`http`), the adapter instances, and the asset
  store and agent model (built on first use, or injected by a test). There is no global state.
  A service function is `async def fn(rt, session, ...)`: it flushes but never commits, because
  the request or the worker task that opened the session owns the transaction. A periodic task
  is `async def task(rt, now)` and opens its own sessions. The signatures in this document
  (`run_due(now)`, `on_approved(item_id)`, `adapter_for(item)` …) leave `rt` and `session` out
  for brevity.
- **Service stubs.** Each later-phase function exists with its final typed signature, a
  `# Phase A.N stub — owner implements` comment, and a body of `raise NotImplementedError("Phase A.N")`.
- **Routes.** `api/app.py` registers every router. A later phase's route file exists and calls
  its service stubs; an error handler turns `NotImplementedError` into `501`.
- **Worker.** `PERIODIC_TASKS` lists every task (§10.4). The loop skips a task that raises
  `NotImplementedError`.
- **Channel registry.** All four channels plus `fake` are registered. `fake` is only
  selectable when `Settings.environment` is not `production`.
- **Hooks.** A few later-phase functions are called by earlier phases' code from day one. Their
  stubs do nothing (marked `# Phase A.N hook — owner implements`) instead of raising, so the
  caller works before the owner lands:

  | Hook | Called by | Owner |
  |---|---|---|
  | `scheduler.service.assign_default_slots(campaign_id)` | campaign creation | A.2 |
  | `scheduler.service.recompute_default_slots(event_id)` | an `eventDate` change | A.2 |
  | `scheduler.service.on_approved(item_id)` | approval | A.2 |
  | `hosting.expiry.replace_with_cancelled(campaign_id)` | event cancellation | A.3 |
  | `agent.triggers.enqueue(campaign_id, trigger, not_before)` | sold-out (A.1); published, failed (A.2) | A.7 |

  Every status change goes through `campaigns/lifecycle.py`, which later phases call and do
  not edit.
- **Lookups and views.** A later phase's service takes the organisation ID and the resource ID
  and does its own lookup with `campaigns.service.get_item` / `get_campaign` (a `404` outside
  the organisation). Its route builds the response with `campaigns.service.item_response`.

No stub remains: every phase has landed, and no module raises `NotImplementedError`. The
handling of it (the `501` handler, the worker's skip, "no violations" at approval) is still in
the code and now has nothing to catch.

**Frozen** files are changed only by A.1. During the one parallel step (A.3 with A.4) nothing
frozen may change. A later *sequential* phase that truly needs a schema change adds a new
Alembic migration and updates this document in the same PR.

### 3.2 Import rules

- `agent/` imports only `agent/`, `metrics/` read functions, `proposals/` (`create` only),
  `promokit/`, `audit/`, `observability`, `schemas/`, `db/`, `config`, `clock`, and three things
  that hold no operation: `runtime` (the `Runtime` type), `auth` (the `Actor` type, for audit
  entries) and `api/errors` (the exception types a refused tool call raises). It never
  imports `approvals/`,
  `scheduler/`, `publisher/` or `channels/` — nor `campaigns/`, `events/` or `hosting/`. A test
  enforces this (EV-11). `agent/triggers.py` imports `agent/runner.py` inside `run_due`, not at
  the top of the module: `events/`, `publisher/` and `metrics/` import `triggers` for `enqueue`,
  and must not pull in the runner and its tools with it.
- `channels/*` never import `approvals/`, `scheduler/` or `publisher/`.
- Only `publisher/pipeline.py` calls `ChannelAdapter.publish`.
- `console/` (B.1) imports only `console/`, `signing` and `schemas/` (the request and response
  models of the API). It never imports `db/`, `runtime`, `config`, `auth` or a service package,
  and no other package imports `console/`. A test enforces this (EV-15).

---

## 4. Data model

All tables have a UUID primary key `id` and timestamps stored as `timestamptz` (UTC). "enc"
columns hold `MultiFernet` ciphertext.

| Table | Key columns | Purpose |
|---|---|---|
| `organisations` | name, locale (`en`, `es`), host_webhook_url, host_webhook_secret_enc, inbound_webhook_secret_enc | D3, FR-8 |
| `api_keys` | organisation_id, key_hash, label, revoked_at | API auth; only the hash is stored |
| `events` | organisation_id, host_event_ref (unique per org), payload (jsonb), status (`active`, `sold_out`, `cancelled`), facts_version (int) | D4 |
| `campaigns` | organisation_id, event_id, status (`active`, `cancelled`), email_list_id, options (jsonb), created_by, kill_switch_at | FR-1, FR-12 |
| `campaign_items` | campaign_id, kind (`social`, `email`, `landing`, `poster`), platform (`x`, `instagram`, null), variant (`announce`, `mid`, `lastcall`, `extra`, null), status (§6), asset_status (`ok`, `error`), asset_error, current_version_id, depends_on (text[]), scheduled_at, slot_source (`default`, `override`, `on_approval`, `none`, `passed`), paused_from, published_ref, published_url, published_at, failure_code, failure_detail, origin (`kit`, `proposal`), replaces_item_id | one row per publishable item, plus one `poster` asset row |
| `content_versions` | item_id, version_no, content (jsonb), content_hash, source (`generated`, `edited`, `regenerated`, `proposal`, `derived`), created_by | FR-2; immutable |
| `blobs` | sha256 (unique), content_type, data (bytea) | poster images, stored by content hash |
| `approvals` | item_id, version_id, content_hash, approved_by, approved_at, voided_at, void_reason | FR-3 |
| `publish_attempts` | item_id, version_id, attempt_no, idempotency_key, checkpoint (jsonb), started_at, finished_at, outcome, error | FR-5, EV-6 |
| `hosted_assets` | campaign_id, item_id, kind (`landing`, `poster_png`, `poster_jpeg`, `ended_page`, `cancelled_page`), key, public_url, sha256, expires_at, removed_at | FR-8, FR-9 |
| `connections` | organisation_id, channel (`email`, `x`, `instagram`; unique per org), status (`connected`, `expired`, `revoked`), credentials_enc, scopes, account_ref, settings (jsonb), expires_at, refresh_failures, refresh_retry_at | FR-7 |
| `oauth_states` | state, organisation_id, channel, verifier_enc, return_url, expires_at | OAuth round trip |
| `webhook_outbox` | organisation_id, event_type, payload (jsonb), status (`pending`, `delivered`, `failed`), attempts, next_attempt_at | FR-13 |
| `webhook_receipts` | organisation_id, delivery_id (unique per org), received_at | inbound de-duplication |
| `audit_log` | organisation_id, campaign_id, item_id, action, actor_type (`staff`, `host`, `system`, `agent`), actor_ref, detail (jsonb), at | FR-14 |
| `sales_snapshots` | event_id, tickets_sold, capacity, as_of | FR-15 |
| `metric_samples` | item_id, source, metrics (jsonb of aggregate integers), collected_at | FR-15 |
| `metric_holds` | item_id (unique), channel (`email`, `x`, `instagram` or null), failure_code, held_at, retry_at | FR-15 |
| `agent_runs` | campaign_id, trigger, status (`pending`, `running`, `ok`, `error`, `timeout`, `budget`), not_before, started_at, finished_at, model, input_tokens, output_tokens, cost_usd, error | FR-16, NFR-8 |
| `proposals` | campaign_id, agent_run_id, kind (`new_post`, `reschedule`, `rewrite`, `pause`), status (`open`, `accepted`, `rejected`, `expired`), target_item_id, replaces_item_id, platform, proposed_content (jsonb), proposed_content_hash, proposed_scheduled_at, rationale, evidence (jsonb), base_version_id, base_scheduled_at, facts_version, event_status, decided_by, decided_at, reject_reason, expire_reason | FR-17, FR-18 |

Every table also has `created_at`, except the six whose rows already record when they were
written (`approvals.approved_at`, `publish_attempts.started_at`, `webhook_receipts.received_at`,
`audit_log.at`, `metric_samples.collected_at`, `metric_holds.held_at`). `events` and
`connections` add `updated_at`; `webhook_outbox` adds `last_error` and `delivered_at`. A
partial unique index allows one standing (not voided) approval per item, and one pending
`agent_runs` row per campaign and trigger (§14.2).

No table has a column for a recipient's name, address or any other personal data (D5, EV-10).

---

## 5. Content, hashing and approval

**Item content** is a JSON object whose shape depends on the item:

| Item | Content fields |
|---|---|
| social, X | `text` |
| social, Instagram | `text`, `poster_sha256` |
| email | `subject`, `body_html` |
| landing | `meta_title`, `meta_description`, `body_html`, `json_ld`, `poster_sha256`, `template_version`, `facts` (template version 2 and later), `locale` (template version 3 and later) |
| poster (asset, not publishable) | `sha256`, `content_type`, `template_id` |

- **Hash.** `content_hash = sha256(canonical_json(content))`, where canonical JSON is UTF-8,
  keys sorted, no insignificant whitespace, strings NFC-normalised.
- **Poster.** promo-kit returns the poster as an inline `data:` URL (or an `https:` URL if it
  is given an object store). promo-tor decodes or downloads the image at campaign creation and
  stores the bytes in `blobs`. Items that show the poster carry its `sha256`, so
  their hash covers the image. A new poster version creates a `derived` version of each
  unpublished dependent item, which voids that item's approval (EV-3).
- **Landing facts.** The landing template writes the date, the venue, the price and the ticket
  link of the page (§12), so promo-tor copies them from the event into the content: `facts` is
  an object with `event_date`, `venue`, `price` and `ticket_url`, each the value of the event
  field or `null`. The hash thus covers what the page shows. promo-tor sets `facts`, never the
  caller: from the event when the content comes from promo-kit, carried over from the current
  version on an edit or a proposal. When one of the four changes, each unpublished landing
  item gets a `derived` version with the new `facts` (§8.1). Content of template version 1
  has no `facts` key, so its hash is the same as before.
- **Landing language.** The fixed text of the page — the date, the label of the ticket link and
  the `lang` of the page — is in the language of the organisation (`organisations.locale`, §12).
  promo-tor copies it into the content as `locale`, so the hash covers it: the same content and
  the same `locale` give the same bytes. promo-tor sets `locale`, never the caller: from the
  organisation when the content comes from promo-kit, carried over from the current version on
  an edit, a proposal or a `derived` version. Thus a change of the organisation's language
  applies to new content only, and it is not a tracked fact. Content of template versions 1
  and 2 has no `locale` key, so its hash is the same as before.
- **Approval.** The approve call must carry the `content_hash` and the `facts_version` the
  approver saw; every item response gives both. It is rejected with `409` if that is not the
  item's current hash, or not the event's current facts version — so a screen that predates a
  fact change cannot re-approve content whose text did not change. An approval is **valid**
  when it is not voided and its hash equals the current version's hash.
  Once an event is `sold_out`, the approve call is a `409`: nothing more is approved for it
  directly. Accepting a proposal (§14.4) still approves — that is how the sold-out replacement
  gets out — and an item paused by the sell-out keeps its approval for staff to resume.
- **Edits.** Any new version of an unpublished item voids its approval and returns it to
  `draft`. A published item's content cannot be changed (`409`); nor can one that is
  `publishing` or `cancelled`. Saving content identical to the current version creates no
  version and voids nothing. The poster is changed only by regenerating it.
- **Fact dependency.** The tracked facts are `title`, `eventDate`, `venue`, `price` and
  `ticketUrl`. Every item defaults to depending on all five (`depends_on`). An item made
  before `ticketUrl` was a tracked fact depends on the first four, until its landing content gets
  `facts`: from then it depends on each fact that the page shows. §19 lists this as a choice to confirm.

**Channel mappings.** EV-2 is checked on the content the pipeline hands to the adapter. An
adapter may apply only these fixed, deterministic mappings to it: rendering the landing
template; replacing promo-kit's `{{unsubscribe}}` placeholder with the provider's merge tag;
converting the poster to JPEG.

**The unsubscribe mapping** (`map_unsubscribe` in `channels/email.py`; decided in
inertialabsxyz/promo-tor#50). The provider replaces its merge tag with the unsubscribe address
of the recipient, so the merge tag must be in an `href`, never in the text.

- A placeholder in a tag (`<a href="{{unsubscribe}}">`) becomes the merge tag. The text of the
  link is the text that staff approved.
- A placeholder in the text of the body (`<p>{{unsubscribe}}</p>`, as promo-kit's email template
  writes it) becomes a short link: `<a href="<merge tag>">Unsubscribe</a>`. A placeholder in the
  text of an unsubscribe link (an `a` element with the placeholder in its tag) becomes only the
  text. After a different `a` element (a named anchor, a link to a different address), the
  placeholder becomes the short link, so each placeholder in the text gives a link that works.
- A conditional comment (`<!--[if mso]> … <![endif]-->`) is mapped as the body is, because some
  email clients show what is in it. In each other comment, the placeholder becomes the merge tag.
- A tag, a comment or a quoted attribute value with no end goes to the end of the body, as it
  does in a browser. Thus the time for the mapping is in proportion to the length of the body.
- The text of the link is fixed text of promo-tor, in the language of the body: the `lang` of
  the body's `html` element. The table has `en` ("Unsubscribe") and `es` ("Cancelar la
  suscripción"). A body with no `lang`, or with a different language, gets the English text.
- The mapping is made at the send. The stored content and its hash do not change, so an email
  that was approved before this rule is sent with its approval, and gets the short link.
- Validation does not change: a body with no placeholder is a `constraint_violation`.

---

## 6. Item lifecycle

```
draft ──approve──▶ approved ──slot set──▶ scheduled ──due──▶ publishing ──▶ published
  ▲                   │                      │                    └──────▶ failed
  └──── edit ─────────┴──────────────────────┘
needs_reapproval ◀── fact change (any unpublished item)        cancelled ◀── cancel (any unpublished item)
paused ◀── pause / sold-out (approved or scheduled) ──resume──▶ the status it was paused from
```

- `scheduled` means a valid approval **and** a slot. Approving an item that already has a slot
  moves it straight to `scheduled`.
- A slot **has passed** when it is not `on_approval` and is before now, or when its source is
  `passed` (§10.1). An item with such a slot is not approved: the call is a `409 slot_passed`,
  and the item stays as it was. Staff give it a new slot first, or approve it with
  `publish_now`, which sets its slot to now (`override`). An `on_approval` slot is set to now.
  Nothing is published late because of a late approval, and nothing is approved that then
  waits for ever. The same rule applies when a paused item is resumed: a `409 slot_passed`
  unless the resume carries `publish_now`.
- An `eventDate` change can move a `default` slot of an `approved` or `scheduled` item into the
  past. The slot becomes `passed` (§10.1) and the item stays `approved` with its approval; staff
  give it a new slot or publish it now.
- Each item in a response has `slot_passed`: true for an unpublished item that is not
  `scheduled` and whose slot has passed. The host shows it as late without comparing times. A
  `scheduled` item is left out: the pipeline publishes it inside the grace window or fails it
  with `missed_slot` (§10.2). An item with no slot and no `passed` source (an email with no
  time, a `mid` or `lastcall` item of an event with no date) has not missed a slot: it is
  `approved` with `scheduled_at` null and waits for a time or a date.
- A slot can be set on any unpublished item and takes effect once the item holds a valid
  approval. A slot in the past is a `400`. "Publish now" is a `409` unless the item is
  `approved` or `scheduled` — or `failed` with its approval still valid.
- A `failed` item whose approval is still valid (a missed slot, a channel error) becomes
  `scheduled` again when staff give it a new slot; its content has not changed, so it needs no
  new approval. One whose approval is not valid must be approved again.
- `failed` carries a `failure_code`: `missed_slot`, `connection_expired`, `connection_missing`,
  `constraint_violation`, `channel_error`, `approval_invalid`.
- The `poster` asset row is never approved or published; its status stays `draft`.

---

## 7. Public API

Base path `/v1`. JSON only, except `GET /blobs/{sha256}`, whose `200` is the image bytes
(`image/png` or `image/jpeg`); its errors are JSON. Request models forbid unknown fields, and
reject text Postgres cannot store (a NUL or an unpaired surrogate) anywhere in the body.

**Auth.** `Authorization: Bearer <api key>` identifies the organisation. Mutating calls made on
behalf of staff carry `X-Actor: <host's user reference>`, stored only as the audit actor (NFR-4).
Approving an item and accepting or rejecting a proposal must carry it (`400` without), because
they record who decided. A signed host webhook carries the API key **and** the signature (§8).
The OAuth callback carries neither: the platform's redirect is tied to the organisation by `state`.
`GET /healthz` and `GET /metrics` are served at the root, outside `/v1`, without auth. So is the
OpenAPI document, `GET /openapi.json`: it describes the contract and holds no data. The
interactive documentation pages that FastAPI can serve (`/docs`, `/redoc`) are not served: the
api has no user interface (§19 item 49).

The console (B.1, §20) is not a part of this API. Its own process serves its pages on its own
address, and it calls the paths below as any client does. B.1 adds no path to this table.

**Errors.** `{ "error": "<code>", "details": ... }` with: `400` validation (never `422`),
`401` bad or missing key or signature, `404` not found in this organisation, `409` state or
hash conflict, `501` not yet implemented, `502` promo-kit unreachable (or, in the OAuth callback,
the platform). Validation details give
the location, message and type of each error and never echo the request's values (EV-9).
The OAuth callback is the one exception: a browser reads it, not a program, so it answers with a
redirect to the host or a short page for people, never with JSON (§13, §19 item 69).

| Method and path | Purpose | Phase |
|---|---|---|
| `POST /campaigns` | create a campaign from an event (FR-1) | A.1 |
| `GET /campaigns`, `GET /campaigns/{id}` | list (filter `host_event_ref`), read with items | A.1 |
| `GET /items/{id}`, `GET /items/{id}/versions` | read an item, its versions | A.1 |
| `GET /blobs/{sha256}` | the poster image with this hash, for review; only a poster of the organisation's own campaigns | A.1 |
| `PUT /items/{id}/content` | edit: new version (FR-2) | A.1 |
| `POST /campaigns/{id}/assets/{asset}/regenerate` | regenerate `social`, `email`, `landing` or `poster`; body `tweak_hint`, optional `item_ids` (FR-2) | A.1 |
| `POST /items/{id}/approve` | approve; body `content_hash`, `facts_version`, optional `publish_now` (FR-3, §6) | A.1 |
| `POST /events/{host_event_ref}/changes` | signed host webhook (FR-6, §8.1) | A.1 |
| `GET /audit` | query the audit trail (FR-14) | A.1 |
| `GET /healthz`, `GET /metrics` | liveness, Prometheus | A.1 |
| `PUT /items/{id}/schedule` | set or override a slot; `publish_now` flag (FR-4) | A.2 |
| `POST /items/{id}/pause`, `/resume`, `/cancel` | hold, release or cancel one item; `/resume` has an optional body `publish_now` (§6) | A.2 |
| `POST /events/{host_event_ref}/cancel-pending`, `POST /organisation/cancel-pending` | kill switch (FR-12) | A.2 |
| `GET /connections`, `DELETE /connections/{channel}` | list, disconnect (FR-7) | A.4 |
| `PUT /connections/email` | connect Resend with an API key and from-address | A.4 |
| `POST /connections/{channel}/oauth/start`, `GET /connections/{channel}/oauth/callback` | OAuth for `x`, `instagram`; optional start body `return_url`; the callback sends the browser back to it with a result code (§13) | A.5, A.6 |
| `POST /events/{host_event_ref}/sales` | signed host webhook: sales pace (FR-15) | A.7 |
| `GET /campaigns/{id}/proposals`, `GET /proposals/{id}` | list, read proposals (FR-17) | A.7 |
| `POST /proposals/{id}/accept`, `/reject` | review a proposal (FR-18) | A.7 |

The event object is promo-kit's (`title`, `description`, `imageUrl`, `category`, `eventDate`,
`venue`, `price`) plus `host_event_ref` and `ticketUrl`. `eventDate` must carry a UTC offset; a
naive date-time is a `400`. `ticketUrl` is optional: the address where a visitor buys a ticket,
an `http:` or `https:` URL of at most 512 characters with no white space; another value is a
`400`. Every date-time in a request or response is ISO 8601 with an offset.

---

## 8. Host webhooks

**Signing (both directions).** Header `X-Promotor-Signature: t=<unix seconds>,v1=<hex>`, where
`v1 = HMAC-SHA256(secret, "<t>.<raw body>")`. A signature older than 5 minutes is rejected.

### 8.1 Inbound

`POST /events/{host_event_ref}/changes` with `delivery_id`, `type` and, for `updated`, the new
`event`. A repeated `delivery_id` is acknowledged and ignored.

- `updated` — store the new payload. If any tracked fact changed: bump `facts_version`, void
  the approval of every unpublished item whose `depends_on` includes a changed fact, and set it
  to `needs_reapproval`. If `eventDate` changed, recompute `default` slots (§10.1). If a fact
  that a landing page shows changed (`eventDate`, `venue`, `price`, `ticketUrl`), each
  unpublished landing item of template version 2 or later first gets a `derived` version with
  the new `facts` (§5), so the content that staff approve again has the new values.
- `cancelled` — event and campaign become `cancelled`; every unpublished item becomes
  `cancelled`. A published landing page is replaced with a "cancelled" page (A.3).
- `sold_out` — event becomes `sold_out`; every `approved` or `scheduled` item becomes `paused`.
  From then on items of the event cannot be approved directly (§5).

Published items are never changed. When an inbound change affects an event that has published
items, the host is told which (FR-6).

### 8.2 Outbound

Events are written to `webhook_outbox` in the same transaction as the change that caused them,
and delivered by the worker with exponential back-off. Types: `item.published`, `item.failed`,
`item.needs_reapproval`, `items.paused`, `published_items.affected`, `proposal.created`,
`proposal.expired`, `connection.unusable`. Payloads carry IDs, statuses and URLs only.
`connection.unusable` is sent one time when a connection becomes `expired` or `revoked`, with
`{"channel", "status"}`, so that staff see it before a post on the channel fails (§13).

The body is `{ "id", "type", "created_at", "data" }`. Delivery is at-least-once, so the host
de-duplicates on `id`. The delay after the n-th failed attempt is `30s × 2^(n-1)`, capped at one
hour; after `Settings.webhook_max_attempts` the row is `failed`.

---

## 9. promo-kit client

promo-kit's contract is in its own `docs/promo-kit-architecture.md` §5.

- `generate(event, options)` → `POST /promokit`. `regenerate(asset, event, tweak_hint)` →
  `POST /promokit/regenerate`. The event that is sent has promo-kit's fields and `ticketUrl`,
  without `host_event_ref`. promo-kit ignores a field that it does not know, so `ticketUrl`
  has no effect there until promo-kit uses it for the `offers.url` of the JSON-LD.
- A per-asset `status: "error"` becomes `asset_status = error` on the items of that asset; the
  campaign is still created (FR-1). An errored asset has no content version until it is
  regenerated or edited.
- Each `(variant, platform)` pair in the social asset becomes one `social` item. promo-kit's
  variant names are used as-is: `announce`, `mid`, `lastcall`.
- An unreachable promo-kit is a `502` to the caller; nothing is stored. So is a regeneration
  whose asset comes back with `status: "error"`: the existing versions are left as they are.
  A `400` from promo-kit (it rejected the event) is passed on as a `400`. Every other answer
  that is not a `200` is a `502` too — a `401` (promo-tor's key for promo-kit is wrong) and a
  `429` (promo-kit's per-key rate limit) included: neither is the caller's error, and the
  request is not retried.
- promo-tor's request bounds are promo-kit's (title 300, description 5,000, the other event
  fields 512, a hint 500, ten brand-voice examples of 5,000 characters), so a request promo-tor
  accepts is one promo-kit accepts. `platforms` holds only `instagram` and `x`, the two names
  promo-kit allows. The fake promo-kit in the tests refuses what promo-kit refuses, so a drift
  from the contract fails a test (checked against promo-kit's `main` on 2026-10-03).
- Creating a campaign for an event promo-tor already holds, with a different tracked fact, is a
  fact change like any other (§8.1): the older campaigns' dependent approvals are voided.

---

## 10. Scheduling and the publish pipeline

### 10.1 Slots (A.2)

Default slots are computed when the campaign is created, from `Settings`:

| Item | Default | `slot_source` |
|---|---|---|
| social `announce` | on approval | `on_approval` |
| social `mid` | halfway between campaign creation and `eventDate` | `default` |
| social `lastcall` | `eventDate` minus 48h | `default` |
| landing | on approval | `on_approval` |
| email | none; staff set a time or publish now | `none` |

Offsets are applied in UTC to the offset-aware `eventDate`. With no `eventDate`, `mid` and
`lastcall` get no slot. A default slot that is before now when it is computed is not stored:
the item gets no slot and `slot_source = passed` (for example, the `lastcall` item of a
campaign made less than 48 hours before the event). An `eventDate` change recomputes `default`
and `passed` slots, so a later date gives the item its default slot again. A staff override
sets `slot_source = override` and survives an `eventDate` change.

### 10.2 Publishing (A.2)

`publisher.pipeline.run_due(now)`:

1. **Claim.** Select items with status `scheduled` and `scheduled_at <= now`, using
   `FOR UPDATE SKIP LOCKED`.
2. **Gate.** If `now - scheduled_at` exceeds the grace window → `failed` (`missed_slot`). If
   the approval is not valid → `failed` (`approval_invalid`). Re-check that neither the event
   nor the campaign is `cancelled`, and that the item was not approved before the campaign's
   `kill_switch_at`: either makes the item `cancelled`, not sent. (Cancellation and the kill
   switch cancel every pending item, so only an item that was `publishing` at that moment and
   has come back for another try can meet this check.) For the same reason, an item that
   comes back for another try after a tracked fact it depends on changed is set to
   `needs_reapproval` with its approval voided, exactly as intake does for a pending item
   (§8.1): the first attempt records those facts in its `checkpoint`, under a key the adapter
   never sees. Run the adapter's `validate` again: a
   violation → `failed` (`constraint_violation`). A `sold_out` event does not block publishing:
   sell-out pauses the pending items (§8.1), and the sold-out replacement (§14.4) must still
   publish.
3. **Mark.** Set `publishing`, insert a `publish_attempts` row with
   `idempotency_key = "<item id>:<version id>"`, commit.
4. **Send.** Recompute the content hash, confirm it equals the approval's hash, and call
   `adapter.publish`.
5. **Record.** Success → `published` with ref and URL. `PermanentError` → `failed`.
   `TransientError` → back to `scheduled` for the next tick, until the grace window ends.
   Anything else — a timeout, an unexpected error, a send still running after
   `Settings.publishing_timeout_seconds` — has an unknown outcome: the item stays `publishing`
   for recovery (§10.3).

Publishing writes the `item.published` outbox event and audit entry and queues the agent's
`post_published` trigger; failing writes `item.failed` and queues `publish_failed`. The trigger
is queued in a savepoint, so an error in it cannot undo the record of a publish (EV-14).

### 10.3 Recovery (EV-6)

An item left in `publishing` longer than `Settings.publishing_timeout_seconds` (a crash or
timeout between steps 4 and 5) is not re-sent blindly. The pipeline calls `adapter.reconcile`
with the same idempotency key and checkpoint. If the channel already has the post, it is
recorded as `published`; only if it does not is `publish` called again — by returning the item
to `scheduled`, so the retry passes the gate like any other item (and is `missed_slot` if the
grace window has ended).

The same question is asked before every attempt after the first for the same content: a retry
after a `TransientError` calls `reconcile` before `publish`, because a channel can accept a post
and still answer with an error. Each attempt starts from the checkpoint the previous one saved.

### 10.4 Worker

`worker.py` calls each entry of `PERIODIC_TASKS` with the clock's `now` every
`Settings.worker_tick_seconds`. A task that raises is logged and does not stop the others
(EV-14). The agent task additionally runs with its own time limit, in the background, at most
one at a time — so a slow run never holds up the tasks after it or the next tick. That limit is
`Settings.agent_run_timeout_seconds`, the limit of one run, so `agent.triggers.run_due` starts
at most one run per tick; the rest stay `pending` for the next.

| Task | Owner |
|---|---|
| `webhooks.outbound.deliver_due` | A.1 |
| `publisher.pipeline.run_due` | A.2 |
| `hosting.expiry.expire_due` | A.3 |
| `connections.oauth.refresh_due` | A.5 |
| `metrics.service.collect_due` | A.7 |
| `proposals.service.expire_stale` | A.7 |
| `agent.triggers.run_due` | A.7 |

---

## 11. Channel adapters

`channels/base.py` (frozen):

```python
class ChannelAdapter(Protocol):
    channel: ChannelName

    async def validate(self, content: ItemContent) -> list[ConstraintViolation]: ...
    async def publish(self, request: PublishRequest, checkpoint: Checkpoint) -> PublishResult: ...
    async def reconcile(self, request: PublishRequest, checkpoint: Checkpoint) -> PublishResult | None: ...
    async def fetch_metrics(self, published: PublishedRef) -> MetricSample | None: ...
```

- `PublishRequest` carries the item, its content, the idempotency key and the organisation.
  `Checkpoint` reads and writes the attempt's `checkpoint` JSON so a multi-step publish can
  resume. `PublishResult` is a ref and a URL. Failures are `TransientError` or `PermanentError`
  (with a `failure_code`).
- `validate` is called at approval (a violation is a `409`, so nothing unpublishable is
  approved) and again before publishing (EV-8).
- `fetch_metrics` returns aggregate integers only, or `None` if the channel has none.
- A new channel is a new module and a registry entry; nothing else changes (requirements §3).
- **Routing.** `registry.adapter_for(item)` maps a landing item to `landing`, an email item to
  `email`, and a social item to its platform. Campaign creation asks promo-kit only for the
  enabled social platforms, and creates no items for a disabled channel. When
  `Settings.enabled_channels` is exactly `fake` (never in production), items are created as if
  all four channels were enabled, and every item is routed to the fake.
- **Channels not built yet.** If an adapter's `validate` raises `NotImplementedError`, approval
  treats it as "no violations". If `publish` raises it, the item fails with `channel_error`.

| Channel | Publish | Constraints checked | Reconcile | Metrics |
|---|---|---|---|---|
| `fake` (A.2) | records every call in memory; can be told to fail, time out, or succeed without returning | configurable | by idempotency key | scripted |
| `landing` (A.3) | upload poster, render HTML, upload page (§12) | sanitised HTML, JSON-LD present | object exists with the expected hash | none |
| `email` (A.4) | Resend: create a broadcast for the audience ID (Resend's `segment_id`), then send it | subject and body present, unsubscribe placeholder present | broadcast ID in the checkpoint; read its status | whole-broadcast counts from `GET /emails/metrics` (see §19) |
| `x` (A.5) | `POST /2/tweets`, OAuth 2.0 user context; the body is the approved text only | text present, ≤ 280 weighted characters | the first attempt's time is in the checkpoint; look for the text among the account's posts since then (`GET /2/users/{id}/tweets`). X's duplicate-content refusal is "already published" | public metrics of the post (`GET /2/tweets/{id}`) |
| `instagram` (A.6) | `POST /<IG_ID>/media` creates a media container from the public JPEG URL and the approved text as the caption; when its status is `FINISHED`, `POST /<IG_ID>/media_publish` publishes it; the permalink is then read (`GET /<MEDIA_ID>`). The account's publishing limit is read first (`GET /<IG_ID>/content_publishing_limit`): at the limit is a `TransientError` | caption present, ≤ 2,200 characters, ≤ 30 hashtags, ≤ 20 @ mentions; the poster exists, converts to a JPEG of at most 8 MiB, aspect ratio 4:5 to 1.91:1 | container ID in the checkpoint; read its status. `PUBLISHED`: the post is found among the account's media (`GET /<IG_ID>/media`) by its caption and time. Anything else: not published (see §19) | aggregate media insights (`GET /<MEDIA_ID>/insights`): views, reach, likes, comments, shares, saves, total interactions |

---

## 12. Hosting (A.3)

- **`AssetStore` protocol** — `put(key, data, content_type)`, `delete(key)`, `exists(key)`,
  `get(key)`, `public_url(key)`. `R2AssetStore` uses the S3 API; tests use an in-memory store.
  `get` returns the object's bytes (or nothing); the landing channel's `reconcile` needs it. A
  failed call raises `AssetStoreError`, which the landing channel treats as a `TransientError`;
  a missing hosting setting, or an endpoint the S3 client refuses, raises
  `AssetStoreNotConfigured` (an `AssetStoreError`) on the first call that needs it — a
  `PermanentError` (`channel_error`) — so a deployment without hosting still starts.
- **Keys.** Posters `posters/<sha256>.png` and `.jpg`, where `<sha256>` is the hash of the
  stored poster. Landing pages `events/<slug>-<short id>/index.html`: the slug is the event
  title in lower-case ASCII, the short ID the first eight hex digits of the campaign ID. Public
  URL = `Settings.asset_public_base_url` + key. A poster's key never serves different bytes, so
  it is stored with a long, immutable cache lifetime; a page is replaced in place, so it is
  cached for five minutes.
- **Landing page.** A versioned Jinja2 template renders `meta_title`, `meta_description`, the
  sanitised `body_html`, the poster and the `Event` JSON-LD. `template_version` is part of the
  content, so the approved hash fixes the output: a template file is never edited once a page
  has been published with it. Neither is its style file, nor the code that formats a value for
  it.
- **Template versions.** New landing content gets the newest version, at campaign creation and
  at regeneration. An edit or a proposal keeps the version of the current content, so a page
  that staff see does not change its template under them.
  - **Version 1** shows the poster, then `body_html`, in one column.
  - **Version 2** (FR-8) puts the text on the first screen. On a wide screen (48rem and more)
    the poster is in a column beside the text and stays in view; on a narrow screen it is
    above the text, at most 45% of the height of the screen. The text column has, in this
    order: the `facts` of the content (§5) as a list — the date and time, the venue, the
    price — then `body_html`, which starts with promo-kit's heading, then the ticket link. The
    ticket link stays at the bottom edge of the screen while the text is longer than the
    screen, so it is on the first screen too. A fact that is `null` has no list entry, and a
    page with no `ticket_url` has no link. The date is written as, for example,
    `Saturday 1 August 2026, 20:00`: the wall-clock time of the offset that `eventDate`
    carries, with English names from a table in `hosting/landing.py`, not from the locale of
    the process. The label of the link is `Get tickets`. The venue and the price are the
    host's text, unchanged.
  - **Version 3** (FR-8; inertialabsxyz/promo-tor#58) has the layout of version 2, in the
    language of the content's `locale` (§5). The `html` element has `lang`. The fixed text comes
    from a table in `hosting/landing.py`, not from the locale of the process:

    | `locale` | Date | Ticket link | "Cancelled" page | "Ended" page |
    |---|---|---|---|---|
    | `en` | `Saturday 1 August 2026, 20:00` | `Get tickets` | `This event has been cancelled.` | `This event has ended.` |
    | `es` | `sábado, 1 de agosto de 2026, 20:00` | `Comprar entradas` | `Este evento se ha cancelado.` | `Este evento ha terminado.` |

  - The "ended" and "cancelled" pages have a title and one sentence, with no poster and no
    facts. They are not approved, so they are made when they replace a page: with their
    version 2 templates, in the language that the organisation has at that time, and with
    `lang` on the `html` element.
- **Language of the organisation.** `organisations.locale` is `en` (the default) or `es`. The
  admin command sets it (`create-org --locale`, `set-locale`; §19 item 10).
- **Sanitising.** `body_html` is sanitised with `nh3` against an allow-list of
  tags, attributes and URL schemes fixed in `hosting/landing.py`; the JSON-LD is written with
  sorted keys and with `<`, `>` and `&` escaped, so it cannot end its `<script>` element. The
  page carries a Content-Security-Policy that allows no script.
- **Constraints (EV-8).** `validate` reports `unsafe_html` when `body_html` holds an element
  or attribute the sanitiser would remove — so staff are told, rather than approving one thing
  and publishing another — `json_ld_missing` or `json_ld_not_event` when there is no JSON-LD
  whose `@type` is `Event`, and `unknown_template_version`. Rendering sanitises regardless.
- **Poster.** The PNG is uploaded as-is. `ensure_public_jpeg(sha256)` produces the JPEG
  derivative at a fixed quality (90, transparency flattened onto white) and returns its URL
  (used by Instagram). Each is uploaded once and recorded in `hosted_assets` for every campaign
  whose poster it is.
- **Publish and reconcile.** `publish` uploads the poster, records the page in `hosted_assets`
  (with the hash of its bytes and its expiry), then uploads the page. The record is committed
  before the upload, so from the moment a page may be public there is a row that says so.
  `reconcile` reads the object back and compares it with what the approved content renders to;
  it writes nothing, because recovery calls it while holding the item's row lock (§10.3). The
  key is saved in the attempt's checkpoint, so every attempt at a version uses the same one.
- **Expiry.** `expire_due` replaces a landing page with an "event has ended" page
  `Settings.landing_expiry_days` after `eventDate` (or removes it, per
  `Settings.landing_expiry_action`). It works from the live `landing` rows of `hosted_assets`
  and the event's current `eventDate`, so a postponed event keeps its page; an event with no
  date keeps its page until it is cancelled. The landing row gets `removed_at`, and the
  replacement is a new `ended_page` row with the same key. A page that was recorded but never
  uploaded is not replaced — unless its item is still `publishing`: the upload may yet land,
  so the record is kept for the next tick. Each change is audited (`landing.replaced`, `landing.removed`).
- **Cancellation.** A cancelled event's page is replaced with a "cancelled" page immediately,
  inside the cancellation (`replace_with_cancelled`). If the store cannot be reached, the
  cancellation still goes through (EV-5) and `expire_due` replaces the page on its next tick.
  The "cancelled" page stays; when `landing_expiry_action` is `remove`, it is removed at the
  time the landing page would have expired.

---

## 13. Connections and credentials

- One connection per organisation per channel. Credentials are encrypted with `MultiFernet`
  using `Settings.credentials_encryption_keys`, so keys can be rotated.
- **Email (A.4):** a Resend API key and a verified from-address, set through the API. The key
  is the encrypted credential; the from-address is a non-secret setting and the connection's
  account reference. Connecting makes no call to Resend: a key Resend rejects is found at the
  first send, which fails the item with `connection_expired` and marks the connection `expired`.
- **X (A.5):** OAuth 2.0 with PKCE (S256), as a confidential client when `x_client_secret` is
  set; scopes `tweet.read tweet.write users.read offline.access` — post, read the account's own
  posts and their public metrics, refresh, and nothing more. The callback also calls
  `GET /2/users/me`: the account reference is `@<username>`, and the user ID and username are the
  connection's non-secret settings. An access token lasts two hours; each refresh returns a new
  refresh token and ends the old one.
- **OAuth round trip (A.5, shared with A.6).** `connections/oauth.py` holds the parts no
  platform owns — the state, the round trip, the refresh loop — and one `OAuthProvider` per
  platform. `start` stores a random `state` with the organisation, the channel, the encrypted
  PKCE verifier and an expiry ten minutes on, and returns the platform's authorise URL (`409`
  `oauth_not_configured` without the client ID or `oauth_redirect_base_url`). The redirect URI
  is `<oauth_redirect_base_url>/v1/connections/<channel>/oauth/callback`. The callback takes
  the state out of the store in a transaction of its own, before anything else, so it works
  once whatever follows; an unknown, used, expired or other channel's state is a `400`
  `oauth_state_invalid`. A code the platform refuses is a `400` `oauth_exchange_failed`; a
  platform that does not answer is a `502` `oauth_provider_unavailable`. The start is audited
  with the member of staff; the redirect names nobody, so the connection is audited as `system`.
- **Return to the host (inertialabsxyz/promo-tor#61).** The body of `oauth/start` can hold a
  `return_url`: the address of the host's page where the person started. It is an absolute
  `http:` or `https:` URL of at most 2048 characters, and its origin (the scheme, the host name
  in lower case, and the port if the URL gives one) must be in `oauth_return_origins`. A URL
  with a user name or a password, a fragment, white space, a control character or a backslash
  is refused too. A refused address is a `400` `oauth_return_url_not_allowed`, and no state is
  stored. `start` stores the address with the state. The callback takes `state`, `code` and
  `error` as the platform gives them, and always ends with one result code
  (`schemas.enums.OAuthResult`):

  | Result | When | Status of the page |
  |---|---|---|
  | `connected` | the connection is stored | `200` |
  | `oauth_consent_denied` | the platform sent `error=access_denied`: the person did not give access | `400` |
  | `oauth_state_invalid` | no state, or a state that is unknown, used, expired or of a different channel | `400` |
  | `oauth_exchange_failed` | the platform refused the code, sent a different `error`, or sent no code | `400` |
  | `instagram_account_not_professional` | the Instagram account is not a Business or Creator account | `400` |
  | `oauth_provider_unavailable` | the platform did not answer | `502` |
  | `oauth_not_configured` | the settings of the platform were removed after the start | `409` |

  If promo-tor knows the state (also an expired state, or the state of a different channel),
  and the state has a return address whose origin is still permitted, the answer is a `303` to
  that address with `channel=<channel>&result=<result>` added to its query. A `channel` or a
  `result` that the address has already is replaced. Else the answer is a short HTML page in
  plain words, with the result code and the status of the table. An unknown or used state has
  no return address that promo-tor can trust, so it always gets the page. The state is checked
  first, so a refused consent also uses up the state. Neither answer holds a token, the code,
  the state or a secret (EV-9). Each has `Cache-Control: no-store` and
  `Referrer-Policy: no-referrer`; the page has a Content-Security-Policy that permits no script
  and no form (`default-src 'none'; style-src 'unsafe-inline'; base-uri 'none';
  form-action 'none'; frame-ancestors 'none'`). The log record `oauth_callback_result` has the
  channel and the result. The host shows the result on its page; for `connected` it reads
  `GET /connections` for the account and the expiry. promo-tor does not trust the session of
  the host: the state is the only link to the organisation.
- **Instagram (A.6):** Instagram Login for a Business or Creator account (the Instagram API
  with Instagram Login, host `graph.instagram.com`); scopes `instagram_business_basic`,
  `instagram_business_content_publish` and `instagram_business_manage_insights` — read the
  account and its media, publish, read aggregate insights, and nothing more. There is no PKCE:
  the app secret authenticates the exchange, so `start` needs both `instagram_app_id` and
  `instagram_app_secret`. The callback exchanges the code for a short-lived token, exchanges
  that for a long-lived token (60 days), and calls `GET /me`: the account reference is the
  account's ID, and the ID, the username and the account type are the connection's non-secret
  settings. The account type is compared with no regard to letter case and to white space at
  its ends, and is stored in lower case (`business`, `media_creator`). An account of a
  different type, or with no type, is refused with a `400`
  `instagram_account_not_professional`, and nothing is stored; the callback's page names the
  type that Instagram gave (or says that it gave none), and the log record has it too. There is
  no refresh token: a
  long-lived token is refreshed with itself, and Instagram refuses one that has expired. Only
  the long-lived token is stored.
- `refresh_due` refreshes tokens near expiry (fifteen minutes before). A refresh that fails
  marks the connection `expired`; items due on that channel then fail with `connection_expired`
  (FR-7), and the host gets `connection.unusable` (§8.2). "Fails" means the platform refused the
  refresh token (X: a `400`; Instagram: code `190` or `102`). This is logged one time, with the
  platform's answer: an `expired` connection is not refreshed again.
- A refresh that can be tried again leaves the connection `connected`: the platform did not
  answer, or answered with a rate limit or a `5xx`; or it refused promo-tor's own client (a `401`,
  or `invalid_client` or `unauthorized_client`), which is a fault of the deployment's client ID or
  secret, not of the refresh token. The failure is counted (NFR-5) and logged, the second kind as
  an error. `refresh_failures` counts the failures in a row and `refresh_retry_at` is the time
  of the next try: 1 minute after the first failure, doubled for each next one, at most 1 hour.
  Neither `refresh_due` nor an adapter tries before that time. A successful refresh or a new
  connect sets both back.
- A refresh holds the connection's row lock, and stores the new tokens in the transaction that
  holds it, because a refresh token works once: two refreshes at the same time, in one process
  or in two, ask the platform once. A refresh is not stopped by the cancellation of its caller
  (a shutdown, a time limit): once the platform has answered, its new tokens are the only ones
  that work, so they are stored. The api and the worker wait for such a refresh before they
  stop. A refresh whose answer is lost (a read timeout after X has
  issued new tokens) cannot be repaired: the next refresh is refused, and staff connect again.
- An adapter about to call the platform also refreshes a token that is at its end
  (`oauth.fresh_credentials`), so a worker that was down for longer than a token lasts does not
  fail the first item it publishes. An adapter that the platform answers with a `401` refreshes
  the tokens (`oauth.renew_rejected`) before it gives up the connection (§19 item 32).
- A connection that is `expired` or `revoked` (the platform says access was withdrawn) is not
  used until it is connected again, which replaces its credentials. Disconnecting deletes the
  connection and its credentials; items due on that channel then fail with `connection_missing`.
- Only adapters and the OAuth flows read credentials (`connections.service.load_credentials`).
  Decrypting one registers its values for log redaction, so a process that never saw the
  connect request masks them too.
- No response model has a credential field. `observability.py` redacts known secret values and
  credential-shaped keys from every log record (EV-9).

Exact scope names and endpoints must be checked against each platform's current documentation
when the adapter is built (requirements §9). Checked for X and for Instagram on 2026-10-03.

---

## 14. Campaign agent (A.7)

### 14.1 Metrics

- **Sales.** `POST /events/{host_event_ref}/sales` with `tickets_sold`, `capacity`, `as_of`
  → a `sales_snapshots` row. An event the organisation does not have is a `404`. A report whose
  `as_of` is not later than the latest stored one is stored, but raises no trigger.
- **Channels.** `collect_due` calls `fetch_metrics` for each published item every
  `Settings.metrics_refresh_seconds`, for `Settings.metrics_window_days` after publishing. An
  adapter that fails or has no metrics is skipped; the other items are still collected.
- A collection that fails is logged one time and puts the item on hold (`metric_holds`), so the
  worker does not repeat it at each tick. A `PermanentError` (the connection is `expired` or
  missing, or the platform refuses the call) cannot pass by itself: it is logged as one line with
  its `failure_code` and no traceback, and the item waits until the organisation's connection to
  the item's channel changes (its `updated_at` is later than `held_at`: a new connect, or a token
  refresh). Any other failure is tried again after `Settings.metrics_refresh_seconds`. A sample
  that is stored ends the hold. A hold holds no metric value and no text of the platform.
- Stored metrics are aggregate integers. A payload with any other shape is rejected (EV-10): a
  sales report by the request schema, and a channel sample by `metrics.service.aggregate_integers`
  — a flat mapping of names to non-negative integers. A sample that has one value of any other
  kind is refused whole; its valid counts are not kept, and its values are not logged.

### 14.2 Triggers

A trigger is an `agent_runs` row with status `pending` and a `not_before` time. At most one
pending run per campaign and trigger type exists at a time.

| Trigger | When |
|---|---|
| `scheduled` | every `Settings.agent_run_interval_seconds` per live campaign |
| `post_published` | `Settings.agent_post_review_delay_seconds` after an item is published |
| `sales_milestone` | a sales snapshot crosses a threshold in `Settings.agent_sales_milestones` |
| `sold_out` | the event becomes `sold_out` |
| `publish_failed` | an item fails |

- A campaign is **live** while it is `active`, its event is not `cancelled`, and the event's date
  has not passed. `run_due` keeps one pending `scheduled` run for each live campaign: the first
  one interval after the campaign was created, each later one an interval after the one before
  it, and never in the past — so after downtime a campaign gets one run, not one for each
  missed day.
- A `sales_milestone` trigger is raised when a report takes the fraction sold from below a
  threshold to that threshold or above it, for an `active` event.
- `run_due` starts the pending run that has waited longest. A run of a campaign that was
  cancelled after the trigger was queued ends `ok` without a model call. A run left `running`
  for more than two time limits was lost with its worker, and is closed as `timeout`, with the
  `agent.run` audit entry that its runner did not write.
- With `Settings.agent_enabled` false, `enqueue` adds no row and `run_due` does nothing. Runs
  that are already pending stay pending.

### 14.3 A run

`agent.runner.run(agent_run)` drives a bounded tool-use loop against the `AgentModel` protocol:

- **Read tools:** `get_campaign`, `get_schedule`, `get_metrics`, `get_sales_pace`,
  `get_proposal_history` (including rejection reasons for the organisation).
- **Write tools:** `regenerate_content(asset, tweak_hint)` — calls promo-kit and returns
  candidate content without saving it; `create_proposal(...)`.
- There are no other tools. The dispatcher is the agent's entire capability surface (EV-11).
  A call to a tool that does not exist, or with arguments the tool does not have, is answered
  with an error result and does nothing.
- **Scope.** Every tool works on the campaign of the agent run. No tool takes a campaign ID, and
  an item ID of a different campaign is "not found".
- **Candidates.** `regenerate_content` gives each piece of content promo-kit returned a
  `candidate_id` that is valid for this run only. `create_proposal` takes a `candidate_id`, never
  content: the agent chooses between what promo-kit wrote and cannot write copy itself (D9).
  `asset` is `social`, `email` or `landing`; the poster is not proposed for.
- **Transactions.** Each tool call runs in its own short transaction, so a run holds no lock
  while the model is called. A refused call leaves nothing behind.
- **Prompt.** The system prompt gives the agent's role and limits, says that no proposal is a
  correct result, describes the four kinds and the sold-out instruction (FR-19), and ends with
  the organisation's most recent rejection reasons. `get_proposal_history` returns the same
  reasons. The opening message names the campaign, the time and the trigger.
- **Bounds (NFR-8):** a maximum number of turns, a token budget and a wall-clock limit, all
  from `Settings`. Exceeding one ends the run with status `timeout` or `budget`. Any exception
  ends it with `error`. None of these affects the publish pipeline (EV-14). The turn limit and
  the token budget end a run as `budget`; the time limit, as `timeout`. The token count is
  input plus output over all turns, cached input included. When a response takes the run over
  the budget, the tools it asked for are not run.
- **Record.** The run's row gets the status, the model, the tokens and — if both prices in
  `Settings` are set — the cost. Every run writes one `agent.run` audit entry whose actor is the
  agent run. An error message is passed through the log redaction before it is stored.
- `AnthropicAgentModel` is the production implementation; the model name is
  `Settings.agent_model`. Tests use a scripted fake. It calls the Messages API through the
  Anthropic SDK with the tools as client tools, and returns the response's content blocks —
  thinking blocks included — for the runner to send back unchanged on the next turn. It sends no
  thinking, effort or sampling setting, so each model runs at its defaults. A `refusal` stop
  reason ends the run with `error`. Without `Settings.anthropic_api_key` the model cannot be
  built, and the run ends with `error`.

### 14.4 Proposals

- **Create.** Records the kind, target, proposed content and hash, proposed slot, rationale,
  evidence, and a snapshot of what it was based on: `base_version_id`, `base_scheduled_at`,
  `facts_version`, `event_status`. Refused if the campaign already has
  `Settings.agent_max_open_proposals` open, or if the target is published. Also refused: a
  campaign that is not `active`; a slot in the past; content of the wrong shape, or that the
  channel's `validate` refuses; a rewrite identical to the current content; a pause of an item
  that is not `approved` or `scheduled`. A `new_post` is a social post: it has a platform, content
  and a slot, and no target. The other kinds have a target; only a `rewrite` has content, and
  only a `reschedule` has a slot. `poster_sha256` and `template_version` are set by promo-tor, as
  for an edit (§5).
- **Fresh** means: status `open`; the proposed slot has not passed; the target's current
  version and slot equal the snapshot; the event's `facts_version` and `status` equal the
  snapshot; the event is not `cancelled`; the target is neither published nor `cancelled`;
  the proposal was created after the campaign's `kill_switch_at`, if that is set. The kill
  switch (FR-12) sets `kill_switch_at`, so it also expires proposals that have no target yet.
- **Expire.** `expire_stale` marks open proposals that are no longer fresh as `expired`, with
  an `expire_reason`: `slot_passed`, `base_content_changed`, `base_slot_changed`, `facts_changed`,
  `event_cancelled`, `event_sold_out`, `kill_switch`, `target_cancelled` or `target_published`.
  A slot has passed when it is before the clock's time; a proposal can still be accepted at its
  slot.
- **Accept.** In one transaction: lock the event row, then re-check freshness (`409` if stale,
  EV-13). The lock matters for `new_post`, which has no existing item row to serialise it
  against a concurrent event change. Then
  - `new_post` → create the item and version, approve it, schedule it;
  - `rewrite` → add the version to the target, approve it;
  - `reschedule` → set the target's slot; `pause` → pause the target.
  The body may carry edited `content`; it must carry the `content_hash` of what is being
  accepted. The approval is recorded for the acting user against that hash (EV-12), through
  `approvals.approve` with the proposal's `facts_version` and `allow_sold_out=True`: acceptance
  is the only approval a `sold_out` event still takes (§5). Without `content_hash` the call is
  a `400`; with a hash that is not the hash of what is being accepted, a `409` — as for approve.
  A `reschedule` or a `pause` carries no content: it records no approval, and a call that sends
  `content` or `content_hash` for one is a `400`. A proposal that is not `open` is a `409`. On
  acceptance the proposal's `target_item_id` is set to the item the acceptance made or changed,
  so the caller of a `new_post` learns the new item's ID.
- **Reject.** Stores an optional reason, which later runs for the organisation can read.
- **Sold-out (FR-19).** The `sold_out` trigger asks for a replacement for each paused
  `lastcall` item: a `new_post` proposal with `replaces_item_id` set. Accepting it cancels the
  paused original. If the original was published in the meantime (staff resumed it), accept is
  a `409` and nothing is added: a replacement would be a second post.

### 14.5 Evals

The evals follow the template's convention: pytest over a golden set, kept out of `make check`.

- **Golden set.** `tests/eval/golden/` holds campaign scenarios (state, metrics, sales pace,
  proposal history) with the expected outcome: which proposal kinds are acceptable, the valid
  window for a proposed slot, or that no proposal should be raised.
- **Tests.** `tests/eval/` runs every scenario through the real `AnthropicAgentModel`, with
  promo-kit faked and the model pinned by ID — and at a fixed, low temperature where the model
  accepts one (current Opus and Sonnet models reject a non-default `temperature`). Every assertion is
  code-checkable — no human or model judgment: the proposal's kind is acceptable (relevance),
  its slot is inside the window (timeliness), nothing is proposed where nothing is expected
  and the open-proposal cap is respected (restraint), and no proposal targets a published item.
- **Model comparison.** `make test-eval` runs the set once per model named in the
  `EVAL_MODELS` environment variable (comma-separated; default `Settings.agent_model`) and
  writes a summary per model: scenarios passed, tokens, cost and latency.
- **What is not a real-model test.** `make check` covers the golden files, the checks and the
  summary without a model (`tests/unit/test_eval_golden.py`), and seeds each scenario and runs it
  with the scripted fake (`tests/integration/test_eval_scenarios.py`), so an eval can fail only
  because of what the model chose. `tests/eval/README.md` describes each check.
- **Gate.** `make test-eval` needs `PROMOTOR_ANTHROPIC_API_KEY`; without it the eval tests are skipped
  with a clear message. `make test` and `make check` run `tests/unit`, `tests/integration` and
  `tests/invariants` only.

---

## 15. Configuration

`Settings` fields, all from the environment (prefix `PROMOTOR_`), with defaults where shown:

- **Core:** `environment` (`development`), `database_url`, `database_url_direct` (migrations),
  `credentials_encryption_keys`, `worker_tick_seconds` (30), `worker_metrics_port` (unset: the
  worker's metrics are not served).
- **promo-kit:** `promokit_base_url`, `promokit_api_key`, `promokit_timeout_seconds` (120).
- **Channels:** `enabled_channels` (`landing,email,x,instagram`), `email_provider` (`resend`;
  the registry picks the email adapter by this name, so another provider is a new adapter and
  a setting — NFR-6).
- **Schedule:** `mid_cycle_fraction` (0.5), `last_call_offset_seconds` (172800),
  `publish_grace_seconds` (7200), `publishing_timeout_seconds` (300).
- **Hosting:** `asset_store_endpoint`, `asset_store_bucket`, `asset_store_access_key`,
  `asset_store_secret_key`, `asset_public_base_url`, `landing_expiry_days` (30),
  `landing_expiry_action` (`replace`).
- **X / Instagram:** `x_client_id`, `x_client_secret`, `instagram_app_id`,
  `instagram_app_secret`, `oauth_redirect_base_url`, `oauth_return_origins` (the origins of the
  permitted return addresses, with a comma between them, for example
  `https://promo-tor-console.fly.dev,https://tickets.example`; empty: no return address is
  permitted, and the callback always shows its page; §13).
- **Webhooks:** `webhook_max_attempts` (8), `webhook_signature_tolerance_seconds` (300).
- **Agent:** `agent_enabled` (false), `agent_model` (`claude-opus-5-5`), `anthropic_api_key`,
  `agent_run_interval_seconds` (86400), `agent_post_review_delay_seconds` (86400),
  `agent_sales_milestones` (`0.5,0.75,0.9`), `agent_max_open_proposals` (3),
  `agent_max_turns` (12), `agent_token_budget` (200000), `agent_run_timeout_seconds` (300),
  `agent_input_price_per_mtok` and `agent_output_price_per_mtok` (used to record each run's
  cost; NFR-5),
  `metrics_refresh_seconds` (21600), `metrics_window_days` (14).

The console (B.1) has its own class, `console.settings.ConsoleSettings`, with the prefix
`PROMOTOR_CONSOLE_`. It reads none of the fields above, and the api and the worker read none
of these:

- **Console:** `api_base_url`, `api_key`, `inbound_webhook_secret` (for the host stand-in,
  §20.4), `testers` (`name:code` pairs with a comma between them), `session_secret`,
  `session_seconds` (604800), `organisation_name` (optional and not a secret: the name in the
  venue field of the shell, §20.7; the api has no call that gives it), `public_base_url`
  (optional and not a secret: the console's public address, for the return address of OAuth,
  §20.3; without it, the address of the request).

---

## 16. Observability

Structured JSON logs with a correlation ID per request and per worker task. Prometheus metrics
(NFR-5): items scheduled, published and failed per channel; publish latency against the
scheduled time; token refresh failures; webhook deliveries; agent runs by outcome; proposals by
outcome; agent tokens used and cost.

The api and the worker are separate processes with separate registries. The api serves its own
at `GET /metrics`; the worker serves its own — where publishing, webhook delivery and agent
counters are incremented — on `Settings.worker_metrics_port`.

---

## 17. Testing

- **Clock.** Everything takes a `Clock`. Tests use `tests/fakes/clock.py`.
- **Database.** Integration and invariant tests run against the Compose Postgres, in a schema
  created for the run, and every test starts with all of its tables empty. Unit tests need no
  database.
- **Fakes** in `tests/fakes/`: promo-kit, the recording channel, the asset store, the agent
  model, the host webhook receiver. Real adapters are tested with `httpx.MockTransport` against
  recorded platform responses.
- **End to end.** `tests/integration/test_end_to_end.py` runs whole campaigns through the public
  API and the worker's tick with the four real adapters together (A.8): the user story, a date
  change, a cancellation, a sell-out, a worker restart and an expired connection.
- **Invariants.** One module per invariant, `tests/invariants/test_ev<NN>_<name>.py`. For
  EV-8, EV-9, EV-10 and EV-15, each channel or area adds its own module (e.g.
  `test_ev08_<channel>.py`, `test_ev10_metrics.py`), so parallel phases do not edit the same
  file. The modules of EV-15 are `test_ev15_console_is_a_client.py`,
  `test_ev15_console_campaigns.py` and `test_ev15_console_channels.py` (§20.6).
- **Stub checks.** While a later phase's module or route is still a stub (§3.1), A.1's check of
  it lives in a module named for the owning phase: `tests/unit/test_stubs_a<N>.py` and
  `tests/integration/test_stub_routes_a<N>.py`. The phase that implements the module deletes
  its own file, so no two phases edit the same one.
- **Evals.** `tests/eval/` is separate (§14.5): the only tests that call a real model, run by
  `make test-eval` and never by `make test` or `make check`.

| Invariant | First added in |
|---|---|
| EV-3, EV-4, EV-9, EV-10 | A.1 |
| EV-1, EV-2, EV-5, EV-6, EV-7 | A.2 |
| EV-8 | A.3 to A.6, one module per channel |
| EV-11, EV-12, EV-13, EV-14 | A.7 |
| EV-15 (one module per area), EV-16 (and `test_ev09_console.py`) | B.1 |

---

## 18. Deployment

One image; `api` runs uvicorn, `worker` runs `python -m promotor.worker`. Migrations run as a
release step against `database_url_direct`. One worker instance is enough at this volume;
`SKIP LOCKED` keeps a second one safe. Neon's compute may be suspended when idle, so the first
query after a pause can be slow: connections are opened with a retry.

The worker is a continuous process, so the host must keep it in operation between requests. The
production host is Fly.io: `fly.toml` runs the api and the worker as two process groups of the
one image, and the migration step as the release command (`deployment.md` §9).

Phase B.1 adds a third command,
`uvicorn promotor.console.app:create_app --factory --no-access-log`, on port 8080. Without
`--no-access-log`, uvicorn's access line holds the query of each request. The command needs
only the console settings (§15): it has no database URL and no encryption key. On Fly the
console is a second app from the same image, with its own public address (§19 item 55):
`fly.console.toml` has one process group, no release command and no secret, and the console
calls the api through the public address of the api. That app is for the test period only:
before public testing it is removed, and the operator runs the console on a local machine
(requirements D11, §10 item 12; `deployment.md` §10).

`docker-compose.yml` is the same arrangement for a local run: Postgres, a `migrate` service that
runs the release step and exits, then `api` and `worker`, and a `console` service on port 8080
of the local machine only. The `console` service gets none of the environment of the other
services, and its tester and session key are test values. Without `PROMOTOR_ENABLED_CHANNELS`
the stack routes every item to the fake channel. `deployment.md` gives the environment
variables, the Neon URLs, key rotation, the setup of R2, Resend, X and Meta, and the console.

---

## 19. Choices made here, to confirm

These go beyond what the requirements state. Each is built as described unless changed.

1. **Fact dependency is coarse.** Every item depends on all five tracked facts, so any change
   to title, date, venue, price or ticket address sends every unpublished item back for
   re-approval (§5).
2. **X posts are text only.** The poster is used on Instagram and the landing page, not on X.
3. **Email has no default slot.** Staff choose a time or publish now (§10.1).
4. **A late approval never publishes late**, except for items whose slot is "on approval" (§6).
   It is refused (`409 slot_passed`) unless it asks to publish now, so that no item is approved
   and then waits for ever (inertialabsxyz/promo-tor#68).
5. **The approve and accept calls must carry the content hash** the user saw (§5, §14.4). The
   approve call must also carry the event's facts version. Accepting a proposal needs no
   separate one: the proposal's own `facts_version` snapshot is checked for freshness.
6. **Paused items are resumed through the API** (`/items/{id}/resume`); requirements FR-5 says
   only that staff resume or cancel them.
7. **Resend aggregate stats.** Resend's `GET /emails/metrics` returns totals for one broadcast,
   so email metrics are collected — as counts only (sent, delivered, bounced, complained,
   unsubscribed, opens and clicks). Rates and any per-email or per-recipient breakdown are never
   requested or kept (D5, §11).
8. **Validation errors are `400`,** matching promo-kit and `.claude/rules/testing.md`, not
   FastAPI's default `422`.
9. **Working defaults** from requirements §10: items 4, 5 and 9 are the `Settings` defaults
   in §15; item 10 is the sales payload in §14.1; item 11 is the host webhook in §8.2.
10. **Organisations and API keys are created with a CLI** (`promotor.admin`) in Phase A;
    self-service onboarding is Phase B. The same CLI generates an organisation's two webhook
    signing secrets, sets its webhook URL and sets its language (§12).
11. **The kill switch also expires open proposals** for the affected campaigns, including
    proposals for a new post that has no item yet (§14.4). FR-17 says proposals expire when
    "its items are cancelled"; this is the reading used.
12. **A fact change sends drafts back too.** Every unpublished item with content that depends on
    a changed fact becomes `needs_reapproval` — approved or not — because its content was
    written from the old facts (§8.1). Two date-times for the same instant at different offsets
    count as a change: the local time staff approved is different.
13. **The API serves the poster image for review** (`GET /blobs/{sha256}`), so staff can see
    what they approve before A.3 hosts anything publicly. It is authenticated like every other
    call, so a client fetches it server-side with its key, not from a public URL (the console:
    item 58).
14. **A sold-out event takes no new direct approvals.** Drafts and items sent back for
    re-approval stay unapproved; the sold-out replacement is approved by accepting its proposal.
    A sold-out event never returns to `active`, so this is final for the event.
15. **The kill switch cancels every unpublished item**, drafts included, and leaves the
    campaign `active` with `kill_switch_at` set. FR-12 says "pending items"; this reads it the
    way event cancellation reads "unpublished" (§8.1). An item approved after the kill switch
    publishes as usual.
16. **A slot in the past is refused, and "publish now" needs an approved item** (§6). The
    requirements say only that staff can override a slot or publish immediately.
17. **A failed item can be rescheduled without a new approval** while its approval is still
    valid (§6).
18. **A send is abandoned after `publishing_timeout_seconds`** and left to recovery, and every
    retry asks the channel before sending again (§10.2, §10.3).
19. **Unsafe landing HTML is refused at approval, not silently stripped** (§12). The page is
    also sanitised when it is rendered, so nothing unsafe is published either way.
20. **`AssetStore` has a `get`**, beyond the four calls first listed, so that `reconcile` can
    compare the hosted page with the approved one (§11, §12).
21. **Only the landing page expires.** Posters stay in the asset store: they are stored by
    hash, may be shared by campaigns, and Instagram posts refer to them. Requirements FR-8 and
    D6 speak of the landing page only.
22. **Expiry follows the event's current date**, and a page whose event has no date does not
    expire (§12).
23. **A "cancelled" page is never swapped for an "event has ended" page.** It stays, or is
    removed at the expiry time when expired pages are removed (§12).
24. **Expiry and cancellation leave the landing item `published`** with its URL, as FR-6
    requires of published items; the URL then serves the replacement page (or nothing).
25. **Resend's audiences are now segments.** The host's `email_list_id` is sent to Resend as
    `segment_id`; requirements D5 and D10 call it an audience ID (§11).
26. **Exactly-once email rests on the checkpoint**, because Resend has no idempotency key for
    broadcasts. The broadcast ID is saved before the send call, and every later attempt reads
    the broadcast's status first. A create whose answer was lost leaves an unused draft at
    Resend — a draft is never delivered — rather than risk a second send (§10.3, §11).
27. **Which Resend answers mean the key was rejected:** a `401`, or a `403` other than a
    `validation_error` (an unverified domain, a contacts quota) or `email_above_quota` — so a
    `403` that carries no Resend error name counts as a rejected key, as Resend's response-code
    table says. Those fail the item with `connection_expired`; any other refusal is
    `channel_error` and leaves the connection `connected`. A rate limit, a lock or a `5xx` is
    retried within the grace window (§13).
28. **Disconnecting deletes the connection** rather than marking it; `revoked` is for access the
    platform withdrew (§13). Connecting email does not call Resend to check the key or the
    from-address (§13).
29. **X is priced per request, not by tier** (checked 2026-10-03; requirements §9 assumed a paid
    tier). There is no subscription: creating a post costs $0.015, or **$0.20 if its text has a
    URL**; reading a post costs $0.005, or $0.001 when the app reads its own account's posts;
    reading a user costs $0.010. Posting, the timeline lookup that `reconcile` makes and public
    metrics are all available to the scopes in §13 at these prices, so no tier needs choosing.
    Rate limits are far above this volume (100 posts per 15 minutes per user). Credit that runs
    out blocks requests until more is bought; a `429` whose type is `usage-capped` fails the
    item with `channel_error` instead of being retried. The price of a URL is a cost for staff to
    know, not a rule the adapter enforces: the approved text is posted as approved.
30. **The weighted length is computed here, without X's tables** (§11). The count follows
    twitter-text's configuration v3: weights by code point range, 23 for a URL, 2 for an emoji
    written as several code points. X's library also holds a list of valid domain endings and of
    valid emoji; promo-tor has neither (no dependency was added). Where they would be needed,
    the reading that counts more is used: a bare domain (`centre.example/jazz`) counts as a link if
    that is more. Two cases can still count less than X does — a URL whose domain ending X does
    not know, and an emoji sequence X does not recognise. X then refuses the post and the item
    fails with `channel_error`; nothing over the limit is ever published.
31. **Exactly-once on X rests on asking first**, because X has no idempotency key (§10.3, §11).
    The first attempt's time is saved in the checkpoint before the send. Every later attempt
    lists the account's posts since then (less five minutes, for clock difference) and compares
    texts — with X's `t.co` links expanded and its HTML entities undone. If X refuses a post as
    duplicate content, the account's latest 100 posts are searched and the one found is recorded
    as the publication; if X does not list it yet, the attempt is retried. So a post staff made
    by hand with the same text counts as the item's publication. A create that X took without
    returning an ID is handled the same way: the next attempt finds the post.
32. **Which X answers end the connection.** A `401` on any API call refreshes the tokens
    first (inertialabsxyz/promo-tor#63): X did not act on the call, and the refresh token can
    still be good. If the refresh works, the call is tried again (the item stays `scheduled`).
    If X refuses the refresh too, the connection becomes `expired` and the item fails with
    `connection_expired`; so does a refresh X refuses at any other time. A
    `403` (other than duplicate content) or another `4xx` is `channel_error` and leaves the
    connection `connected`. A `429` or a `5xx` is retried within the grace window. `revoked` is
    not used for X: X answers a withdrawn grant and an expired token alike.
33. **No Meta app review for the centre's own account** (checked 2026-10-03; requirements §9).
    Meta's Instagram Platform overview says: "If your app only serves your Instagram
    professional account or an account you manage, Standard Access is all your app needs."
    Standard Access needs no app review and no business verification. Advanced Access — app
    review and business verification — is needed when the app serves accounts that have no role
    on it, which is Phase B. For Phase A, the centre's Instagram account must have a role on
    the centre's Meta app (for example, Instagram Tester).
34. **Exactly-once on Instagram rests on the container** (§10.3, §11), because Instagram has no
    idempotency key. The container ID is saved before the publish call, and every later attempt
    reads the container's status first. `FINISHED`: publish it. `IN_PROGRESS`: read the status
    up to five times, two seconds apart, then try again on the next tick. `PUBLISHED`: never
    publish it again. `EXPIRED` (24 hours, or Instagram no longer has it): look for its post
    first (item 35); if there is none, forget it, and the next attempt makes a new one. `ERROR`: forget it and fail the item with `channel_error`. A
    create whose answer was lost leaves an unpublished container at Instagram — a container is
    not a post — rather than risk a second post.
35. **A published container's post is found by its caption.** No documented call gives the media
    ID of a container. If the answer to the publish call was lost, the adapter lists the
    account's media since the first attempt (less five minutes, for clock difference) and takes
    the post with the approved caption. If Instagram does not list it yet, the attempt is
    retried; nothing is published again. So a post staff made by hand with the same caption in
    that time counts as the item's publication. The media ID is saved in the checkpoint as soon
    as it is known, so a failed read of the permalink never causes a second publish. A
    permalink that cannot be read does not fail a published item: the item is `published` with
    its ID and without a URL.
36. **The publishing limit is the number Instagram returns.** Meta's guide says 100 API-published
    posts in 24 hours; its reference page for `content_publishing_limit` says 50. The adapter
    compares `quota_usage` with `quota_total` before it makes a container, and also takes
    Instagram's own refusal (error subcode `2207042`) as "over the limit". Both are a
    `TransientError`, so the item waits within the grace window. If the limit cannot be read,
    the publish continues, because Instagram enforces the limit itself.
37. **Which Instagram answers end the connection.** Graph error code `190` or `102`, or a `401`,
    on any API call marks the connection `expired` and fails the item with `connection_expired`;
    so does a refresh Instagram refuses. Rate-limit codes (`4`, `17`, `32`, `341`, `613`, a
    `429`), codes `1` and `2`, `is_transient` errors and a `5xx` are retried within the grace
    window. Any other refusal is `channel_error` and leaves the connection `connected`.
    `revoked` is not used for Instagram: its subcodes do not separate a removed app from an
    expired token reliably.
38. **Instagram's long-lived token is refreshed fifteen minutes before its 60 days end**, by the
    same loop as X (§13). Instagram allows a refresh from 24 hours after issue, so an earlier
    refresh is possible; it is not done, to keep one rule for both platforms. If the worker is
    down through that window and the token expires, the connection becomes `expired` and staff
    connect again.
39. **Instagram's extra limits.** Beyond the §11 limits first listed, Meta documents at most 20
    @ mentions in a caption and at most 8 MiB for the image; both are checked. A character
    outside the basic plane (most emoji) is counted as 2 against the 2,200, because Meta does
    not say how it counts them. Meta also documents a width from 320 to 1,440 pixels;
    Instagram scales an image outside that range, so it is not a constraint here. The
    `impressions` insight is deprecated for new media; `views` is collected instead.
40. **A campaign is reviewed on a schedule only while it is live** (§14.2): `active`, its event
    not cancelled, and the event's date not passed. FR-16 says "per active campaign"; a campaign
    stays `active` after its event, and a daily model call for an event that is over has nothing
    to propose. An event without a date is reviewed until it is cancelled.
41. **A proposal's content is a promo-kit candidate, by construction** (§14.3). The agent's
    `create_proposal` tool takes the ID of a candidate that `regenerate_content` returned in the
    same run, not content. D9 says new or rewritten content "is produced by promo-kit's
    regenerate endpoint"; this makes it a rule of the tool and not only of the prompt.
42. **The turn limit ends a run as `budget`** (§14.3). The requirements name a time limit and a
    token/cost budget; `agent_max_turns` is treated as part of the budget.
43. **No refusal fallback, and no thinking or effort setting, for the agent's model** (§14.3).
    Each model runs at its defaults, so the eval comparison is of the models as they are. A
    request the model declines ends the run with `error`; nothing is retried on a second model.
44. **`expire_stale` and `collect_due` do their work on the worker's tick** (§14.1, §14.4). A
    stale proposal is refused by accept at once, but its status changes to `expired` — and the
    host is told — on the next tick, at most `worker_tick_seconds` later.
45. **A replacement is refused once the item it replaces was published** (§14.4). FR-19 says
    only that accepting the replacement cancels the paused original.
46. **Accepting sets the proposal's `target_item_id`** to the resulting item (§14.4). The
    response schema has no other field for the item a `new_post` created.
47. **A rewrite or a reschedule can target any unpublished item**, a draft or a failed one
    included (§14.4). FR-17 says "a scheduled, unpublished item" for a reschedule; a failed item
    whose approval is still valid is the case a reschedule is most useful for (§6). A slot on a
    draft is not an approval: the item still needs one before it publishes (EV-1).
48. **The audit entry of a rejection does not hold the reason.** The reason is free text from
    staff; it is stored on the proposal, where the agent's later runs read it (FR-18).
49. **The interactive API documentation is not served** (§7). FastAPI's `/docs` and `/redoc`
    pages are a user interface, open to anyone, that requirements §3 does not ask for.
    `/openapi.json` stays, so the host's developers can still read or render the contract.
50. **A `401` or a `429` from promo-kit is a `502`** (§9). promo-kit's contract names both; to
    promo-tor's caller each means "promo-kit could not be used", and staff try again.
51. **A rotated encryption key re-encrypts nothing by itself** (§13). `MultiFernet` reads old
    ciphertext for as long as the old key is listed; a credential moves to the new key when it is
    next saved (a token refresh, a reconnect, `set-webhook`). There is no command that
    re-encrypts everything, so an old key is retired by hand (`deployment.md` §5).
52. **The tester login follows the promo-kit console** (§20.2; requirements FR-21). A name is
    1 to 32 characters of lower-case letters, digits, `_` and `-`. An access code has at least
    16 characters and the session key at least 32. A session lasts seven days.
53. **The tester's name is the `X-Actor` value** of each call the console makes (§20.2). The
    audit trail and each approval thus show the name, not a user account.
54. **The console is a package in this repository and a command of the same image** (§20.1),
    not a separate repository. Its separation from the api is the import rule of §3.2 and its
    own process, which EV-15 checks.
55. **On Fly the console is a second app** (§18), with its own `fly` configuration file. One
    Fly app has one public host name, and the HTTPS port of the `promo-tor` app goes to the api.
56. **The console holds the organisation's inbound webhook secret** (§20.4), because it signs
    the host stand-in forms of FR-22. The secret is removed from the console with those forms.
57. **The console does not receive the outbound webhooks** (§20.3). It reads the API again on
    each page load. The organisation's host webhook URL stays unset until the ticket system
    connects.
58. **The browser gets the poster through the console** (§20.3). The console reads
    `GET /v1/blobs/{sha256}` with its API key and passes the image on, so the browser needs no key.
59. **After OAuth consent the browser goes back to the console** (§13, §20.3; requirements §10
    item 13, FR-7). The console gives its connections page as the return address, so the origin
    of the console must be in the api's `oauth_return_origins`.
60. **The webhook signature function moves to `signing.py`** (§20.1). `auth.py` imports the
    database models, so the console cannot import it. `auth.py` uses the moved function; the
    signature format (§8) does not change.
61. **The console makes the `host_event_ref`** of an event that a tester types in (§20.3). The API
    requires one, and there is no host to supply it. When the ticket system connects, its
    campaigns carry its own references.
62. **The console has its own log configuration** (§20.1). `observability.py` imports `config`
    and the database library, so the console cannot import it.
63. **The landing template writes the visible facts, in English** (§12; decided in
    inertialabsxyz/promo-tor#43). promo-tor copies the date, the venue, the price and the
    ticket address into the landing content (§5), and template version 2 puts them on the first
    screen. The date format and the `Get tickets` label are fixed English text of the template.
    Another language is a new template version: version 3 writes this text in the language of
    the organisation (§19 item 71).
64. **The heading stays in `body_html`** (§12). promo-kit writes the title as the first heading
    of the body, and the poster shows it too. The page keeps the text heading: a screen reader,
    a search engine and a visitor whose image does not load need it. Thus the facts list is
    above the heading, not below it.
65. **`ticketUrl` is promo-tor's own event field until promo-kit has it** (§7, §9). The host
    sends it, and it is a tracked fact. promo-kit's part — the field in its event and the
    `offers.url` of the JSON-LD — is an issue in its own repository.
66. **Content of template version 1 stays on version 1 until it is regenerated** (§12). An
    unpublished page of an older campaign keeps its look through edits and proposals. Staff
    get the newest version for it with a regeneration of the landing asset.
67. **The "ended" and "cancelled" pages keep their first look** (§12). They have no poster and
    no facts, so the new layout gives them nothing. Their version 2 templates change only the
    language (§19 item 71).
68. **promo-tor writes the unsubscribe link** (§5; decided in inertialabsxyz/promo-tor#50,
    option (b)). promo-kit's email template has the placeholder as text, so promo-tor adds the
    link and its text, which staff do not see at approval. This is the one text that a mapping
    adds. Staff who want a different text put the placeholder in the `href` of a link of their
    own. promo-kit's template has `lang="en"` for each email today, so a Spanish email gets
    "Unsubscribe" until promo-kit sets the `lang` of the body. The line above the link ("You
    are receiving this email because you opted in to updates.") is promo-kit's content, and
    promo-tor does not change it.
69. **The OAuth callback answers a person, not a program** (§7, §13; inertialabsxyz/promo-tor#61).
    It is the one answer of the api in HTML: the person who gave access is in a browser, and JSON
    tells them nothing. The page has no link, because without a return address promo-tor does
    not know the page of the host. A query that is not valid also gets the page, not the error
    shape of §7.
70. **The permitted return origins are a setting of the deployment** (§13, §15). A list for each
    organisation needs an API to change it. One deployment serves the hosts that its operator
    knows, so one list is sufficient. Add a list for each organisation if one deployment serves
    hosts on different origins.
71. **A connection is given up only when its grant is refused** (§13;
    inertialabsxyz/promo-tor#63). On 2026-10-09 an X connection became `expired` some time after
    a good post, and the log of that time no longer exists, so the cause is not known. The
    possible causes are: X refused promo-tor's client after a change of secrets; a refresh whose
    answer was lost; a cancelled refresh; a `401` on an API call. Thus a refused client, a
    passing fault and a `401` keep the connection and are tried again, with a wait that grows;
    a cancelled refresh still stores its tokens; and only a refused refresh token ends the
    connection, with one log line that gives X's answer. Staff are told by `connection.unusable`,
    and the metrics job stops for the items of the channel until the connection changes.

---

## 20. Test console (B.1)

Built (B.1a to B.1d). This section describes how requirements D11, FR-20, FR-21, FR-22 and
NFR-9 are built.

The console is a test and operator tool. It is not the review screen of the centre's staff:
the ticket system builds that screen later, on the same API (requirements D11). Thus the
console has every function that a full campaign needs, and plain pages are sufficient.

### 20.1 Process and boundary

- `console/app.py` has `create_app()`, a FastAPI app of its own. The third command of the image
  runs it (§18). It registers no router of `api/`, and `api/app.py` registers none of its routes.
- `console/client.py` is the only module that calls the api. It uses `httpx.AsyncClient` with
  `ConsoleSettings.api_base_url`, sends `Authorization: Bearer <api_key>` and, for a signed-in
  tester, `X-Actor: <name>`.
- The console keeps no state of its own. It has no database, no file store and no cache: each
  page reads the api again. A session is in the signed cookie only.
- The console imports the API's request and response models from `schemas/`, so a change to the
  contract fails its type-check. It imports nothing else from the api (§3.2).
- `signing.py` holds `sign` (§8), moved from `auth.py` so that the console can sign without a
  database import.
- The console configures its own logs (§19 item 62). It does not import `observability.py`.

### 20.2 Login (FR-21)

- `ConsoleSettings.testers` holds `name:code` pairs. The login page takes a name and a code and
  compares the code in constant time, also for a name that is not in the list.
- The session cookie holds the name, an expiry time and an HMAC of the two, made with
  `session_secret` and that tester's code. Thus a tester who is removed, or whose code changes,
  loses access immediately. The cookie is `HttpOnly`, `Secure` and `SameSite=Lax`.
- `POST /logout` removes the cookie and sends the browser to the login page.
- Each route except `GET /login`, `POST /login`, `GET /healthz` and `/static/*` needs a valid
  session. A page request without one is sent to the login page; a form post without one is a `401`.
- Each form carries a token derived from the session. A `POST` without a valid token is a `403`.
  No `GET` route changes state.
- `create_app()` raises an error if `testers` is empty, if a name or a code does not agree with
  §19 item 52, or if `session_secret` is too short. The console does not start without a login.
- The console has no other login: it is not a screen for the centre's staff (requirements
  FR-21, D11). Nothing outside `console/auth.py` knows how a tester signs in.

### 20.3 Pages and the calls they make (FR-20)

| Page or action | Calls (§7) |
|---|---|
| Campaign list | `GET /campaigns` |
| New campaign: a form with the event fields and an optional `email_list_id` | `POST /campaigns` |
| One campaign: each item with its content, poster, status, slot, published link and failure code. The items are in tabs, one for each channel; the event details are a view of the same page | `GET /campaigns/{id}`, `GET /blobs/{sha256}` |
| Edit an item; regenerate an asset | `PUT /items/{id}/content`; `POST /campaigns/{id}/assets/{asset}/regenerate` |
| Approve an item | `POST /items/{id}/approve` |
| Set a slot, publish now | `PUT /items/{id}/schedule` |
| Pause, resume, cancel an item | `POST /items/{id}/pause`, `/resume`, `/cancel` |
| Kill switch for an event ("Stop all planned posts"): a confirmation page, then the action | `GET /campaigns/{id}`; then `GET /campaigns/{id}`, `POST /events/{host_event_ref}/cancel-pending` |
| Connections: status, connect email, connect X or Instagram, disconnect | `GET /connections`, `PUT /connections/email`, `POST /connections/{channel}/oauth/start`, `DELETE /connections/{channel}` |
| Proposals ("Suggestions" on the pages): list, accept, reject | `GET /campaigns/{id}/proposals`, `POST /proposals/{id}/accept`, `/reject` |

- **Manual event entry.** The form has the event fields of §7. The console makes the
  `host_event_ref` from the title and a short random part, with only the characters that §7
  permits; the tester does not type it (§19 item 61). `eventDate` is
  typed as a local date and time with a time zone, and sent with its UTC offset.
- **Approval.** The approve form carries the `content_hash` and the `facts_version` of the item
  as the page showed them, and the console sends exactly those values. It never reads the item
  again to fill them in: that would approve content that the tester did not see (D2).
  A `409` is shown as "the content changed, look again", with the current content.
- **Landing preview.** The console composes the preview of a landing item itself: the poster
  from its own poster route, then the `facts` of the content when it has them, then
  `body_html` in a frame that runs no script, then the ticket address, in the order of the
  published page (§12). The facts are shown as the content holds them, not in the format of
  the template; only the date is shown as a date for people (§20.7). Content of template version
  3 and later also shows its language (`Spanish (es)`): the fixed text of the published page is
  in that language (§12). It does not render the
  page template, and the api has no preview call (EV-15). The page says that it is a preview of the structure, and, after the item is
  published, it has a link to the published page.
- **Accepting a proposal.** The same rule applies: the accept form carries the
  `proposed_content_hash` as the page showed it, and the console sends that value as
  `content_hash` (EV-12).
- **Errors.** The console shows the api's error code and its details. A `502` (promo-kit) is
  shown as "try again", and so is an api that does not answer (`api_unreachable`). The console
  never shows a secret, and the api never sends one (EV-9).
- **Connecting X or Instagram.** The console calls `oauth/start` with its connections page as
  the `return_url` (`public_base_url` and `/connections`; without that setting, the address of
  the request), and sends the browser to the `authorization_url`. After the consent, the api
  sends the browser back to that page with `channel` and `result` (§13, §19 item 59). The page
  shows the result in words for people. For `connected`: the channel, the status, the account
  name and the expiry date, from `GET /connections`. For a refusal: why, and what to do; for
  `instagram_account_not_professional`, how to change the account to a professional account in
  the Instagram app. A result code that the console does not know is shown with the code.
- **Results.** The campaign page shows the current state on each load (§19 item 57).
- **Tabs.** The campaign page shows the items in tabs: "All", then one tab for each channel
  that the campaign has an item for (Instagram, X, Email, Web page). A tab is a link to the same
  page with the tab in the address (`?tab=x`), and the server shows the items of that tab only:
  the tabs need no script, and a reload, the back button and a link from a different page keep
  the tab. Each tab shows the number of its items, how many wait for an approval and how many
  failed. After an action on an item, the browser goes back to the tab that the form was on
  (a `tab` field of the form, which the console reads and does not send to the api), with the
  item in the address. The poster is not in a tab, because it is not published as an item: it
  is in the event details (`?tab=event`), with the event facts, the forms that make a draft
  again and the link to the host stand-in.
- **Permitted actions.** Each item shows only the actions that its status permits, with one
  primary action at most. `console/actions.py` is a mirror of the rules of §6, because the
  console cannot import `campaigns/lifecycle.py` (§3.2). `tests/unit/test_console_actions.py`
  pins the mirror to that module, and `tests/console/test_campaign_tabs.py` proves that the api
  refuses each action that a page does not show. The api is still the judge (§6): a page can
  be older than the item, and the console shows the error of the api as before.
- **Confirmations.** An action that cannot be undone asks for a confirmation that names the
  object and the result. "Stop all planned posts" is a link to a confirmation page (`GET` of
  the kill switch path, which changes nothing); the form of that page does the `POST`. "Cancel
  this item", "Publish now" and "Disconnect" open a text and a second button on the same page
  (a `details` element), with no script.
- **Waiting for promo-kit.** The new campaign form and each regenerate form wait for promo-kit
  (§9). One static script, `console/static/progress.js`, shows a text about the wait after the
  submit and disables the submit buttons of these forms, so that a second press sends no second
  request. It is the only script of the console: it sends no request and reads no value, and
  each form works without it.

The console does not have the organisation kill switch (`POST /organisation/cancel-pending`):
FR-20 names the kill switch for an event only.

The host stand-in (§20.4) is a test tool. It is not in the navigation: the event details of a
campaign link to it.

### 20.4 Host stand-in (FR-22)

Two forms, for the time before the ticket system is connected:

- **Event change** — `updated`, `cancelled` or `sold_out` →
  `POST /events/{host_event_ref}/changes`, with a new `delivery_id` for each submission. An
  `updated` change carries the complete event, with the same `host_event_ref`, as §8.1 requires;
  the form shows the current event fields for the tester to change.
- **Sales snapshot** — tickets sold and capacity → `POST /events/{host_event_ref}/sales`. The
  console sets `as_of` to the current time.

The console signs the exact bytes of the body with `ConsoleSettings.inbound_webhook_secret` (§8)
and sends the API key with it, exactly as the host will. The api cannot tell the console from the host. These
forms and the secret are removed when the ticket system sends these notifications.

### 20.5 What the console must not do

- Read or write the database, or call a service function (EV-15).
- Put the API key, the webhook secret, an access code or the session key in a page, a response,
  a cookie value that can be read, or a log (EV-9).
- Change the content, the hash or the facts version between what the page showed and what the
  approve call sends (D2).
- Accept recipient data: the event form has only the fields of §7 (EV-10).

### 20.6 Tests

`tests/console/` drives the console app with `httpx`. `make test` runs this directory, and thus
`make check` does. Its client is given an `httpx.ASGITransport` to the real api app in the same
process, with the fakes of §17, so the tests prove the two apps together and nothing listens on
a port.

- **EV-15** has one module for each area, as EV-8, EV-9 and EV-10 have:
  - `tests/invariants/test_ev15_console_is_a_client.py` — the import rule of §3.2, in both
    directions; and for each method of `ApiClient`, the call that reaches the api is the one in
    the tables of §20.3 and §20.4.
  - `tests/invariants/test_ev15_console_campaigns.py` — for each action of the campaign pages,
    the call that reaches the api is the one in the table of §20.3.
  - `tests/invariants/test_ev15_console_channels.py` — the same for the connection pages, the
    proposal pages and the host stand-in forms (§20.3, §20.4).
- **EV-16** `tests/invariants/test_ev16_console_login.py` — each route without a session, with
  a forged, expired or removed tester's session, and each `POST` without its token; the start
  with no testers.
- **EV-9** `tests/invariants/test_ev09_console.py` — no configured secret is in a page, a
  response header or a log line.
- `tests/console/test_console_end_to_end.py` runs whole campaigns through the console only, on
  the fake channel. It makes no direct call to the api; it moves the clock, runs the worker's
  tick and gives the agent's fake model its script, because the console has no page for these.
  Its scenarios: an event from the form to each published item, with the link on the campaign
  page; a date change from the stand-in form; a sell-out, a proposal and its accepted
  replacement; the kill switch.
- `tests/console/test_console_links.py` follows each link and each form of each page to a route
  that is there, each tab of the campaign page included, and proves that no route answers `501`.
- `tests/console/test_campaign_tabs.py` — the tabs (each item is in exactly one channel tab),
  the title of each item, the actions that each status permits, and the
  Content-Security-Policy.
- `tests/unit/test_console_tokens.py` — the token file and the font file are the files of the
  efimera-ticket repository (a checksum), and each pair of tokens that the style sheet uses has
  sufficient contrast in the two themes (§20.7).

### 20.7 Design: the "Harbour" admin design

The console has the design of the three staff tools (the ticket admin area, this console and
the promo-kit console). The rules and each value are in the efimera-ticket repository,
`planning/admin-design-guidelines.md`. This section says how the console uses them.

- **Tokens.** `console/static/tokens.css`, `console/static/fonts/inter-latin-wght-normal.woff2`
  and `console/static/fonts/OFL.txt` are byte for byte copies of
  `src/styles/admin/tokens.css` and `src/styles/admin/fonts/` of efimera-ticket, from commit
  `2915302363733eee314ead0dcbea0ed0e5a502a3`. Do not edit a copy and do not write a second set
  of values. To change a value: change the guidelines and the token file in efimera-ticket,
  copy the file again, then record the new checksum and the new commit in
  `tests/unit/test_console_tokens.py` and here. That test fails if a copy differs from its
  recorded checksum.
- **Styles.** `console/static/styles.css` has the component styles of the console, on top of
  the tokens. It has no colour value of its own. A template has no `style` element and no
  `style` attribute.
- **Theme.** The class `admin-theme` is on the `html` element. The light or the dark theme
  follows the device (`prefers-color-scheme`). There is no switch, and nothing is stored.
- **Font.** Inter, from the font file that the console hosts. Nothing loads from a different
  site.
- **Shell.** A bar along the top: the name "Promo-tor", the areas (Campaigns, Connections, and
  Suggestions on the pages of a campaign), the venue field (`organisation_name`, if it is set)
  and the tester with "Sign out". Each page starts with a page header: where the page is, the
  title, the status, and the actions for the complete page.
- **Words and dates.** `console/display.py` gives the words of each status, the title of each
  item ("Instagram: reminder post") and each date as a date for people in the time zone
  Europe/Madrid ("Friday 16 October 2026, 20:30"). Each time zone field starts with that zone.
  The exact values of the api stay on the page, in a closed "Technical details" part.
- **Suggestions in the navigation.** A suggestion belongs to one campaign, and the api has no
  call that gives the suggestions of all campaigns. Thus the area "Suggestions" shows on the
  pages of a campaign, and the number of open suggestions shows only on the suggestions page,
  which reads them. A number on each page needs one more call on each page; that is not done.
- **Content of the recipient.** An email, a landing page and a poster are not themed: the frame
  that shows them has the light canvas of the browser in the two themes.
- **Content-Security-Policy.** Each answer of the console has this policy
  (`console/app.py`, `CONTENT_SECURITY_POLICY`):
  `default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self';
  img-src 'self' data: https: http:; base-uri 'none'; frame-ancestors 'none'`.
  The one script is `static/progress.js`, and the one font is the hosted Inter file.
  `'unsafe-inline'` in `style-src` and the open `img-src` are there for one reason: an email or
  a landing page is shown in a frame (`srcdoc`), the frame gets the policy of the page, and
  that HTML has styles and images of its own. The console's own templates need neither. There
  is no `form-action`, because the form that starts OAuth is answered with a redirect to the
  platform.
