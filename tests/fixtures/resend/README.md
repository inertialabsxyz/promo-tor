# Recorded Resend responses

The responses the email adapter (`src/promotor/channels/email.py`) relies on, copied from
Resend's API reference as it stood on **2026-10-02**. No test calls Resend: `tests/fakes/resend.py`
serves these through `httpx.MockTransport`.

| File | Source |
|---|---|
| `create_broadcast.json` | `POST /broadcasts` — resend.com/docs/api-reference/broadcasts/create-broadcast |
| `send_broadcast.json` | `POST /broadcasts/{id}/send` — …/broadcasts/send-broadcast |
| `get_broadcast.json` | `GET /broadcasts/{id}` — …/broadcasts/get-broadcast |
| `get_metrics.json` | `GET /emails/metrics` — …/emails/get-metrics |
| `errors.json` | every entry of resend.com/docs/api-reference/errors the adapter can meet |

Notes on what the documentation does and does not say:

- **Audiences are now segments.** `POST /broadcasts` takes `segment_id`; `GET /broadcasts/{id}`
  still returns `audience_id` beside `segment_id`, with the same value.
- **Broadcast statuses** (`draft`, `scheduled`, `queued`, `sent`, `canceled`) are listed at
  resend.com/docs/dashboard/broadcasts/manage-broadcasts.
- **No idempotency key for broadcasts**: `Idempotency-Key` is supported on `POST /emails` and
  `POST /emails/batch` only.
- **The error envelope** (`statusCode`, `name`, `message`) is not shown on the errors page, which
  gives only each error's status, name and message. The envelope here is the one Resend's API
  returns; the adapter reads `name` and `message` and falls back to the HTTP status alone.
- **The `name` of a broadcast has a limit of 70 characters.** The create-broadcast page gives no
  limit. Resend answered a longer name with `422 validation_error`: "Field `name` has a maximum
  of 70 items." (issue #47, 2026-10-07). No fixture records this answer.
- **A missing `User-Agent`** is answered `403` with error code `1010` and a non-JSON body.
