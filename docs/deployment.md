# Promo-tor — Deployment

**Project:** promo-tor
**Date:** 2026-10-03
**Companion to:** `promo-tor-architecture.md` (§13, §15, §18)

This document tells you how to put promo-tor into operation: the processes, the environment
variables, the database, the encryption key and the setup that each external service needs.

---

## 1. What you deploy

promo-tor is one container image that you run as two processes (architecture §1, §18).

| Process | Command | Notes |
|---|---|---|
| **api** | the image's default command (`uvicorn promotor.api.app:create_app --factory --host 0.0.0.0 --port 8000 --no-access-log`) | Serves the public API on port 8000. |
| **worker** | `python -m promotor.worker` | Publishes the due items, sends the host webhooks, refreshes the tokens, collects the metrics and runs the campaign agent. |
| **migration step** | `alembic upgrade head` | Run it one time for each release, before the two processes start. |

- The two processes use the same image and the same environment variables.
- All state is in Postgres. You can stop and start each process at any time (NFR-2).
- One worker is sufficient. A second worker is safe, because the worker locks each item that it
  publishes.
- `GET /healthz` gives `{"status":"ok"}` when the api is in operation. Use it as the health check.

Build the image with `docker build -t promo-tor .`.

The host must keep the worker in operation all the time. A platform that runs a container only
while it handles a request (for example a Vercel container Function) can run the api, but not
the worker. The production host is Fly.io (§9).

---

## 2. Environment variables

Each variable has the prefix `PROMOTOR_`. `.env.example` lists all of them. A variable with no
value is "not set". Architecture §15 gives the full list with the defaults.

**Never put a real value in the repository.** Put the secrets in the secret store of your
platform.

### 2.1 Necessary in production

| Variable | Value |
|---|---|
| `PROMOTOR_ENVIRONMENT` | `production`. This value makes the fake channel unavailable. |
| `PROMOTOR_DATABASE_URL` | The Neon **pooled** URL (§3). |
| `PROMOTOR_DATABASE_URL_DIRECT` | The Neon **direct** URL (§3). Only the migration step uses it. |
| `PROMOTOR_CREDENTIALS_ENCRYPTION_KEYS` | One or more Fernet keys, newest first (§5). |
| `PROMOTOR_PROMOKIT_BASE_URL` | The base URL of promo-kit, for example `https://promokit.example`. |
| `PROMOTOR_PROMOKIT_API_KEY` | The key that promo-kit accepts (`PROMOKIT_API_KEY` in promo-kit). |
| `PROMOTOR_ENABLED_CHANNELS` | The channels that you use. The default is `landing,email,x,instagram`. |

### 2.2 Necessary for each channel

| Channel | Variables | Section |
|---|---|---|
| Landing page and posters | `PROMOTOR_ASSET_STORE_ENDPOINT`, `PROMOTOR_ASSET_STORE_BUCKET`, `PROMOTOR_ASSET_STORE_ACCESS_KEY`, `PROMOTOR_ASSET_STORE_SECRET_KEY`, `PROMOTOR_ASSET_PUBLIC_BASE_URL` | §6.1 |
| Email | None. The Resend key is given through the API. | §6.2 |
| X | `PROMOTOR_X_CLIENT_ID`, `PROMOTOR_X_CLIENT_SECRET`, `PROMOTOR_OAUTH_REDIRECT_BASE_URL` | §6.3 |
| Instagram | `PROMOTOR_INSTAGRAM_APP_ID`, `PROMOTOR_INSTAGRAM_APP_SECRET`, `PROMOTOR_OAUTH_REDIRECT_BASE_URL`, and the asset store variables | §6.4 |

`PROMOTOR_OAUTH_REDIRECT_BASE_URL` is the public address of the api, without a path, for example
`https://promotor.example`.

### 2.3 Campaign agent

The agent is off by default. To set it to on:

| Variable | Value |
|---|---|
| `PROMOTOR_AGENT_ENABLED` | `true` |
| `PROMOTOR_ANTHROPIC_API_KEY` | An Anthropic API key. |
| `PROMOTOR_AGENT_MODEL` | The model ID. The default is `claude-opus-5-5`. Use the eval results to select it (§7). |
| `PROMOTOR_AGENT_INPUT_PRICE_PER_MTOK`, `PROMOTOR_AGENT_OUTPUT_PRICE_PER_MTOK` | The price in USD for each million tokens. If you set the two values, each run records its cost. |

The other agent variables (run interval, review delay, sales milestones, proposal cap, turn limit,
token budget, time limit) have defaults. Change them only if the defaults are not satisfactory.

### 2.4 Optional

