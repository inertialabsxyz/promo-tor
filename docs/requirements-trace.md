# Promo-tor — Requirements trace

**Project:** promo-tor
**Date:** 2026-10-06
**Scope:** Phase A and Phase B.1 (requirements §13). Phases A.1 to A.8 are built. Phase B.1, the
test console (FR-20, FR-21, FR-22, NFR-9, EV-15, EV-16), is built too: B.1a to B.1d.

This document connects each requirement in `promo-tor-requirements.md` to the code that implements
it and to the tests that prove it. There is one row for each functional requirement (FR-1 to
FR-22), each non-functional requirement (NFR-1 to NFR-9) and each invariant (EV-1 to EV-16).

- Module paths are relative to `src/promotor/`.
- Test paths are relative to `tests/`. A name after `::` is one test in that module. A module
  without a name means that the full module is about the requirement.
- `make check` runs all the tests in this document. No test in this document calls a real
  platform or a real model.
- `integration/test_end_to_end.py` runs complete campaigns through the public API with the four
  real channel adapters. Its six scenarios are named in the rows that they prove.
- `console/test_console_end_to_end.py` runs complete campaigns through the console only, on the
  recording fake channel. It makes no direct call to the API. Its four scenarios are named in the
  rows that they prove.

## Functional requirements

