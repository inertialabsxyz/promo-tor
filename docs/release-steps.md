# Promo-tor — Manual release steps

Some changes need a step that `fly deploy` does not do: a secret to set, an order of release, a
setting on a platform, or a change in a different repository. This file records each such step
until it is done. `deployment.md` tells you **how** to do a step; this file tells you **which**
steps a release needs.

## Rules

- **Before each release** of the api or the console (`deployment.md` §9.3, §10.4), read
  "Pending". Do each step of each change that the release includes, in the given order.
- **A PR that needs a manual step adds its entry here, in the same PR.** The PR body gives a link
  to the entry. A manual step is, for example: a new or changed environment variable or secret;
  a release order (the api before the console); a migration that needs more than the release
  command; a setting in the X, Meta, Resend, Cloudflare, Neon or Fly console; a change that a
  different repository (promo-kit, the ticket system) must make.
- **After the step is done**, tick its box. When all the steps of an entry are done, move the
  entry to "Done" and write the date and who did it.
- Write no secret value in this file. Give the name of the variable and where its value comes
  from.

Each entry has this form:

```markdown
### #<PR> — <title of the PR> (merged <YYYY-MM-DD>)

Why: <one sentence>.

- [ ] **<who>:** <the step>. <command, or the section of deployment.md>
```

`<who>` is the operator (the person who releases promo-tor) or the name of a different
repository.

---

## Pending

### #71 — Send the browser back to the host after OAuth (merged 2026-10-14)

Why: after the consent of X or Instagram, the api sends the browser back only to a permitted
origin (inertialabsxyz/promo-tor#61, `deployment.md` §6.5). The new console always sends its
connections page as `return_url`. If the api does not permit the console's origin, the start call
fails with `400` `oauth_return_url_not_allowed`, and X and Instagram cannot be connected from the
console.

- [ ] **Operator:** set the permitted origins on the api. Use the public address of the console
  app. If the origin of the ticket system is known now, add it with a comma; if not, do the
  fifth step later (`deployment.md` §6.5, §10.4):
  `fly secrets set --stage -a promo-tor PROMOTOR_OAUTH_RETURN_ORIGINS='https://promo-tor-console.fly.dev'`
- [ ] **Operator:** release the api first. The release command applies migration `0002`
  (`oauth_states.return_url`). `fly deploy --ha=false` (`deployment.md` §9.3)
- [ ] **Operator:** then release the console. `fly.console.toml` now sets
  `PROMOTOR_CONSOLE_PUBLIC_BASE_URL`; if the console app has a different name, change it there
  first. `fly deploy -c fly.console.toml --ha=false` (`deployment.md` §10.4)
- [ ] **Operator:** connect X and Instagram from the console once. Make sure that the browser
  comes back to "Connections" and that the page shows the account and the expiry date.
- [ ] **Operator:** when the origin of the ticket system is known, add it to
  `PROMOTOR_OAUTH_RETURN_ORIGINS`, after the console's origin and a comma. Do this before the
  ticket system releases the next step: without it, each start call of the ticket system fails
  with `400` `oauth_return_url_not_allowed`. Without `--stage`, the command starts the api
  Machines again (`deployment.md` §9.4):
  `fly secrets set -a promo-tor PROMOTOR_OAUTH_RETURN_ORIGINS='https://promo-tor-console.fly.dev,<origin of the ticket system>'`
- [ ] **efimera-ticket (#133):** send the connections page as `return_url` in the start call,
  and show the result codes with the messages of `deployment.md` §6.5.

---

## Done

None yet.
