# Promo-tor — Requirements

**Project:** promo-tor
**Version:** 0.5 (draft)
**Companion:** `promo-tor-architecture.md` (stack, data model, API contract)
**Date:** 2026-10-06
**Owner:** Andy (Forward Deployed Engineer)

---

## 1. Background

A small culture centre runs a custom, self-owned online ticket system (Node/JS). Its staff are time- and labour-constrained, and the real bottleneck is PR/marketing/sales rather than ticketing itself.

**promo-kit** (a separate, stateless service) already turns an event's details into a bundle of draft marketing assets — social copy, a poster, SEO landing content and an email. It publishes nothing and stores nothing; the host owns storage, edits and publishing (promo-kit D1, D2).

That leaves the last mile manual: staff copy and paste each approved asset into Instagram, X, an email tool and something that can host a landing page, and must remember to post the mid-cycle and last-call variants at the right time. **promo-tor** closes that gap. It takes a promo kit through review and approval and then **publishes the approved assets automatically, on schedule**, to the social channels, the email provider and a temporarily hosted landing page — keeping the state that promo-kit deliberately does not.

Approval is not the end of a campaign's life. Sales can lag, a post can underperform, an event can sell out — and today noticing and reacting to that is another manual job. promo-tor's **campaign agent** watches how each live campaign is doing and **proposes** adjustments — an extra post, a new time, a rewritten variant, a sold-out replacement — for staff to accept or reject. It never publishes anything on its own (D2, D9).

---

## 2. Goals

- Remove the manual copy-and-paste step between an approved promo kit and the channels it is published to.
- Deliver the full campaign cadence (announce → mid-cycle → last-call) from a single approval session.
- Guarantee that what is published is exactly what a human approved, and that nothing goes out that is stale or wrong.
- Be provable without the ticket system: promo-tor has its own test console. The review screen for staff is built in the ticket system after that (D3, D11).
- Keep a campaign working after approval: watch how it performs and propose adjustments, so staff react to results without having to watch for them (D9).

### Non-goals (v1)

- Not a content generator — generation stays in promo-kit; promo-tor calls it over its HTTP API.
- Not a CRM, audience store or segmentation engine — the email audience stays with the host and the email provider (D5).
- Not an email delivery system — delivery, deliverability and unsubscribe handling belong to the email provider.
- Not a general-purpose social media manager — it publishes event promotion only.
- Not autonomous in its *decisions* — it acts only on content a human has approved (D2). The campaign agent proposes; only a human accepts (D9).
- Not an analytics product — metrics are collected only as the campaign agent's inputs and for status reporting.

---

## 3. Scope

### In scope (v1)

- Creating a campaign for an event by requesting a promo kit from promo-kit and storing it.
- Editing and regenerating assets (regeneration proxied to promo-kit).
- Per-item approval bound to the exact approved content.
- Scheduling the social variants against the event date.
- Automatic publishing of approved items to: a hosted landing page, an email provider, X and Instagram.
- Hosting posters and landing pages at public URLs, with expiry.
- Reacting to event changes and cancellations reported by the host.
- Status reporting back to the host.
- Collecting aggregate campaign metrics: post metrics from X and Instagram, aggregate email stats from the provider, and ticket sales pace from the host.
- A campaign agent that reviews live campaigns on a schedule and on events, and raises proposals for staff to accept or reject.
- A test console with a tester login, for one organisation: a tester types in an event, then reviews, approves, schedules and follows the campaign in promo-tor, to prove it before the ticket system connects (Phase B.1 — see §13).

### Out of scope (v1)

- A review screen for the centre's staff inside promo-tor, and user accounts. The staff screen is built in the ticket system (D11); the console and its tester login (FR-21) are for tests and for the operator.
- Multi-tenant self-service onboarding and billing.
- Paid promotion / ad campaigns.
- Analytics dashboards and reporting beyond publish status, platform post links, and the aggregate metrics the campaign agent uses.
- Recipient-level metrics of any kind (per-recipient opens, clicks or identities) (D5).
- Any agent action that takes effect without a human accepting it — auto-accept, auto-publish, auto-cancel.
- Additional channels (Facebook, TikTok, Stories sizes) — the channel adapter design must allow them, but none ship in v1.

