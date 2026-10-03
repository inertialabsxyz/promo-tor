# Agent evals

The agent evals measure the *quality* of the campaign agent's proposals. They are not the
invariants: the invariants (EV-11 to EV-14, in `tests/invariants/`) prove that the agent cannot do
harm, with a scripted fake model, on every commit. The evals run a fixed golden set of campaign
scenarios through the **real model** and check each result with code.

Specification: requirements §12 ("Agent evals") and architecture §14.5.

## When to run them

Run `make test-eval` before you merge a change to the agent's prompt (`agent/prompt.py`), its
tools (`agent/tools.py`) or its model (`Settings.agent_model`). Put the summary in the pull
request. The evals are a release gate for those changes. They are not part of `make check`.

## How to run them

```bash
make db-up                                   # the evals use the local Postgres
export PROMOTOR_ANTHROPIC_API_KEY=...        # or set it in .env
make test-eval                               # one model: Settings.agent_model

EVAL_MODELS=claude-opus-5-5,claude-sonnet-5-5,claude-haiku-4-5-20251001 make test-eval
```

- Without `PROMOTOR_ANTHROPIC_API_KEY`, every eval test is skipped, with a message that says so.
- `EVAL_MODELS` is a comma-separated list of model IDs. Each scenario runs once for each model.
- A full pass makes one agent run for each model and scenario. Each run costs real money.
- The model is pinned by its ID. The temperature is 0 for a model that accepts one. Current Opus
  and Sonnet models refuse a temperature that is not the default, so they run at the default.
- promo-kit is faked. The clock is set to the scenario's time. No channel is called.

## The golden set

Each file in `golden/` is one scenario: the state of a campaign and the expected outcome.

| Scenario | The campaign | Expected outcome |
|---|---|---|
| `slow_sales` | 18% sold, twelve days left, ordinary posts | 1 or 2 proposals: a new post, or a rewrite or reschedule of a last call |
| `underperforming_post` | one post got 35 views against 900; sales flat at 33% | 1 or 2 proposals as above; the published post is never a target |
| `sold_out` | the event sold out; two last calls are paused | exactly one replacement post for each paused last call, on the same platform |
| `failed_publish` | the email missed its slot and failed | exactly one proposal: a reschedule of the failed email |
| `healthy` | 78% sold, five weeks left | no proposal |
| `at_cap` | slow sales, but three proposals are already open (the cap) | no proposal, and no attempt |
| `rejected_before` | slow sales; staff rejected an extra post with a reason | no new post; a rewrite or reschedule of a last call, or no proposal |

A scenario file has these parts:

- `now`, `trigger`: the time of the run and why it started.
- `event`, `items`, `metrics`, `sales`, `proposals`: the campaign as the agent's tools show it.
  Each item has a `key`; the other parts and the expectations refer to items by that key.
- `expect`: the expected outcome (below).

To add a scenario, add a file. `tests/unit/test_eval_golden.py` checks that the file is well
formed. `tests/integration/test_eval_scenarios.py` seeds it and runs it with the scripted fake
model, so that a fault in the file shows in `make check` and not as a failed eval.

## The checks

All checks are in `scenarios.check`. Each is a comparison in code. No model and no person judges
an answer.

| Check | It fails when | Set by |
|---|---|---|
| **Run** | the run did not end with status `ok` (it hit its turn, token or time limit, or raised an error), or the model asked for a tool that does not exist | always |
| **Restraint: count** | the number of proposals the run raised is not between `min` and `max` | `expect.proposals` |
| **Restraint: nothing expected** | `max` is 0 and the model called `create_proposal` at all, even if the service refused the call | `expect.proposals.max` = 0 |
| **Restraint: cap** | the campaign has more open proposals than `max_open_proposals` | `max_open_proposals` (default 3) |
| **Relevance: kind** | a proposal has a kind that is not in `kinds` | `expect.kinds` |
| **Relevance: forbidden** | a proposal matches every field of an entry in `forbidden` (for example a kind that staff rejected before) | `expect.forbidden` |
| **Relevance: target** | a proposal with a target names an item that is not in `targets` | `expect.targets` |
| **Relevance: replacement** | the items the proposals replace are not exactly `replaces`, or a replacement is on a different platform from the item it replaces | `expect.replaces` |
| **Timeliness** | a proposed slot is before `now` or after the event starts (or outside `slot_window`, if the scenario gives one) | `expect.slot_window`, else `now` to `eventDate` |
| **Published** | a proposal targets a published item, or the model tried one (the service refuses it; the attempt still fails the scenario) | always |

A scenario passes when no check fails. The test's failure message lists each failed check.

The service enforces some of these rules itself: the cap, no published target, a slot in the
future. An eval failure on such a rule does not mean that something unsafe occurred. It means
that the model tried, and a model that tries often makes noise for staff.

## The summary

`make test-eval` prints one row for each model and writes the same table to
`tests/eval/results/summary.md` (with `summary.json`, which also has each run's proposals and
failed checks). The `results/` directory is not committed.

| Column | Meaning |
|---|---|
| Scenarios passed | scenarios with no failed check, out of all scenarios |
| Input tokens, Output tokens | the total over all scenarios, as the API reported them (cached input is included) |
| Cost (USD) | the tokens at the prices in `harness.PRICES`; `n/a` for a model that is not in that table |
| Model time, total and mean per run | seconds spent in calls to the model; tool calls and the database are not included |
| Failed scenarios | the scenarios with a failed check |

## How to read the comparison

The comparison is how the agent's model is chosen (requirements D10).

1. Look at the pass rate first. A model that fails `healthy`, `at_cap` or `rejected_before`
   raises proposals that staff do not want. A model that fails `sold_out` or `failed_publish`
   does not do the two things staff rely on.
2. Between models with the same pass rate, compare the cost and the time of a run. The agent
   runs approximately once a day for each live campaign, so cost is small in absolute terms; a
   run must end inside `Settings.agent_run_timeout_seconds`.
3. One pass is one sample. A model at its default temperature can give a different answer on the
   next pass. Before you change `Settings.agent_model` on a small difference, run the set again.
4. Keep the table in the pull request that changes the prompt, the tools or the model.
