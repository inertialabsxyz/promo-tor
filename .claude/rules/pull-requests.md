# Pull Requests

When all commits on a branch are done, `make check` passes, and the review agent has reported back, push and open a PR automatically.

`make check` includes the invariant tests (requirements §12). For any change touching approval, the scheduler, the publish pipeline, event-change handling, a channel adapter or the campaign agent, confirm the relevant invariant (EV-N) is covered and green before opening the PR. For a change to the agent's prompt, tools or model, also run the agent eval set (`make test-eval`, requirements §12) and state the result in the PR body.

Until the Makefile exists (Phase A.1), PRs are docs-only and `make check` does not apply; the review gate still does.

- **Target:** always `main`
- **State:** always open as **draft**
- **Title:** `type(scope): short description` — same convention as the commit that drove the work (see `.claude/rules/commits.md`)
- **Body:** summarise what changed (bullet points from the commits) and reference the relevant requirement section or delivery phase (e.g. _Implements Phase A.2 — Scheduler, `docs/promo-tor-requirements.md` §13; satisfies FR-4, FR-5, EV-6_)
- **Manual release steps:** if the change needs a step that `fly deploy` does not do (a new or changed environment variable or secret, a release order, a setting on a platform, a change in a different repository), add its entry to "Pending" in `docs/release-steps.md` in the same PR, and give a link to it in the body. Steps written only in the PR body are lost when it merges.

```bash
git push -u origin <branch>
gh pr create --draft --base main --title "..." --body "..."
```

## Agent Run Report (PR comment)

Immediately after the PR is created, post an agent run report as a PR comment. Assemble it from:
1. `git log main..HEAD --oneline` — the implementation commits
2. The review agent's returned report (captured earlier)

```bash
gh pr comment <PR-number> --body "$(cat <<'EOF'
## Agent Run Report

### Implementation Commits
- <commit hash> <commit message>
- ...

### Review Report
<paste the review agent's full structured output here>
EOF
)"
```

This comment is the permanent record of what every agent did on this branch. It must be posted before the branch is considered done.