---

## 4. Key decisions

**D1 — Separate stateful service; promo-kit stays a pure generator.**
promo-tor owns storage, approval, scheduling, publishing, hosting and cleanup, and calls promo-kit exactly as any other host would. Rationale: publishing needs a database, a scheduler, retries, idempotency and OAuth credentials — none of which belong in a stateless, horizontally scalable, eval-gated generator. Keeping them apart preserves promo-kit's D1 and keeps high-value social/email credentials in the one service that needs them. *(Alternative: a stateful module inside promo-kit — rejected; it would break promo-kit's statelessness and couple its release cycle to publishing concerns.)*

**D2 — Autonomous execution, human decisions.**
promo-kit's draft-and-approve rule (its D2) still holds end to end. What is automated is *carrying out* an approval at the right time, never granting one. An approval is bound to a hash of the exact content approved; promo-tor publishes that content byte-for-byte, and any edit to an item voids its approval.

**D3 — API-first; embedded in the ticket system first, standalone later.**
Phase A: the ticket system hosts the review/approval UI and is promo-tor's only client. Phase B: promo-tor gains its own UI and can be used without the ticket system. To make Phase B cheap, from day one:
- promo-tor's public API is the complete product — every action the ticket system's UI performs goes through it, and no workflow logic lives only in the ticket system;
- events enter through a generic event interface (payload + change webhooks), never via ticket-system database IDs or internals;
- promo-tor has its own notion of an **organisation** with connected channels; it does not borrow the ticket system's user model. The acting user's identity is passed in for audit.

*Changed on 2026-10-06 (D11):* Phase A was built as the API alone. A test console is built in promo-tor first; the ticket system builds the staff screen after it. The three rules above still hold, and they are what makes D11 possible.

**D4 — The host remains the source of truth for event facts.**
Approved content is only correct while the facts it was generated from still hold. The host notifies promo-tor of event changes (date/time, venue, price, title, ticket address), cancellation and sell-out. A change to a fact voids the approval of every unpublished item that depends on it and removes it from the schedule until re-approved.

**D5 — The email audience stays with the host and the email provider.**
The host syncs its consented mailing list to the email provider; promo-tor sends a campaign to a **provider list/audience ID**. promo-tor never receives or stores recipient personal data. Unsubscribe handling is the provider's: promo-kit's unsubscribe placeholder is mapped to the provider's unsubscribe merge tag. The recipient sees one short unsubscribe link, in the language of the email, and never the unsubscribe address as text: where the placeholder is in the text of the body and not in the address of a link, promo-tor writes the link.

**D6 — One public asset store for posters and landing pages.**
Instagram's publishing API requires the image at a public URL, so a public object store/CDN is needed anyway. Landing pages are published to the same store as static HTML (including the schema.org `Event` JSON-LD) and expire a configurable period after the event.

**D7 — Python stack.**
Built in **Python** for consistency with promo-kit and the team's other projects. Because promo-tor is decoupled from the Node/JS host (D3), the language is a free choice.

**D8 — Channel delivery order.**
Channels ship in this order: **landing page → email → X → Instagram**. Landing pages need no third-party approval; Instagram ships last because it has the most platform prerequisites (§9).

**D9 — A campaign agent that proposes, never decides.**
promo-tor runs an LLM-backed campaign agent that reviews each live campaign against its metrics and sales pace and raises **proposals**. The agent sits entirely upstream of the approval gate: its only effect is to create proposals. It cannot approve, publish, schedule, cancel or edit an item, and every proposal takes effect only when a human accepts it. Accepting a proposal that carries content *is* the approval of that content — bound to its hash exactly as in D2 — so staff act once, not twice. New or rewritten content is produced by promo-kit's regenerate endpoint with a steering hint written by the agent; promo-tor still does not generate marketing copy itself. The agent lives in promo-tor rather than promo-kit because it needs state over time (metrics, schedule, history of accepted and rejected proposals), which promo-kit deliberately does not hold (promo-kit D1). An agent failure never affects publishing of already-approved items. *(Alternative: an agent that acts directly within guardrails — rejected; it would break D2 and the "exactly what a human approved" guarantee.)*