| ID | Requirement | Implemented in | Proven by |
|---|---|---|---|
| FR-1 | Create a campaign | `campaigns/service.py` (`create_campaign`), `promokit/client.py`, `api/routes/campaigns.py` | `integration/test_campaigns_api.py` (`test_create_campaign_stores_the_promo_kit_as_draft_items`, `test_per_asset_errors_are_preserved_and_the_campaign_is_still_created`); `unit/test_promokit_client.py` |
| FR-2 | Edit and regenerate | `campaigns/service.py` (`edit_content`, `regenerate`), `api/routes/items.py`, `api/routes/campaigns.py` | `integration/test_items_api.py::test_edit_creates_a_new_version_and_keeps_the_old_one`; `integration/test_regenerate_api.py` |
| FR-3 | Approve | `approvals/service.py`, `hashing.py`, `api/routes/items.py` | `integration/test_approvals_api.py`; `unit/test_hashing.py`; `invariants/test_ev03_edits_void_approval.py` |
| FR-4 | Schedule | `scheduler/offsets.py`, `scheduler/service.py`, `api/routes/schedule.py`, `approvals/service.py` (a slot that has passed, §6) | `unit/test_offsets.py`; `integration/test_schedule_api.py`; `invariants/test_ev07_schedule_correctness.py`; `integration/test_end_to_end.py::test_one_approval_session_and_every_asset_goes_out_at_its_time` |
| FR-5 | Publish | `publisher/pipeline.py`, `campaigns/lifecycle.py` | `integration/test_publish_pipeline.py`; `unit/test_lifecycle.py`; `invariants/test_ev01_no_publish_without_approval.py`; `invariants/test_ev06_idempotent_publishing.py` |
| FR-6 | Event changes | `events/service.py`, `api/routes/events.py`, `hosting/expiry.py` (`replace_with_cancelled`) | `integration/test_events_api.py`; `invariants/test_ev04_fact_changes_void_approval.py`; `invariants/test_ev05_cancellation_is_final.py`; `integration/test_end_to_end.py` (the date change, cancellation and sell-out scenarios) |
| FR-7 | Connect channels; after the consent, back to the host with the result (#61) | `connections/service.py`, `connections/crypto.py`, `connections/oauth.py`, `connections/result_page.py`, `origins.py`, `api/routes/connections.py` | `integration/test_connections_api.py`; `integration/test_x_oauth.py`; `integration/test_instagram_oauth.py`; `integration/test_oauth_return.py`; `unit/test_oauth_return_parts.py`; `console/test_connection_pages.py`; `unit/test_connection_crypto.py`; `integration/test_end_to_end.py::test_an_expired_connection_fails_only_its_own_channels_items`; `integration/test_x_publishing.py::test_a_token_x_refuses_before_its_time_is_refreshed_and_the_post_goes_out` (#63) |
| FR-8 | Landing page hosting | `hosting/landing.py` (the templates, `facts_of`), `hosting/store.py`, `hosting/expiry.py`, `channels/landing.py`, `campaigns/service.py` (`landing_content`, `derive_for_changed_facts`) | `unit/test_landing_render.py` (template version 1 and version 2); `integration/test_landing_publishing.py`; `integration/test_landing_expiry.py`; `unit/test_asset_store.py`; `invariants/test_ev08_landing.py::test_the_page_shows_the_facts_and_the_ticket_link_that_were_approved`; `invariants/test_ev04_fact_changes_void_approval.py::test_a_landing_page_gets_the_new_facts_as_a_derived_version`; `integration/test_regenerate_api.py` (the template version of older content) |
| FR-9 | Poster hosting | `hosting/poster.py`, `hosting/store.py` | `unit/test_poster_jpeg.py`; `integration/test_poster_hosting.py` |
| FR-10 | Email | `channels/email.py` | `integration/test_email_publishing.py`; `unit/test_email_adapter.py`; `invariants/test_ev06_email.py` |
| FR-11 | Social publishing | `channels/x.py`, `channels/instagram.py` | `integration/test_x_publishing.py`; `integration/test_instagram_publishing.py`; `unit/test_x_adapter.py`; `unit/test_instagram_adapter.py`; `invariants/test_ev08_x.py`; `invariants/test_ev08_instagram.py` |
| FR-12 | Kill switch | `scheduler/service.py` (`cancel_pending_for_event`, `cancel_pending_for_organisation`), `api/routes/schedule.py` | `integration/test_schedule_api.py` (`test_the_event_kill_switch_cancels_every_pending_item_of_that_event_only`, `test_the_organisation_kill_switch_cancels_every_pending_item_of_the_organisation`); `invariants/test_ev05_cancellation_is_final.py` |
| FR-13 | Host notifications | `webhooks/outbound.py`, `auth.py` (signing) | `integration/test_webhooks_outbound.py`; `integration/test_worker_delivery.py`; `integration/test_events_api.py::test_a_changed_fact_tells_the_host_which_items_need_reapproval`; `integration/test_agent_flow.py::test_a_sales_milestone_becomes_a_proposal_and_an_accepted_proposal_is_published` (`proposal.created`); `invariants/test_ev13_stale_proposals_expire.py` (`proposal.expired`); `integration/test_x_oauth.py::test_a_refused_refresh_expires_the_connection_and_the_next_due_item_fails` (`connection.unusable`) |
| FR-14 | Audit trail | `audit/service.py`, `api/routes/audit.py` | `integration/test_audit_api.py`; `integration/test_audit_service.py`; `integration/test_agent_flow.py::test_a_run_that_raises_no_proposal_is_ok_and_is_recorded` |
| FR-15 | Metrics intake | `metrics/service.py`, `api/routes/sales.py`, `fetch_metrics` in `channels/x.py`, `channels/instagram.py` and `channels/email.py` | `invariants/test_ev10_metrics.py`; `integration/test_agent_flow.py` (`test_a_sales_report_is_stored_and_a_crossed_milestone_queues_one_run`, `test_metrics_are_collected_once_per_refresh_inside_the_window`); `integration/test_metrics_collection.py` (a failed collection is held and logged once, #63) |
| FR-16 | Agent triggers | `agent/triggers.py`, `agent/runner.py`, `agent/tools.py`, `agent/prompt.py` | `integration/test_agent_flow.py` (the trigger tests and `test_a_run_that_raises_no_proposal_is_ok_and_is_recorded`); `integration/test_agent_disabled.py`; `unit/test_agent_prompt.py` |
| FR-17 | Proposals | `proposals/service.py` (`create`, `expire_stale`), `api/routes/proposals.py` | `integration/test_proposals_api.py`; `invariants/test_ev13_stale_proposals_expire.py`; `invariants/test_ev11_agent_only_proposes.py` (`test_a_published_item_is_never_a_target`, `test_the_open_proposal_cap_holds`) |
| FR-18 | Proposal review | `proposals/service.py` (`accept`, `reject`), `api/routes/proposals.py` | `invariants/test_ev12_acceptance_is_approval.py`; `integration/test_proposals_api.py::test_a_rejection_records_who_and_why_and_changes_nothing_else`; `integration/test_agent_flow.py::test_a_rejection_reason_is_in_the_next_runs_tool_results_and_prompt` |
| FR-19 | Sold-out replacement | `events/service.py` (the pause and the trigger), `agent/prompt.py`, `proposals/service.py` (`accept`) | `integration/test_agent_flow.py::test_accepting_the_sold_out_replacement_cancels_the_paused_last_call`; `integration/test_end_to_end.py::test_a_sell_out_pauses_what_is_pending_and_the_accepted_replacement_goes_out` |
| FR-20 | Test console | `console/app.py`, `console/client.py`, `console/urls.py`, `console/pages/campaigns.py`, `console/pages/connections.py`, `console/pages/proposals.py`, `console/actions.py` (the actions that a status permits), `console/display.py` (the words and the dates), `console/templates/`, `console/static/` | `console/test_campaign_pages.py`; `console/test_campaign_tabs.py`; `unit/test_console_actions.py`; `unit/test_console_display.py`; `unit/test_console_tokens.py`; `console/test_connection_pages.py`; `console/test_proposal_pages.py`; `console/test_console_links.py`; `console/test_console_end_to_end.py` (`test_an_event_typed_in_the_form_is_approved_and_each_item_is_published`, `test_a_sell_out_raises_a_proposal_and_the_accepted_replacement_is_published`, `test_the_kill_switch_stops_each_pending_item_and_nothing_is_published_after_it`); `invariants/test_ev15_console_campaigns.py`; `invariants/test_ev15_console_channels.py` |
| FR-21 | Tester login | `console/auth.py`, `console/app.py` (the session guard and the form token check), `console/settings.py` | `unit/test_console_auth.py`; `unit/test_console_settings.py`; `console/test_app.py` (the login, logout and session tests); `invariants/test_ev16_console_login.py` |
| FR-22 | Host stand-in | `console/pages/standin.py`, `console/client.py` (`send_event_change`, `send_sales`), `signing.py` | `console/test_standin_pages.py`; `unit/test_signing.py`; `invariants/test_ev15_console_channels.py` (`test_the_stand_in_forms_send_signed_calls_that_the_api_accepts`, `test_a_stand_in_call_without_a_valid_signature_is_refused_by_the_api`); `console/test_console_end_to_end.py::test_a_date_change_needs_each_pending_item_approved_again_before_it_is_published` |

## Non-functional requirements

| ID | Requirement | Implemented in | Proven by |
|---|---|---|---|
| NFR-1 | Decoupled / API-first | `api/` (the complete product is the HTTP API), `schemas/`, `auth.py` | `integration/test_api_contract.py::test_the_openapi_document_lists_exactly_the_architecture_paths`; `integration/test_end_to_end.py` (complete campaigns through the API only) |
| NFR-2 | Reliable scheduling | `publisher/pipeline.py` (claim, grace window, recovery), `worker.py`, `db/session.py` (`wait_for_database`) | `invariants/test_ev06_idempotent_publishing.py`; `invariants/test_ev07_schedule_correctness.py`; `integration/test_end_to_end.py::test_a_worker_restart_between_ticks_loses_nothing_and_duplicates_nothing`; `unit/test_db_session.py` |
| NFR-3 | Security | `auth.py`, `connections/crypto.py`, `observability.py` (redaction), `api/deps.py` | `unit/test_auth.py`; `integration/test_auth_api.py`; `unit/test_connection_crypto.py`; `integration/test_events_api.py::test_a_change_without_a_valid_signature_is_a_401_and_changes_nothing`; `invariants/test_ev09_secrets.py` |
| NFR-4 | Data minimisation | `db/models.py` (no recipient column), `schemas/` (strict request models) | `invariants/test_ev10_no_recipient_pii.py`; `invariants/test_ev10_email.py`; `invariants/test_ev10_metrics.py` |
| NFR-5 | Observability | `observability.py`, `api/routes/health.py` (`GET /metrics`), `worker.py` (`start_metrics_server`) | `unit/test_observability.py::test_metrics_cover_what_nfr5_names`; `integration/test_publish_pipeline.py::test_publish_latency_is_measured_against_the_scheduled_time`; `unit/test_worker.py` |
| NFR-6 | Configurable | `config.py`, `channels/registry.py` | `unit/test_config.py`; `unit/test_channels.py`; `integration/test_campaigns_api.py::test_only_enabled_channels_get_items` |
| NFR-7 | Portability | `Dockerfile`, `docker-compose.yml`, `fly.toml`, `fly.console.toml`, `Makefile` | `unit/test_packaging.py` (the image, the Compose file, `fly.toml` and `fly.console.toml`); `unit/test_console_packaging.py`; a local `docker compose up` run in Phase A.8 and, with the console, in Phase B.1d (see `deployment.md` §8) |
| NFR-8 | Bounded agent | `agent/runner.py` (turn, token and time limits), `agent/tools.py` (the allow-list), `worker.py` (background task) | `invariants/test_ev14_agent_failure_isolated.py`; `invariants/test_ev11_agent_only_proposes.py::test_the_tool_surface_is_the_allow_list` |
| NFR-9 | The console is only a client | `console/` (it imports only itself, `signing.py` and `schemas/`), `console/client.py` (the one module that calls the API), `console/settings.py`, `console/logging.py` (secrets masked) | `invariants/test_ev15_console_is_a_client.py`; `invariants/test_ev09_console.py`; `unit/test_console_logging.py`; `unit/test_packaging.py` (`test_the_console_service_gets_only_the_console_settings`, `test_fly_runs_the_console_as_a_second_app_with_no_release_command_and_no_secret`) |

## Invariants

| ID | Invariant | Enforced in | Proven by |
|---|---|---|---|
| EV-1 | No publish without approval | `publisher/pipeline.py` (the gate), `approvals/service.py` (`is_valid`) | `invariants/test_ev01_no_publish_without_approval.py` |
| EV-2 | Approved bytes only | `publisher/pipeline.py` (hash check before the send), `hashing.py` | `invariants/test_ev02_approved_bytes_only.py` |
| EV-3 | Edits void approval | `campaigns/service.py`, `approvals/service.py` (`void_for_item`) | `invariants/test_ev03_edits_void_approval.py` |
| EV-4 | Fact changes void approval | `events/service.py`, `publisher/pipeline.py` (the facts in the checkpoint) | `invariants/test_ev04_fact_changes_void_approval.py`; `invariants/test_ev04_fact_change_mid_publish.py` |
| EV-5 | Cancellation is final | `events/service.py`, `scheduler/service.py` (the kill switch), `publisher/pipeline.py` (the gate) | `invariants/test_ev05_cancellation_is_final.py` |
| EV-6 | Idempotent publishing | `publisher/pipeline.py` (`recover_stuck`, reconcile before each retry), `reconcile` in each adapter | `invariants/test_ev06_idempotent_publishing.py`; `invariants/test_ev06_email.py`; `invariants/test_ev06_x.py`; `invariants/test_ev06_instagram.py` |
| EV-7 | Schedule correctness | `scheduler/offsets.py`, `publisher/pipeline.py` (the grace window) | `invariants/test_ev07_schedule_correctness.py` |
| EV-8 | Channel constraints | `validate` in `channels/landing.py`, `channels/email.py`, `channels/x.py` and `channels/instagram.py` | `invariants/test_ev08_landing.py`; `invariants/test_ev08_email.py`; `invariants/test_ev08_x.py`; `invariants/test_ev08_instagram.py` |
| EV-9 | Secrets stay secret | `observability.py` (redaction), `schemas/connections.py` (no credential field), `connections/service.py`, `console/logging.py` (the console's secrets masked), `console/settings.py` | `invariants/test_ev09_secrets.py`; `invariants/test_ev09_email.py`; `invariants/test_ev09_x.py`; `invariants/test_ev09_instagram.py`; `invariants/test_ev09_agent.py`; `invariants/test_ev09_console.py` |
| EV-10 | No recipient PII | `schemas/` (unknown fields refused), `metrics/service.py` (`aggregate_integers`), `db/models.py` | `invariants/test_ev10_no_recipient_pii.py`; `invariants/test_ev10_email.py`; `invariants/test_ev10_metrics.py` |
| EV-11 | Agent only proposes | `agent/tools.py` (the dispatcher), the import rules of architecture §3.2 | `invariants/test_ev11_agent_only_proposes.py` |
| EV-12 | Acceptance is approval | `proposals/service.py` (`accept`), `approvals/service.py` | `invariants/test_ev12_acceptance_is_approval.py` |
| EV-13 | Stale proposals expire | `proposals/service.py` (the freshness check, `expire_stale`) | `invariants/test_ev13_stale_proposals_expire.py` |
| EV-14 | Agent failure is isolated | `worker.py` (background task with a time limit), `agent/runner.py`, `publisher/pipeline.py` (the trigger in a savepoint) | `invariants/test_ev14_agent_failure_isolated.py` |
| EV-15 | The console is only a client | the import rule of architecture §3.2 for `console/`, `console/client.py` (one method for each call of architecture §20.3 and §20.4) | `invariants/test_ev15_console_is_a_client.py`; `invariants/test_ev15_console_campaigns.py`; `invariants/test_ev15_console_channels.py` |
| EV-16 | No console without a login | `console/app.py` (the guard is one dependency of the app, thus of each route), `console/auth.py` | `invariants/test_ev16_console_login.py` |

## Agent evals

The quality of the proposals is not an invariant (requirements §12). The eval set in `tests/eval/`
measures it with the real model. `make test-eval` runs it. `make check` does not run it.
`unit/test_eval_golden.py` and `integration/test_eval_scenarios.py` prove, without a model, that
the golden set and its checks are correct.

## Gaps

Each row above has an implementation and a test. Phase A.8 found and closed these gaps:

- **NFR-2:** `wait_for_database` had no test. `unit/test_db_session.py` now covers it.
- **NFR-7:** The Compose file started only Postgres, and nothing checked the image's commands.
  `docker-compose.yml` now starts the migration step, the api and the worker, and
  `unit/test_packaging.py` checks the commands.
- **NFR-1 and requirements §3:** The api served the Swagger and ReDoc pages without
  authentication. They are a user interface, and architecture §7 does not list them. The api no
  longer serves them (`integration/test_api_contract.py::test_the_api_serves_no_user_interface`).

Phase B.1d found and closed these gaps:

- **FR-20:** No test proved a complete campaign through the pages of the console, or the links
  between the campaign pages and the connection, proposal and host stand-in pages.
  `console/test_console_end_to_end.py` and `console/test_console_links.py` now do.
- **FR-20:** The console showed an api that was not reachable as "The request was refused."
  It now shows it as "try again"
  (`console/test_app.py::test_an_api_that_does_not_answer_is_shown_as_try_again`).
- **FR-20:** The API client of the console had a filter for the campaign list and a filter for
  the proposal list. No page used them, and architecture §20.3 does not have them. They are
  removed (`invariants/test_ev15_console_is_a_client.py` asserts that the two calls have no
  query).
- **FR-20:** The app had the texts of a `501` page from the time when the pages were stubs. They
  are removed.
- **NFR-7:** The console had no Compose service and no Fly configuration. `docker-compose.yml`
  now has the `console` service, `fly.console.toml` is the second Fly app, and
  `unit/test_packaging.py` checks the two.

These items remain open. None of them is a requirement without an implementation or a test:

1. **No test builds the container image.** `make check` must run offline, so it cannot build an
   image. The image was built and run by hand in Phase A.8 and, with the console, in Phase
   B.1d. A CI job that builds the image is not there yet.
2. **No test calls a real platform.** This is a rule (`.claude/rules/testing.md`). The adapters
   are tested against recorded responses from the platforms' documentation. The first real send
   on each channel is a manual check to do before go-live (`deployment.md` §8).
3. **The agent evals need an Anthropic API key.** Without the key, `make test-eval` skips its
   tests. The agent's model is chosen from the eval results (D10), so the evals must run before
   the agent is set to on in production.
4. **No test uses a browser.** The console tests read the HTML that the console sends, and send
   its forms as a browser does. A person must look at the pages in Chrome or Firefox one time
   before the test period starts.
5. **The Fly app of the console is not released.** `fly.console.toml` is checked against the
   code, but the first release is a manual step (`deployment.md` §10.4).
