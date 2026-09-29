# Promo-tor — Requirements

**Project:** promo-tor
**Version:** 0.1 (draft)
**Date:** 2026-09-29
**Owner:** Andy (Forward Deployed Engineer)

---

## 1. Background

A small culture centre runs a custom, self-owned online ticket system (Node/JS). Its staff are time- and labour-constrained, and the real bottleneck is PR/marketing/sales rather than ticketing itself.

**promo-kit** (a separate, stateless service) already turns an event's details into a bundle of draft marketing assets — social copy, a poster, SEO landing content and an email. It publishes nothing and stores nothing; the host owns storage, edits and publishing (promo-kit D1, D2).

That leaves the last mile manual: staff copy and paste each approved asset into Instagram, X, an email tool and something that can host a landing page, and must remember to post the mid-cycle and last-call variants at the right time. **promo-tor** closes that gap. It takes a promo kit through review and approval and then **publishes the approved assets automatically, on schedule**, to the social channels, the email provider and a temporarily hosted landing page — keeping the state that promo-kit deliberately does not.

---

## 2. Goals

- Remove the manual copy-and-paste step between an approved promo kit and the channels it is published to.
- Deliver the full campaign cadence (announce → mid-cycle → last-call) from a single approval session.
- Guarantee that what is published is exactly what a human approved, and that nothing goes out that is stale or wrong.
- Start embedded in the ticket system, but be usable without it later (D3).

### Non-goals (v1)

- Not a content generator — generation stays in promo-kit; promo-tor calls it over its HTTP API.
- Not a CRM, audience store or segmentation engine — the email audience stays with the host and the email provider (D5).
- Not an email delivery system — delivery, deliverability and unsubscribe handling belong to the email provider.
- Not a general-purpose social media manager — it publishes event promotion only.
- Not autonomous in its *decisions* — it acts only on content a human has approved (D2).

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

### Out of scope (v1)

- A standalone user interface and user accounts (Phase B — see §13).
- Multi-tenant self-service onboarding and billing.
- Paid promotion / ad campaigns.
- Analytics beyond publish status and platform post links.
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

**D4 — The host remains the source of truth for event facts.**
Approved content is only correct while the facts it was generated from still hold. The host notifies promo-tor of event changes (date/time, venue, price, title), cancellation and sell-out. A change to a fact voids the approval of every unpublished item that depends on it and removes it from the schedule until re-approved.

**D5 — The email audience stays with the host and the email provider.**
The host syncs its consented mailing list to the email provider; promo-tor sends a campaign to a **provider list/audience ID**. promo-tor never receives or stores recipient personal data. Unsubscribe handling is the provider's: promo-kit's unsubscribe placeholder is mapped to the provider's unsubscribe merge tag.

**D6 — One public asset store for posters and landing pages.**
Instagram's publishing API requires the image at a public URL, so a public object store/CDN is needed anyway. Landing pages are published to the same store as static HTML (including the schema.org `Event` JSON-LD) and expire a configurable period after the event.

**D7 — Python stack.**
Built in **Python** for consistency with promo-kit and the team's other projects. Because promo-tor is decoupled from the Node/JS host (D3), the language is a free choice.

**D8 — Channel delivery order.**
Channels ship in this order: **landing page → email → X → Instagram**. Landing pages need no third-party approval; Instagram ships last because it has the most platform prerequisites (§9).

---

## 5. Functional requirements

**FR-1 — Create a campaign.** Given an event (the same fields promo-kit accepts, plus a host event reference), promo-tor requests a promo kit from promo-kit and stores it as a campaign in draft. promo-kit's per-asset errors are preserved as per-asset status; a campaign is created even if some assets failed.

**FR-2 — Edit and regenerate.** Any asset, and any individual social variant, can be edited. A single asset can be regenerated with an optional steering hint by calling promo-kit's regenerate endpoint. Every edit and regeneration creates a new content version; prior versions are retained.

**FR-3 — Approve.** Each publishable item (landing page, email, each social post) is approved individually. An approval records the approver, the time, and the hash of the content version approved. Any change to the item's content voids the approval (D2).

**FR-4 — Schedule.** Social variants are scheduled against the event date using configurable default offsets per variant (announce, mid-cycle, last-call); staff can override any slot. The landing page and email can be scheduled or published immediately. All times are stored with an explicit time zone.