**D10 — Infrastructure choices.**
- **Database and scheduler:** Postgres, hosted on **Neon**. The schedule lives in promo-tor's own tables and a small worker process polls for due work; there is no separate job queue. Rationale: at this volume the schedule is ordinary domain state, and a polling worker is the easiest thing to test with a controlled clock (EV-6, EV-7).
- **Email provider:** **Resend** — a broadcast sent to a provider audience ID (D5).
- **Asset store:** an **S3-compatible** object store, **Cloudflare R2** in production. The code targets the S3 API so the provider is configuration (D6).
- **Agent model:** the Anthropic API, defaulting to **Claude Opus 5.5**. The model is configuration; the agent eval set (§12) is run across candidate models, and its results decide which model is used.

**D11 — A test console in promo-tor comes first; the staff screen stays in the ticket system.**
D3 says that the ticket system hosts the review screen. That stays true for the centre's staff. But before the ticket system changes, promo-tor gets a **console** of its own, as the first part of Phase B. Rationale: the ticket system is live, and the console proves promo-tor from campaign creation to published items with no change to it. The rules:
- the console is a test and operator tool. It is not the review screen of the centre's staff. After the console proves the functions, that screen is built in the ticket system, on the same API (inertialabsxyz/efimera-ticket#58). No code moves from the console to the ticket system: what moves is the proven API and the known flow;
- the console is a client of the public API and nothing more. It runs as its own process, does every action through the API, and has no path of its own into the database. Thus it proves that the API is sufficient for the ticket system's screen (D3);
- it has every function that a full campaign needs, and no more finish than a test needs. Plain pages are sufficient;
- it serves one organisation. That organisation's API key and webhook secret stay on the console's server and never reach the browser;
- it has a login from the first day, because it can publish to real accounts: a name and an access code for each tester, as in the promo-kit console;
- it is on a public address only for the test period. Before public testing it is removed from the internet. After that the operator can run it on a local machine (§10).

*(Alternatives: build the staff screen in the ticket system first — rejected; it needs a change to a live system before promo-tor is proven. Make the console the final staff screen, opened by a link from the ticket system — rejected on 2026-10-06; staff would work in two applications with two logins.)*

---

## 5. Functional requirements

**FR-1 — Create a campaign.** Given an event (the same fields promo-kit accepts, plus a host event reference and an optional ticket address, the web address where a visitor buys a ticket), promo-tor requests a promo kit from promo-kit and stores it as a campaign in draft. promo-kit's per-asset errors are preserved as per-asset status; a campaign is created even if some assets failed.

**FR-2 — Edit and regenerate.** Any asset, and any individual social variant, can be edited. A single asset can be regenerated with an optional steering hint by calling promo-kit's regenerate endpoint. Every edit and regeneration creates a new content version; prior versions are retained.

**FR-3 — Approve.** Each publishable item (landing page, email, each social post) is approved individually. An approval records the approver, the time, and the hash of the content version approved. Any change to the item's content voids the approval (D2).

**FR-4 — Schedule.** Social variants are scheduled against the event date using configurable default offsets per variant (announce, mid-cycle, last-call); staff can override any slot. The landing page and email can be scheduled or published immediately. All times are stored with an explicit time zone.

**FR-5 — Publish.** At its scheduled time, each item is published only if it holds a valid approval whose hash matches its current content. Publishing is idempotent: a retry after a timeout or crash never produces a duplicate post or send. Each item carries a status: `draft`, `approved`, `scheduled`, `publishing`, `published`, `failed`, `cancelled`, `needs_reapproval`, `paused`. A `paused` item holds its approval but is not published until staff resume or cancel it (FR-6, FR-17).

**FR-6 — Event changes.** The host notifies promo-tor of changes to an event (D4):
- a changed fact voids approvals of unpublished dependent items and sets them to `needs_reapproval`;
- a cancelled event cancels every unpublished item and replaces or withdraws the landing page;
- a sold-out event pauses pending items, notifies the host, and triggers the campaign agent to propose a sold-out replacement (FR-19).
Already-published items are never edited or deleted automatically; the host is notified so staff can decide.

