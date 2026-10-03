# Recorded Instagram responses

The responses the Instagram adapter (`src/promotor/channels/instagram.py`) and the Instagram OAuth
provider (`src/promotor/connections/oauth.py`) rely on. No test calls Instagram:
`tests/fakes/instagram.py` serves these through `httpx.MockTransport`.

The shapes come from Meta's documentation of the Instagram API with Instagram Login
(developers.facebook.com/docs/instagram-platform) as it stood on **2026-10-03**.

| File | Source |
|---|---|
| `short_lived_token.json` | `POST https://api.instagram.com/oauth/access_token` — instagram-api-with-instagram-login/business-login |
| `long_lived_token.json` | `GET /access_token` and `GET /refresh_access_token` — business-login |
| `me.json` | `GET /me?fields=user_id,username,account_type` — instagram-api-with-instagram-login/get-started |
| `create_container.json` | `POST /<IG_ID>/media` — content-publishing |
| `container_status.json` | `GET /<CONTAINER_ID>?fields=status_code,status` — content-publishing |
| `media_publish.json` | `POST /<IG_ID>/media_publish` — content-publishing |
| `content_publishing_limit.json` | `GET /<IG_ID>/content_publishing_limit` — reference/ig-user/content_publishing_limit |
| `media.json` | `GET /<MEDIA_ID>?fields=permalink` — reference/ig-media |
| `user_media.json` | `GET /<IG_ID>/media?fields=id,caption,permalink,timestamp` — reference/ig-user/media |
| `insights.json` | `GET /<MEDIA_ID>/insights` — reference/instagram-media/insights |
| `errors.json` | reference/error-codes and the Graph API error-handling guide |

In `errors.json`, the `status` member is the HTTP status the fake answers with. It is not part
of Instagram's body, and the fake removes it.

Notes on what the documentation does and does not say:

- **Two answer shapes.** The documentation shows the short-lived token and the `/me` answer
  inside a one-element `data` list. The API also gives them without the list. The provider
  reads both; the fixtures have the documented shape.
- **The publishing limit.** The content-publishing guide says 100 posts in 24 hours; the
  `content_publishing_limit` reference says 50. The adapter does not hold a number: it compares
  `quota_usage` with the `quota_total` that the API returns.
- **Container to post.** No documented call gives the media ID of a published container. If
  the answer to `media_publish` is lost, the adapter finds the post in the account's media list
  by its caption and its time.
- **Error bodies.** The error-codes page gives the code, the subcode and the message of each
  publishing error. The HTTP statuses here are the ones the Graph API uses (`400` for most
  errors). The adapter reads the code and the subcode first, then the status.
- **A deleted object** is code `100` with subcode `33` (`no_such_object`).
- **Refresh.** A long-lived token can be refreshed only when it is at least 24 hours old and
  not expired. The documentation does not show the refusal of a token that is too new, so the
  fake does not model it. promo-tor refreshes a token only near the end of its 60 days.
- **Insights that are not ready** are an empty `data` list, not zeros.