| Variable | Default | Use |
|---|---|---|
| `PROMOTOR_WORKER_TICK_SECONDS` | `30` | The time between two passes of the worker. |
| `PROMOTOR_WORKER_METRICS_PORT` | not set | The port on which the worker serves its Prometheus metrics. |
| `PROMOTOR_PUBLISH_GRACE_SECONDS` | `7200` | How late an item can be published after its slot. After this time, the item is `failed` with `missed_slot`. |
| `PROMOTOR_LANDING_EXPIRY_DAYS`, `PROMOTOR_LANDING_EXPIRY_ACTION` | `30`, `replace` | When and how a landing page expires. |

---

## 3. Database: Neon

promo-tor uses Postgres 17 (D10). Neon gives two URLs for one database.

| URL | Host name | Used by | Variable |
|---|---|---|---|
| **Pooled** | has `-pooler` in the host name | the api and the worker | `PROMOTOR_DATABASE_URL` |
| **Direct** | does not have `-pooler` | the migration step | `PROMOTOR_DATABASE_URL_DIRECT` |

1. Make a Neon project and a database.
2. Copy the two connection strings from the Neon console.
3. Change the scheme of each string from `postgresql://` to `postgresql+psycopg://`. Keep
   `?sslmode=require`.

   ```
   PROMOTOR_DATABASE_URL=postgresql+psycopg://<user>:<password>@<endpoint>-pooler.<region>.aws.neon.tech/<database>?sslmode=require
   PROMOTOR_DATABASE_URL_DIRECT=postgresql+psycopg://<user>:<password>@<endpoint>.<region>.aws.neon.tech/<database>?sslmode=require
   ```

Notes:

- The pooled endpoint is PgBouncer in transaction mode. promo-tor does not use prepared
  statements, so it operates correctly through this endpoint.
- Migrations must use the direct URL. If `PROMOTOR_DATABASE_URL_DIRECT` is not set, the migration
  step uses `PROMOTOR_DATABASE_URL`.
- Neon can suspend the compute when the database is idle. The first query after a pause can be
  slow or can fail. The api and the worker try the first connection again (five attempts) before
  they stop.

---

## 4. Migration step

Run the migration step one time for each release, before you start the new api and worker:

```bash
docker run --rm --env-file <your env file> promo-tor alembic upgrade head
```

- The step needs only the database variables.
- The step is safe to run again. If the database is up to date, it does nothing.
- If the step fails, do not start the new processes.

---

## 5. Encryption key

promo-tor encrypts the channel credentials and the webhook secrets with Fernet keys
(`PROMOTOR_CREDENTIALS_ENCRYPTION_KEYS`, NFR-3).

### 5.1 Make the first key

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Set `PROMOTOR_CREDENTIALS_ENCRYPTION_KEYS` to this key for the api and the worker.

**WARNING: If you lose all the keys, promo-tor cannot read the stored credentials. You must then
connect each channel again and make new webhook secrets.**

### 5.2 Rotate the key

The variable holds a list of keys, with a comma between them. promo-tor encrypts with the first
key. It decrypts with each key in the list.

1. Make a new key (§5.1).
2. Put the new key first in the list. Keep the old key after it:
   `PROMOTOR_CREDENTIALS_ENCRYPTION_KEYS=<new key>,<old key>`
3. Start the api and the worker again. New data is now encrypted with the new key. Old data
   stays readable.
4. Replace the data that is encrypted with the old key. There is no command that encrypts the
   stored data again, so do each of these steps:
   - **X:** No action. The worker refreshes the X token at least each two hours and stores it
     with the new key.
   - **Instagram:** Connect the account again (§6.4). The token is refreshed only near the end
     of its 60 days.
   - **Email:** Give the Resend key again with `PUT /v1/connections/email`.
   - **Webhook secrets:** Run `python -m promotor.admin set-webhook --org <organisation id>
     --host-webhook-url <URL>`. This command makes new secrets. Give the new secrets to the host.
5. Remove the old key from the list and start the processes again.

If you remove the old key too early, a connection that is encrypted with it becomes unreadable.
Its items then fail with a clear status until you connect the channel again.

---

## 6. External services

### 6.1 Cloudflare R2 (landing pages and posters)

1. Make an R2 bucket.
2. Give the bucket a public address: a custom domain (recommended) or the `r2.dev` address.
   Instagram downloads the poster from this address, so the address must be public.
3. Make an R2 API token with the permission "Object Read & Write" for this bucket only.
4. Set the variables:

   | Variable | Value |
   |---|---|
   | `PROMOTOR_ASSET_STORE_ENDPOINT` | `https://<account id>.r2.cloudflarestorage.com` |
   | `PROMOTOR_ASSET_STORE_BUCKET` | the bucket name |
   | `PROMOTOR_ASSET_STORE_ACCESS_KEY` | the access key ID of the token |
   | `PROMOTOR_ASSET_STORE_SECRET_KEY` | the secret access key of the token |
   | `PROMOTOR_ASSET_PUBLIC_BASE_URL` | the public address of the bucket, for example `https://promo.example` |