**FR-7 — Connect channels.** An organisation connects each channel once via the platform's OAuth flow (Instagram, X) or an API key (email provider). Connections request the read scopes needed for post metrics (FR-15) alongside publishing scopes. Tokens are stored encrypted, refreshed automatically, and can be disconnected. A refresh that can be tried again does not end the connection; only a refresh that the platform refuses does. An expired or revoked connection fails the affected items with a clear status rather than silently dropping them. After the platform's consent, the person comes back to the screen where the connection started and reads, in plain words, that it worked, or why it did not and what to do. The host gives a return address when it starts the flow; promo-tor sends the browser to it with the channel and a result code, and with no token, code or secret in the address. promo-tor accepts only a return address on an origin that the deployment permits, so the flow is not an open redirect. Without a return address, promo-tor shows a short page for people, not JSON.

**FR-8 — Landing page hosting.** An approved landing page is rendered to static HTML (including the `Event` JSON-LD) and published to a public URL. The visible text of the page shows the date, the venue and the price of the event and a link to its ticket address, when the event has them. A visitor sees these, and the heading, on the first screen: the poster does not fill it. These facts come from the event (D4) and are part of the content that staff approve (D2). It expires a configurable period after the event, after which it is removed or replaced with an "event has ended" page. The fixed text that promo-tor writes on the page — the date, the label of the ticket link — and the "event has ended" and "cancelled" pages are in the language of the organisation (English or Spanish), so a visitor reads no text in a different language from promo-tor. The language is part of the content that staff approve. The language of the text that promo-kit generates is promo-kit's concern.

**FR-9 — Poster hosting.** Posters are published to the public asset store. A JPEG derivative is produced for channels that require it (Instagram accepts JPEG only).

**FR-10 — Email.** An approved email is sent as a campaign through the configured email provider to a provider list ID supplied by the host (D5). The email has one short unsubscribe link, with the provider's unsubscribe address in the link and not in the visible text (D5).

**FR-11 — Social publishing.** Approved social posts are published to X and to an Instagram Business/Creator account, respecting each platform's content limits and rate limits. The platform post ID and permalink are recorded.

**FR-12 — Kill switch.** Staff can cancel all pending items for an event or for the whole organisation in one action.

**FR-13 — Host notifications.** promo-tor notifies the host (outbound webhook) when an item is published, fails, or needs re-approval, when a proposal is created or expires, and when a channel connection can no longer be used.

**FR-14 — Audit trail.** Every approval, publish, failure and cancellation — and every agent run, proposal, acceptance and rejection — is recorded with who/what triggered it and when. The record is queryable via the API.

**FR-15 — Metrics intake.** promo-tor collects aggregate metrics for each live campaign: per-post metrics from X and Instagram (e.g. impressions, engagements), aggregate email stats from the provider (e.g. opens, clicks), and ticket sales pace pushed by the host through the event interface (aggregate counts only). Metrics are stored as time series per campaign item. No recipient-level data is requested or stored (D5).

**FR-16 — Agent triggers.** The campaign agent reviews a live campaign:
- on a schedule — a configurable cadence per active campaign (e.g. daily);
- on events — a configurable time after an item is published, a sales-pace change or milestone reported by the host, a sold-out notification, and a failed publish.
A run reads the campaign's content, schedule, status, metrics, sales pace and proposal history, and produces zero or more proposals. Producing no proposal is a valid and expected outcome.

**FR-17 — Proposals.** A proposal is an API resource attached to a campaign, with: a kind, the proposed change, the agent's rationale, the metrics it relied on, and a status (`open`, `accepted`, `rejected`, `expired`). v1 kinds:
- **new post** — an additional social post, with content from promo-kit regenerate and a proposed slot;
- **reschedule** — a new time for a scheduled, unpublished item;
- **rewrite** — a new version of an unpublished item's content, from promo-kit regenerate;
- **pause** — hold a scheduled item.
Proposals never target already-published items. The number of open proposals per campaign is capped (configurable). An open proposal expires when its proposed slot passes, when the content or schedule it was based on changes, when an event fact it depends on changes (D4), or when the event is cancelled or sells out, or its items are cancelled (FR-6, FR-12). The sold-out replacement (FR-19) is raised after the sell-out and is not expired by it.