**FR-5 — Publish.** At its scheduled time, each item is published only if it holds a valid approval whose hash matches its current content. Publishing is idempotent: a retry after a timeout or crash never produces a duplicate post or send. Each item carries a status: `draft`, `approved`, `scheduled`, `publishing`, `published`, `failed`, `cancelled`, `needs_reapproval`.

**FR-6 — Event changes.** The host notifies promo-tor of changes to an event (D4):
- a changed fact voids approvals of unpublished dependent items and sets them to `needs_reapproval`;
- a cancelled event cancels every unpublished item and replaces or withdraws the landing page;
- a sold-out event pauses pending items and notifies the host.
Already-published items are never edited or deleted automatically; the host is notified so staff can decide.

**FR-7 — Connect channels.** An organisation connects each channel once via the platform's OAuth flow (Instagram, X) or an API key (email provider). Tokens are stored encrypted, refreshed automatically, and can be disconnected. An expired or revoked connection fails the affected items with a clear status rather than silently dropping them.

**FR-8 — Landing page hosting.** An approved landing page is rendered to static HTML (including the `Event` JSON-LD) and published to a public URL. It expires a configurable period after the event, after which it is removed or replaced with an "event has ended" page.

**FR-9 — Poster hosting.** Posters are published to the public asset store. A JPEG derivative is produced for channels that require it (Instagram accepts JPEG only).

**FR-10 — Email.** An approved email is sent as a campaign through the configured email provider to a provider list ID supplied by the host (D5).

**FR-11 — Social publishing.** Approved social posts are published to X and to an Instagram Business/Creator account, respecting each platform's content limits and rate limits. The platform post ID and permalink are recorded.

**FR-12 — Kill switch.** Staff can cancel all pending items for an event or for the whole organisation in one action.

**FR-13 — Host notifications.** promo-tor notifies the host (outbound webhook) when an item is published, fails, or needs re-approval.

**FR-14 — Audit trail.** Every approval, publish, failure and cancellation is recorded with who/what triggered it and when. The record is queryable via the API.

---

## 6. Non-functional requirements

**NFR-1 — Decoupled / API-first.** No dependency on the host's database or code; interaction is solely via the documented HTTP API and webhooks (D3).

**NFR-2 — Reliable scheduling.** Scheduled items survive restarts and deploys. Delivery is at-least-once internally with idempotent publishing, so each item is published effectively once. A missed slot (e.g. downtime) is published late only within a configurable grace window, otherwise marked `failed` and reported.

**NFR-3 — Security.** Authenticated API access. Channel tokens and provider keys are encrypted at rest, held server-side only, and never echoed in responses or logs. Least-privilege OAuth scopes. Inbound host webhooks are signature-verified.

**NFR-4 — Data minimisation.** No recipient personal data is stored (D5). Staff identity is stored only as the actor reference supplied by the host.

**NFR-5 — Observability.** Structured logs and metrics: items scheduled/published/failed per channel, publish latency against the scheduled time, token refresh failures.

**NFR-6 — Configurable.** Default schedule offsets, landing page expiry, enabled channels, email provider, asset store and promo-kit endpoint are configuration, not code.

**NFR-7 — Portability.** Runs as a containerised Python service (D7), deployable independently of the host and of promo-kit.

---

## 7. User stories

- *As centre staff,* I want to approve a whole campaign once and have every post go out at the right time, so I don't have to remember to post the last-call.
- *As centre staff,* I want to be sure that what goes out is exactly what I approved, and that nothing goes out with an old date or price.
- *As centre staff,* if an event is cancelled, I want everything still scheduled to stop immediately.
- *As centre staff,* I want the event to have a shareable landing page without asking anyone to build one.
- *As the host system,* I want to drive promo-tor entirely through its API so its UI can live inside mine for now.
- *As the centre,* I want to connect our Instagram and X accounts once, not re-enter credentials per event.

---

## 8. Inputs and outputs (summary)

