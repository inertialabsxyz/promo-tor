# Recorded X responses

The responses the X adapter (`src/promotor/channels/x.py`) and the X OAuth provider
(`src/promotor/connections/oauth.py`) rely on. No test calls X: `tests/fakes/x.py` serves these
through `httpx.MockTransport`.

The shapes come from X's documentation (docs.x.com) as it stood on **2026-10-03**.

| File | Source |
|---|---|
| `token.json` | `POST /2/oauth2/token` — fundamentals/authentication/oauth-2-0/user-access-token |
| `me.json` | `GET /2/users/me` — x-api/users/get-my-user |
| `create_post.json` | `POST /2/tweets` (`201`) — x-api/posts/create-post |
| `user_posts.json`, `user_posts_empty.json` | `GET /2/users/{id}/tweets` — x-api/users/get-posts |
| `get_post.json` | `GET /2/tweets/{id}?tweet.fields=public_metrics` — x-api/fundamentals/metrics |
| `errors.json` | x-api/fundamentals/response-codes-and-errors and x-api/fundamentals/rate-limits |

In `errors.json`, the `status` member is the HTTP status the fake answers with. X's problem
documents carry it too; the OAuth errors and the legacy rate-limit body do not, and the fake
removes it from those.

Notes on what the documentation does and does not say:

- **The token response** has no example on the page. The members here (`token_type`,
  `expires_in`, `access_token`, `scope`, `refresh_token`) are the ones X's token endpoint
  returns; `expires_in` is 7200 because the page states that an access token is valid for two
  hours. The page does not say that a refresh returns a new refresh token and ends the old one;
  X does this, so the provider stores whatever refresh token a refresh returns.
- **Problem documents.** The errors page gives `type`, `title` and `detail`, and the list of
  problem types (`usage-capped`, `client-forbidden`, `resource-not-found` and others). The
  `401`, `403` duplicate-content, `429` and `503` bodies here have the shape X returns; the page
  does not show them as examples. The adapter reads the HTTP status first, then `title`, `detail`
  and `type`, and works with the status alone if the body is not a problem document.
- **Two rate-limit bodies.** The rate-limits page shows the legacy body
  (`{"errors": [{"code": 88, …}]}`); the v2 endpoints return a problem document. Both are `429`,
  and the adapter treats every `429` as a rate limit unless its `type` is `usage-capped`.
- **Duplicate content.** X refuses a post whose text the account posted a short time ago with
  `403` and the detail "You are not allowed to create a Tweet with duplicate content." The
  create-post page does not list it. The adapter matches on `duplicate content` in the detail.
- **Stored text.** X returns a post's text with each URL replaced by a `t.co` link (the original
  is in `entities.urls[].expanded_url`) and with `&`, `<` and `>` as HTML entities.
  `user_posts.json` shows both.
- **Metric names.** The metrics page names `retweet_count`; the get-posts page names
  `repost_count` in the same place. The adapter accepts each of them.
- **A deleted post** is a `200` with an `errors` array and no `data` (`post_not_found`).