**FR-18 — Proposal review.** Staff accept or reject each proposal through the API. Accepting a proposal applies it as the acting user: a proposal carrying content creates the new content version and records an approval bound to its hash in the same action (D2, FR-3); a reschedule or pause updates the schedule. The resulting item then follows the normal pipeline (FR-4, FR-5). Rejecting records an optional reason; rejection reasons are fed back to the agent on later runs for that organisation. Staff can also edit a proposal's content before accepting — the edited content is what is approved.

**FR-19 — Sold-out replacement.** On a sold-out notification the pending items are paused (FR-6) and the agent proposes a replacement for the paused last-call — a "sold out / join the waitlist" post, generated through promo-kit — for staff to accept. Accepting it approves and schedules the replacement; the paused original is cancelled.

**FR-20 — Test console.** promo-tor has a console for one organisation, as a test and operator tool (D11). A signed-in tester can:
- create a campaign from an event typed into a form;
- list the campaigns, and see one campaign with each item, its poster, status, slot, the link to the published post and the failure code of a failed item;
- edit an item and regenerate an asset;
- approve each item. The approval carries the content hash and the facts version that the screen showed; a refusal because one of them changed is shown as "the content changed, look again";
- set or change a slot, and publish now;
- pause, resume and cancel one item, and use the kill switch for an event. The console names the kill switch "Stop all planned posts" and asks for a confirmation before it;
- connect and disconnect the channels, and see the status of each connection. After the platform's consent, the browser comes back to the console's connections page, which says in plain words that the connection worked (with the account and the expiry), or why it did not and what to do;
- see the campaign agent's proposals, and accept or reject each one. The console names them "Suggestions".
Each of these is a call to the public API (NFR-9). The console adds no action that the API does not have.

The console shows for each item only the actions that the status of the item permits, and the API stays the judge of each action. The console has the admin design that the three staff tools share (architecture §20.7): its pages use the words of a member of staff, not the field names of the API, and they keep the technical values (the content hash, the versions, the raw data of a proposal) in a closed "Technical details" part.

**FR-21 — Tester login.** Each console page except the login page needs a signed-in tester. A tester signs in with a name and an access code; the two are configuration. A tester can sign out. The name is the actor recorded for each action of that tester (FR-14). A tester removed from the configuration loses access immediately. Without configured testers the console does not start. A request that changes state is refused if it does not come from the console's own pages (cross-site request forgery). The console has no other login: it is not a screen for the centre's staff (D11).

**FR-22 — Host stand-in.** Until the ticket system is connected, the console has a form that sends an event change (updated, cancelled, sold out) and a form that sends a sales snapshot. The console signs these calls as the host does and sends them to the same public webhooks (FR-6, FR-15). The forms are removed when the ticket system sends these notifications.

---

## 6. Non-functional requirements

**NFR-1 — Decoupled / API-first.** No dependency on the host's database or code; interaction is solely via the documented HTTP API and webhooks (D3).

**NFR-2 — Reliable scheduling.** Scheduled items survive restarts and deploys. Delivery is at-least-once internally with idempotent publishing, so each item is published effectively once. A missed slot (e.g. downtime) is published late only within a configurable grace window, otherwise marked `failed` and reported.

**NFR-3 — Security.** Authenticated API access. Channel tokens and provider keys are encrypted at rest, held server-side only, and never echoed in responses or logs. Least-privilege OAuth scopes. Inbound host webhooks are signature-verified.

**NFR-4 — Data minimisation.** No recipient personal data is stored (D5). Staff identity is stored only as the actor reference supplied by the host or, from the console, the tester's name (FR-21).

**NFR-5 — Observability.** Structured logs and metrics: items scheduled/published/failed per channel, publish latency against the scheduled time, token refresh failures, agent runs and failures, proposals created/accepted/rejected/expired, and agent LLM usage and cost.