Notes:

- A landing page is at `<public base URL>/events/<slug>-<short id>/index.html`.
- A different S3-compatible store also operates: set its endpoint and keys.
- If a variable is missing, promo-tor starts, but each landing item fails with `channel_error`.

### 6.2 Resend (email)

1. In Resend, verify the domain that the centre sends from.
2. Make an API key with full access. A key that can only send emails cannot make a broadcast.
3. The host keeps its mailing list in a Resend segment. promo-tor needs only the segment ID.
   The host sends this ID as `email_list_id` when it makes a campaign (D5).
4. Connect the organisation through the API:

   ```bash
   curl -X PUT https://promotor.example/v1/connections/email \
     -H "Authorization: Bearer <promo-tor API key>" -H "X-Actor: <staff reference>" \
     -H "Content-Type: application/json" \
     -d '{"api_key": "<Resend API key>", "from_address": "The Centre <news@centre.example>"}'
   ```

Notes:

- promo-tor stores the key encrypted and never returns it.
- promo-tor does not call Resend when you connect. A key that Resend refuses is found at the
  first send: the item fails with `connection_expired`.
- promo-tor replaces promo-kit's `{{unsubscribe}}` placeholder with Resend's unsubscribe tag.

### 6.3 X

1. In the X developer console, make an app with OAuth 2.0 set to on. Set the app type to a
   confidential client (web app).
2. Add this callback URL: `<PROMOTOR_OAUTH_REDIRECT_BASE_URL>/v1/connections/x/oauth/callback`
3. Set `PROMOTOR_X_CLIENT_ID` and `PROMOTOR_X_CLIENT_SECRET` from the app's OAuth 2.0 keys.
4. Buy API credit. X charges for each request (architecture §19 item 29). When the credit is
   used up, the X items fail with `channel_error`.
5. Connect the organisation:
   1. Call `POST /v1/connections/x/oauth/start`. The response has an `authorization_url`.
   2. Open the URL in a browser, as the centre's X account, and give access.
   3. X sends the browser back to the callback URL. The connection is then `connected`.

promo-tor asks for the scopes `tweet.read`, `tweet.write`, `users.read` and `offline.access`.
The worker refreshes the token automatically.

### 6.4 Meta (Instagram)

1. The centre's Instagram account must be a Business or Creator account.
2. In the Meta developer console, make an app and add the product "Instagram" with "API setup
   with Instagram login".
3. Give the centre's Instagram account a role on the app (for example, Instagram Tester).
   With this role, the app does not need Meta's app review (architecture §19 item 33).
4. Add this redirect URL:
   `<PROMOTOR_OAUTH_REDIRECT_BASE_URL>/v1/connections/instagram/oauth/callback`
5. Set `PROMOTOR_INSTAGRAM_APP_ID` and `PROMOTOR_INSTAGRAM_APP_SECRET` from the Instagram app
   settings. These are not the IDs of the Meta app.
6. Set the asset store variables (§6.1). Instagram downloads the poster from its public URL.
7. Connect the organisation in the same way as for X, with `instagram` in the path:
   `POST /v1/connections/instagram/oauth/start`.

promo-tor asks for the scopes `instagram_business_basic`, `instagram_business_content_publish`
and `instagram_business_manage_insights`. The token is valid for 60 days. The worker refreshes it
near the end of that time. If the worker is stopped through that time, connect the account again.

---

## 7. Organisations, API keys and webhooks

Phase A has no self-service onboarding. Use the admin command, with the same environment
variables as the api:

```bash
python -m promotor.admin create-org --name "The Centre" --host-webhook-url https://host.example/promotor/webhooks
```

The command prints these values **one time**. Store them immediately.

| Value | Use |
|---|---|
| `api_key` | The host sends it as `Authorization: Bearer <key>` on each call. |
| `inbound_webhook_secret` | The host signs its event and sales webhooks with it. |
| `host_webhook_secret` | promo-tor signs its notifications to the host with it. |

- `python -m promotor.admin issue-key --org <organisation id>` makes one more API key.
- `python -m promotor.admin set-webhook --org <organisation id> --host-webhook-url <URL>` makes
  new webhook secrets and sets the URL.
- The signature format is in architecture §8.

Before you set the agent to on, run the agent evals and select the model from the results:

```bash
EVAL_MODELS=claude-opus-5-5,claude-sonnet-5-5 make test-eval
```

