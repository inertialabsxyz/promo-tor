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

**Specified — no code yet.** The spec is
[`docs/promo-tor-requirements.md`](docs/promo-tor-requirements.md) (open decisions in §10, delivery
plan in §13) and [`docs/promo-tor-architecture.md`](docs/promo-tor-architecture.md). The phased
build briefs are in [`prompts/`](prompts/README.md).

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