**NFR-6 — Configurable.** Default schedule offsets, landing page expiry, enabled channels, email provider, asset store, promo-kit endpoint, and the campaign agent (enabled, model, run cadence, event triggers, open-proposal cap, metrics refresh cadence) are configuration, not code.

**NFR-7 — Portability.** Runs as a containerised Python service (D7), deployable independently of the host and of promo-kit.

**NFR-8 — Bounded agent.** Each agent run has a time limit and a token/cost budget; the agent's tools are an allow-list of read operations plus "create proposal" and "call promo-kit regenerate". Agent runs are isolated from the publish pipeline — an agent failure, timeout or budget exhaustion is logged and never delays or blocks publishing.

**NFR-9 — The console is only a client.** The console has no connection to the database and uses no service code of promo-tor. It reaches promo-tor only through the public HTTP API, with the organisation's API key held on its server (D11). The API key, the webhook secret, the access codes and the session key never appear in a page, a response or a log (NFR-3).

---

## 7. User stories

- *As centre staff,* I want to approve a whole campaign once and have every post go out at the right time, so I don't have to remember to post the last-call.
- *As centre staff,* I want to be sure that what goes out is exactly what I approved, and that nothing goes out with an old date or price.
- *As centre staff,* if an event is cancelled, I want everything still scheduled to stop immediately.
- *As centre staff,* I want the event to have a shareable landing page without asking anyone to build one.
- *As the host system,* I want to drive promo-tor entirely through its API, so I can connect to it later with no change to promo-tor.
- *As the operator,* I want to take a campaign from creation to published items in promo-tor itself, so I can prove it before the ticket system changes.
- *As the centre,* I want to connect our Instagram and X accounts once, not re-enter credentials per event.
- *As centre staff,* if an event is selling slowly, I want to be told and handed a ready-to-approve fix, not a chart.
- *As centre staff,* when an event sells out, I want the last-call replaced with a "sold out" message I can approve in one click.
- *As centre staff,* I want the agent to learn from what I reject, so it stops suggesting things we don't do.

---

## 8. Inputs and outputs (summary)

