# Review Gate

After completing a feature, bug fix or spec change — before opening a PR — the implementation agent **must** spawn a review agent to verify the work against the source requirements. This is a hard gate, equivalent to `make check`.

## When to trigger

Spawn the review agent once:
- All implementation commits are done
- `make check` passes on the current branch (not applicable to docs-only changes — see below)
- You are about to open the PR

## How to spawn the review agent

Call the `Agent` tool with a prompt that includes:
1. The requirements/architecture doc and the section that specifies the requirements
2. The files that were changed
3. A one-sentence summary of what was implemented

**Template:**

```
Agent({
  description: "Requirements review: <feature name>",
  prompt: """
You are a review agent for promo-tor. Your job is to verify a completed implementation
against its source requirements, fix any gaps, and commit the fixes.

## What was implemented
<one-sentence summary of the feature/fix>

## Requirements source
Read the requirements from: docs/promo-tor-requirements.md, section "<FR-N / EV-N / §N>".

## Files changed
<list the changed files, e.g. src/promotor/scheduler.py, src/promotor/approvals.py>

## Your task
1. Read the named requirements section(s)
2. Read each changed file
3. For every requirement in that section, verify it is fully implemented
4. For any gap found: fix it, then run `make check` to confirm it passes
5. If the change touches approval, the scheduler, the publish pipeline, event-change handling,
   a channel adapter or the campaign agent, confirm the relevant invariant test (EV-N,
   requirements §12) exists and is green
6. If the change touches the campaign agent's prompt, tools or model, confirm the agent eval set
   (requirements §12) was run and report its result
7. If you made any fixes, commit each one with: fix(scope): <description>

Do not refactor, rename, or improve code beyond what the requirements specify.
Do not add features that are not in the requirements section.
If make check fails after your fix, diagnose and resolve before committing.

## Your output

Return a structured markdown report using exactly this format:

### Requirements Checked
- <requirement 1> — PASS / FAIL / FIXED
- <requirement 2> — PASS / FAIL / FIXED
...

### Gaps Found
<bullet list of gaps, or "None">

### Fixes Made
<bullet list of commits made, each with message and one-line description, or "None">

### Quality Gate
`make check`: PASS / FAIL
Invariants (EV-N): PASS / FAIL / N/A
Agent evals: PASS / FAIL / N/A
"""
})
```

Capture the review agent's returned report — you will need it for the PR comment.

## What the review agent checks

- Every requirement bullet in the spec section (FR-N / NFR-N / EV-N) is present in the implementation
- Pydantic models / response schemas defined in the spec exist with the correct fields
- Enforcement logic named in the spec is implemented in the correct module
- Tests required by the spec exist and pass; the relevant invariant test (EV-N) covers the change
- No spec-required behaviour is silently skipped or stubbed
- Every new behaviour has at least one test; every bug fix has a regression test that would have caught it
- A change that needs a manual release step (a new or changed environment variable or secret, a release order, a setting on a platform, a change in a different repository) has its entry in "Pending" of `docs/release-steps.md`
- Publishing invariants are preserved (no publish without a valid approval, approved bytes only, fact changes void approvals, idempotent publishing, no secrets or recipient PII exposed)
- The campaign agent stays upstream of the approval gate (it only proposes; accepting a proposal is an approval bound to the content hash; stale proposals cannot be accepted; an agent failure never blocks a publish)

## Docs-only and spec changes

A change to `docs/`, `CLAUDE.md` or `.claude/` goes through the same gate with the task adapted:

- Replace steps 2–6 with: read the diff, then check the change is internally consistent and
  consistent with the existing decisions (D-N), requirements (FR-N / NFR-N) and invariants (EV-N);
  that every new requirement has a verification (an invariant or an eval) and a delivery phase
  (§13); and that `CLAUDE.md`, `.claude/rules/` and `README.md` still agree with the spec.
  Fix any gap found.
- Fixes are committed as `docs(scope): <description>`.
- Report `make check`, invariants and agent evals as `N/A (docs-only)`.

The review agent does **not** open the PR. Once it reports back, proceed to open the draft PR.