---

## 8. Run it locally

`docker compose up -d` starts Postgres, the migration step, the api and the worker.

- Without `PROMOTOR_ENABLED_CHANNELS`, each item goes to the recording fake channel. Nothing is
  published.
- The api and the worker read `.env` if the file is there. Copy `.env.example` and set at least
  `PROMOTOR_CREDENTIALS_ENCRYPTION_KEYS` and `PROMOTOR_PROMOKIT_API_KEY`.
- promo-kit is not part of the stack. By default the stack looks for it on your machine at port
  8001. To use a different address, set `PROMOTOR_PROMOKIT_BASE_URL`.

```bash
docker compose up -d
curl -s localhost:8000/healthz                    # {"status":"ok"}
docker compose exec api python -m promotor.admin create-org --name "Local centre"
```

Then, with the API key that the command printed:

1. `POST /v1/campaigns` with an event. The response lists the items.
2. `POST /v1/items/<id>/approve` with the item's `content_hash` and `facts_version`.
3. After the next pass of the worker, `GET /v1/items/<id>` shows `"status": "published"`.

### Checks before go-live

Do these checks one time with the real services. No automated test does them (the tests must not
publish to a real platform).

1. Connect each channel (§6) and read `GET /v1/connections`: each one is `connected`.
2. Publish one landing page and open its public URL.
3. Send one email to a Resend segment that contains only staff.
4. Publish one post to X and one post to Instagram, then delete them on the platform.
5. Send a signed `cancelled` webhook for a test event and make sure that its pending items are
   `cancelled`.

---

## 9. Host: Fly.io

The production host is Fly.io. `fly.toml` in the repository root is the configuration. It maps
§1 to Fly as follows:

| §1 | `fly.toml` |
|---|---|
| The image | `[build]`: Fly builds the `Dockerfile`. |
| **api** | The `api` process group. `[http_service]` sends the public HTTPS traffic to port 8000 and uses `GET /healthz` as the health check. Fly does not stop it when it is idle. |
| **worker** | The `worker` process group. It has no service, so it gets no traffic and Fly does not stop it. `[[restart]]` makes Fly start it again each time its process stops. |
| **migration step** | `[deploy] release_command`. Fly runs it in a temporary Machine before each release. If it fails, the release stops and the old Machines stay in operation. |

`fly.toml` sets `PROMOTOR_ENVIRONMENT=production`. All other variables are secrets.

### 9.1 Create the app (one time)

```bash
fly auth login
fly apps create promo-tor
```

- An app name is unique across Fly. If `promo-tor` is not available, use a different name and
  put it in `app` in `fly.toml`.
- The public address is `https://<app name>.fly.dev`.
- Set `primary_region` in `fly.toml` to the Fly region nearest the Neon database (§3).

### 9.2 Set the secrets

Set the variables of §2.1, of §2.2 for each channel that you use, and of §2.3 if the agent is on.
`--stage` stores a value and does not start a release.

```bash
fly secrets set --stage \
  PROMOTOR_DATABASE_URL='<pooled URL>' \
  PROMOTOR_DATABASE_URL_DIRECT='<direct URL>' \
  PROMOTOR_CREDENTIALS_ENCRYPTION_KEYS='<key>' \
  PROMOTOR_PROMOKIT_BASE_URL='<promo-kit address>' \
  PROMOTOR_PROMOKIT_API_KEY='<key>' \
  PROMOTOR_OAUTH_REDIRECT_BASE_URL='https://<app name>.fly.dev'
```

- The migration step and the two process groups get the same secrets.
- Fly does not show the value of a secret after you set it. Keep the encryption key in your own
  secret store too (§5).
- Do not put a secret in the `[env]` section of `fly.toml`.

### 9.3 Release

```bash
fly deploy --ha=false
fly scale count api=1 worker=1    # only if `fly status` shows a different number
fly status
curl -s https://<app name>.fly.dev/healthz        # {"status":"ok"}
```

- `--ha=false` starts one Machine for each process group. Without it, Fly makes two api
  Machines and a standby worker Machine. One worker is sufficient; a second worker is safe (§1).
- Each release runs the migration step first (§4). You do not run it by hand.
- Releases are manual. No CI job runs `fly deploy`.

### 9.4 Operate

```bash
fly ssh console -g api -C "python -m promotor.admin create-org --name 'My centre'"   # §7
fly logs
fly secrets set PROMOTOR_CREDENTIALS_ENCRYPTION_KEYS='<new key>,<old key>'           # §5
```

- A `fly secrets set` without `--stage` starts the Machines again with the new value. This is
  safe: all state is in Postgres (§1).
- After the first release, do the checks before go-live (§8).