**Inputs:** an event (promo-kit's input fields plus a host event reference); event-change notifications; ticket sales pace (aggregate); edits, approvals, schedule overrides and proposal accept/reject decisions from the console or the host; channel connections; an email provider list ID; aggregate metrics from X, Instagram and the email provider.

**Outputs:** a campaign with per-item content versions, approvals, schedule and status; published posts, emails and landing pages; agent proposals with rationale; outbound webhooks and an audit trail.

---

## 9. Assumptions

- promo-kit is reachable over HTTP and its API contract is stable (promo-kit `docs/promo-kit-architecture.md` §5).
- The centre's Instagram account is (or will be converted to) a Business or Creator account; personal accounts cannot be published to via the API.
- Publishing to the centre's own accounts through the centre's own Meta app does not require full Meta app review; that requirement arrives with Phase B, when third-party organisations connect accounts. *(Checked 2026-10-03: Meta's Standard Access covers an app that serves only its own Instagram professional account or one it manages, with no app review; architecture §19 item 33.)*
- X posting requires a paid API access tier at any meaningful volume; the cost is acceptable. *(Checked 2026-10-03: X now charges per request, with no tiers — $0.015 a post, $0.20 a post that has a URL. See architecture §19 item 29. The cost still needs the centre's confirmation.)*
- The host keeps its mailing list synced to the email provider with marketing consent recorded.
- Event volume is low; a single instance with a small database is sufficient.
- X and Instagram expose per-post metrics to the connected account with read scopes; X metrics access fits within the paid tier assumed above. *(Checked for X 2026-10-03: public metrics are readable with the `tweet.read` and `users.read` scopes, at the per-request price of a post read; architecture §19 item 29. Checked for Instagram 2026-10-03: aggregate media insights are readable with the `instagram_business_basic` and `instagram_business_manage_insights` scopes; architecture §13.)*
- The host can push aggregate ticket sales (e.g. tickets sold and capacity) through the event interface.
- LLM cost per agent run is small at this event volume; the budget in NFR-8 is a safety bound, not a constraint on normal use.

---

## 10. Open questions

1. ~~**Database and scheduler**~~ — *resolved:* Postgres on Neon with promo-tor's own polling worker (D10).
2. ~~**Email provider**~~ — *resolved:* Resend (D10).
3. **Asset store and landing page domain** — *store resolved:* S3-compatible, Cloudflare R2 (D10). *Still open:* should landing pages live under a subdomain of the centre's own site? (The public base URL is configuration.)
4. **Landing page expiry** — how long after the event, and removed or replaced with an "event has ended" page? *Working default (configurable): 30 days, replaced.*
5. **Default schedule offsets** — *working default (configurable):* announce on approval, mid-cycle at the halfway point between campaign creation and the event, last-call 48h before.
6. ~~**Sold-out behaviour**~~ — *resolved:* pending items pause and the campaign agent proposes a "sold out / join the waitlist" replacement for approval (FR-6, FR-19).
7. **Approval roles** — can any staff member approve, or only designated roles? (In Phase A the host decides and passes the actor.) The same rule applies to accepting proposals.
8. ~~**Agent model**~~ — *resolved:* Anthropic API, default Claude Opus 5.5; the final choice is made from eval results across candidate models (D10, §12).
9. **Agent triggers and cadence** — *working default (configurable):* one run a day per active campaign; a review 24h after each post is published; a run when sales cross 50%, 75% or 90% of capacity.
10. **Sales pace signal** — *working default:* the host sends tickets sold, capacity and an as-of time. How often is the host's choice.
11. **Proposal notifications** — *working default:* the host webhook only. Should staff also be notified directly (e.g. email) when a time-sensitive proposal is raised?
12. **The console after the test period** — it is removed from the internet before public testing (D11). *Working default:* the operator runs it on a local machine when it is necessary, with the same tester login. A console on a server behind an access service is the alternative.
13. ~~**Return to the console after a channel is connected**~~ — *resolved* (inertialabsxyz/promo-tor#61): the host gives a return address at the start of the OAuth flow, and the callback sends the browser back to it with a result code (FR-7). The console and the ticket system use the same result codes.

"Working default" items are built as configuration with the stated default and still need confirming; the architecture doc (§19) lists them with the other choices made there.

---

## 11. Success metrics

- Share of events whose full cadence (all channels, all variants) actually goes out — expected to approach 100%.
- Staff time from promo kit to fully scheduled campaign (target: one review session, < 15 minutes).
- Zero published items that differ from their approved content, or that went out after a fact change voided them.
- Publish failures per channel, and time to recovery.
- Proposal acceptance rate, and the share of proposals that expire unreviewed (a high rate means proposals are noise or badly timed).
- For accepted proposals, the change in sales pace and engagement afterwards (directional, not causal).

---

## 12. Verification

promo-tor generates no marketing copy of its own — quality of content is promo-kit's concern (promo-kit §12). promo-tor's correctness is about **invariants**: it must never publish something it should not, and never publish something twice. These are enforced as deterministic tests run on every commit, with channel adapters, the clock and the agent's LLM faked; none of these tests publishes to a real platform or calls a real model.

- **EV-1 — No publish without approval.** An item without a valid approval is never sent to a channel. *(FR-3, FR-5, D2)*
- **EV-2 — Approved bytes only.** The content sent to a channel hashes to the approved hash. *(D2)*
- **EV-3 — Edits void approval.** Any content change to an approved item returns it to draft. *(FR-3)*
- **EV-4 — Fact changes void approval.** An event-change notification voids approvals of dependent unpublished items. *(FR-6, D4)*
- **EV-5 — Cancellation is final.** After cancellation, no pending item for that event is published. *(FR-6, FR-12)*
- **EV-6 — Idempotent publishing.** Retrying a publish after a timeout or crash produces exactly one post/send. *(FR-5, NFR-2)*
- **EV-7 — Schedule correctness.** Items publish at their scheduled time (time-zone aware), and missed slots honour the grace window. *(FR-4, NFR-2)*
- **EV-8 — Channel constraints.** Content sent to each adapter meets that platform's limits and formats (e.g. JPEG at a public URL for Instagram). *(FR-9, FR-11)*
- **EV-9 — Secrets stay secret.** Channel tokens and provider keys never appear in API responses or logs; the console's API key, webhook secret, access codes and session key never appear in its pages, responses or logs. After an OAuth consent, the browser is sent only to a permitted return address, and that address holds no token, authorisation code or secret. *(NFR-3, NFR-9, FR-7)*
- **EV-10 — No recipient PII.** No recipient personal data is accepted or stored — including in metrics intake. *(D5, NFR-4, FR-15)*
- **EV-11 — Agent only proposes.** Nothing the campaign agent does, by any tool call, approves, publishes, schedules, cancels or edits an item; its only effects are proposals (and promo-kit regenerate calls). An open or rejected proposal never publishes. *(D9, NFR-8)*
- **EV-12 — Acceptance is approval.** Accepting a proposal records an approval, by the acting user, bound to the hash of the exact content accepted (including staff edits); that content then satisfies EV-1 and EV-2 like any other approved item. *(FR-18, D2)*
- **EV-13 — Stale proposals expire.** A proposal whose slot has passed, whose base content or schedule changed, whose event facts changed, or whose event was cancelled or sold out cannot be accepted — so no proposal can publish after cancellation (EV-5). *(FR-17, D4, FR-6, FR-12)*
- **EV-14 — Agent failure is isolated.** An agent error, timeout or exhausted budget does not delay or block any approved item's publish. *(NFR-8)*
- **EV-15 — The console is only a client.** The console imports no database or service module, and each action it does is a call to the public API — the host stand-in forms included, which go through the signed webhooks. *(D11, FR-20, FR-22, NFR-9)*
- **EV-16 — No console without a login.** No console page or action other than the login page is served without a valid tester session. A forged or expired session, and the session of a tester who was removed, are refused. A request that changes state without the console's own token is refused. With no testers configured the console does not start. *(FR-21)*

The console adds no path to a channel: all that it does goes through the API, so EV-1 to EV-14 hold for it with no change. EV-15 and EV-16 are the two invariants of its own.

**Agent evals.** The *quality* of proposals is not an invariant. It is checked by an eval set: a fixed golden set of campaign scenarios (e.g. slow sales, underperforming post, sell-out, healthy campaign where no proposal is the right answer) run through the real model. Each scenario is checked by objective, code-checkable assertions — no human or model judgment — for relevance (the proposal is of a kind the scenario accepts), timeliness (its slot is inside the valid window) and restraint (no proposal where none is expected). The eval set is a release gate for changes to the agent's prompt, tools or model, not a per-commit test. It can be run across several candidate models in one pass and reports each model's pass rate, cost and latency side by side; that comparison is how the agent's model is chosen (D10).

---

## 13. Phased delivery

**Phase A — The API.** Built. The plan was that the ticket system is the only client and hosts the UI; D11 changed that plan after Phase A was built.

1. Foundation: campaign store, promo-kit client, edit/version/approve (FR-1–FR-3), API auth, event-change intake (FR-6), audit trail (FR-14), host webhooks (FR-13).
2. Scheduler and publish pipeline (FR-4, FR-5, FR-12) with a fake channel.
3. Landing page + poster hosting (FR-8, FR-9).
4. Email (FR-10), including the encrypted connection store and the provider API-key connection (FR-7).
5. X (FR-7, FR-11).
6. Instagram (FR-7, FR-11).
7. Campaign agent: metrics intake (FR-15), agent triggers and runs (FR-16), proposals and review (FR-17, FR-18), sold-out replacement (FR-19), agent evals. Depends on the scheduler (A.2) and at least one live channel; channel metrics are added per channel as each ships.

**Phase B — Standalone.**

1. Test console (B.1): promo-tor's own console with a tester login and manual event entry, for one organisation (D11; FR-20, FR-21, FR-22; NFR-9; EV-15, EV-16). Depends on Phase A. Built.

Later in Phase B, not yet planned: multi-organisation onboarding, and Meta app review for third-party accounts.

The review screen for the centre's staff, and the connection of the ticket system — the event changes, the sales snapshots and the webhooks — are work in the ticket system (inertialabsxyz/efimera-ticket#58). They start after B.1 proves the functions.