**Inputs:** an event (promo-kit's input fields plus a host event reference); event-change notifications; edits, approvals and schedule overrides from the host UI; channel connections; an email provider list ID.

**Outputs:** a campaign with per-item content versions, approvals, schedule and status; published posts, emails and landing pages; outbound webhooks and an audit trail.

---

## 9. Assumptions

- promo-kit is reachable over HTTP and its API contract is stable (promo-kit `docs/promo-kit-architecture.md` §5).
- The centre's Instagram account is (or will be converted to) a Business or Creator account; personal accounts cannot be published to via the API.
- Publishing to the centre's own accounts through the centre's own Meta app does not require full Meta app review; that requirement arrives with Phase B, when third-party organisations connect accounts. *(To be re-verified against Meta's current rules before Instagram work starts.)*
- X posting requires a paid API access tier at any meaningful volume; the cost is acceptable. *(To be confirmed against current pricing.)*
- The host keeps its mailing list synced to the email provider with marketing consent recorded.
- Event volume is low; a single instance with a small database is sufficient.

---

## 10. Open questions

1. **Database and scheduler** — Postgres + a durable job queue, or something lighter at this volume?
2. **Email provider** — which provider (e.g. Mailchimp, Postmark, Resend), and does the centre already use one?
3. **Asset store and landing page domain** — which object store/CDN, and should landing pages live under a subdomain of the centre's own site?
4. **Landing page expiry** — how long after the event, and removed or replaced with an "event has ended" page?
5. **Default schedule offsets** — e.g. announce at creation, mid-cycle at the halfway point, last-call 48h before?
6. **Sold-out behaviour** — pause the last-call, or replace it with a "sold out / join the waitlist" message (which would need a new approval)?
7. **Approval roles** — can any staff member approve, or only designated roles? (In Phase A the host decides and passes the actor.)

---

## 11. Success metrics

- Share of events whose full cadence (all channels, all variants) actually goes out — expected to approach 100%.
- Staff time from promo kit to fully scheduled campaign (target: one review session, < 15 minutes).
- Zero published items that differ from their approved content, or that went out after a fact change voided them.
- Publish failures per channel, and time to recovery.

---

## 12. Verification

promo-tor has no generative output of its own — quality of content is promo-kit's concern (promo-kit §12). promo-tor's correctness is about **invariants**: it must never publish something it should not, and never publish something twice. These are enforced as deterministic tests run on every commit, with channel adapters and the clock faked; no test publishes to a real platform.

- **EV-1 — No publish without approval.** An item without a valid approval is never sent to a channel. *(FR-3, FR-5, D2)*
- **EV-2 — Approved bytes only.** The content sent to a channel hashes to the approved hash. *(D2)*
- **EV-3 — Edits void approval.** Any content change to an approved item returns it to draft. *(FR-3)*
- **EV-4 — Fact changes void approval.** An event-change notification voids approvals of dependent unpublished items. *(FR-6, D4)*
- **EV-5 — Cancellation is final.** After cancellation, no pending item for that event is published. *(FR-6, FR-12)*
- **EV-6 — Idempotent publishing.** Retrying a publish after a timeout or crash produces exactly one post/send. *(FR-5, NFR-2)*
- **EV-7 — Schedule correctness.** Items publish at their scheduled time (time-zone aware), and missed slots honour the grace window. *(FR-4, NFR-2)*
- **EV-8 — Channel constraints.** Content sent to each adapter meets that platform's limits and formats (e.g. JPEG at a public URL for Instagram). *(FR-9, FR-11)*
- **EV-9 — Secrets stay secret.** Channel tokens and provider keys never appear in API responses or logs. *(NFR-3)*
- **EV-10 — No recipient PII.** No recipient personal data is accepted or stored. *(D5, NFR-4)*

---

## 13. Phased delivery

**Phase A — Embedded in the ticket system.** The ticket system is the only client and hosts the UI.

1. Foundation: campaign store, promo-kit client, edit/version/approve (FR-1–FR-3), API auth, event-change intake (FR-6), audit trail (FR-14), host webhooks (FR-13).
2. Scheduler and publish pipeline (FR-4, FR-5, FR-12) with a fake channel.
3. Landing page + poster hosting (FR-8, FR-9).
4. Email (FR-10).
5. X (FR-7, FR-11).
6. Instagram (FR-7, FR-11).

**Phase B — Standalone.** promo-tor's own UI and login, manual/generic event entry, multi-organisation onboarding, and Meta app review for third-party accounts.
