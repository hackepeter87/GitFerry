# Contributing

GitFerry uses issue-first delivery. Public issues and version milestones define scope; the private
GitHub Project adds operational status, priority, type, area, target release, risk, and decision
state without replacing those public records.

See the [issue contract and bounded audit](docs/issue-contract.md) for required fields,
evidence flags and read-only GitHub export commands. The [delivery index](tasks/plan.md)
records dependency direction and actual completed delivery PRs; GitHub owns live status.

This workflow follows the public task queue, self-review and maintainer handoff patterns from
[Speicherstadt's Werkbank](https://github.com/Speicherstadt/werkbank#ablauf). You can contribute with
ordinary GitHub and Git tools. If you have no AI review tool, ask for the required independent
review in your PR after your own checks.

## Find and claim work

Start with [available issues](https://github.com/hackepeter87/GitFerry/issues?q=is%3Aissue+is%3Aopen+is%3Aunlocked+label%3A%22help+wanted%22+no%3Aassignee).
For a first contribution, look for [`good first issue`](https://github.com/hackepeter87/GitFerry/issues?q=is%3Aissue+is%3Aopen+is%3Aunlocked+label%3A%22help+wanted%22+label%3A%22good+first+issue%22+no%3Aassignee).
A `help wanted` label means maintainers have selected a task with a clear scope and a way to test it.

1. On an available issue, comment `/claim` on its own. Start when GitHub shows
   you as the only assignee and the workflow has reported no claim conflict.
   The assignment is public.
2. Post your draft PR or a short issue update so others can pick up the context.
   If you step away, comment `/release` on its own and leave a brief handoff.
3. If an issue already has an assignee, coordinate with them. A maintainer can
   reconcile assignments if the issue changes during a claim, GitHub refuses
   the change, or the workflow is unavailable. Wait for that resolution before
   starting work on a disputed claim.

Report bugs through [the public issue forms](https://github.com/hackepeter87/GitFerry/issues/new/choose). Search the issues first and keep the report reproducible with synthetic data. Report security issues through [the private security route](SECURITY.md). Reviews should describe concrete effects and evidence and treat contributors with respect.

## Set up a contribution

An implementation issue must describe the problem and expected result, scope and exclusions,
acceptance criteria, required tests and evidence, documentation and compatibility impact,
dependencies, and release milestone. Reuse an existing issue when it already owns the outcome.

Fork the repository if you have no write access. Clone your fork and create a topic branch from current upstream `main` once the issue is ready. Open a draft PR from that branch to `hackepeter87/GitFerry:main` when you have work to share. Keep one coherent
capability or user flow in each pull request; do not split work by individual file or helper.
Continue an existing suitable branch/PR and use small commits for its related implementation
steps. Set an elapsed-time boundary for the delivery, including CI waits; exceeding it requires
a preserved checkpoint and a budget-halt report, not an automatically renewed execution period.

Install the prerequisites in [the README](README.md), then run `make doctor` and `make setup` at the repository root. Start the frontend checks with `make test-browser` after installing Chromium as described in [the test guide](docs/testing.md). Use only the dedicated local Docker environments for Gitea probes.

## Prepare a PR for review

1. Preserve existing behavior and compatibility unless the issue explicitly changes it.
2. Add or update regression coverage before or with behavior changes.
3. During implementation run affected tests and exercise the complete user flow early. At the
   finished delivery run `make test`; run `make test-integration` for Gitea-facing behavior and
   `make test-integration-failure-contract` when the integration runner changes.
4. Update current-state documentation and `docs/capability-matrix.md` only from executed evidence.
5. Before marking a PR ready, review your own diff against the issue and fill in the PR template. Record the exact commit, commands, results, environment and remaining evidence. Use `Refs #…` so the issue stays open until integrated acceptance. For visible changes, attach synthetic before/after desktop screenshots and describe the keyboard path and error states.
6. Every merge needs the independent current-head AI review in the [release process](docs/release.md). Contributors can bring this review or add a peer review with the head SHA. A review names concrete findings, their impact and a regression test when practical. Maintainers verify that the required review is present before merging. Changes to contribution automation, review controls or permissions require a separate risk review. Update the review and affected checks after fixing findings.
7. An authorized maintainer or collaborator squash-merges after the required checks and reviews pass. Verify the resulting `main` revision and record acceptance on the issue before closing it. Branch access, deployment and stable release decisions follow the separate release process.

Contributors can also reproduce reports, improve issues and review each other's PRs. Authorized
collaborators can carry a reviewed contribution through integration. Escalate unresolved scope,
access or release decisions to a maintainer in the owning issue.

Reuse matching automatic CI runs rather than dispatching duplicates. Changed code must never
inherit a stale review or test result. Keep one current checkpoint in the issue with branch/commit,
open criteria, latest tests/review, next action and blockers. Product documentation belongs with
the functional delivery; run-specific evidence belongs in issue/PR records and Actions artifacts.
Post-merge run IDs alone do not justify another documentation PR. These rules do not reduce any
required check or acceptance criterion; control-rule changes still require separate risk review.

Commit messages use `feat:`, `fix:`, `test:`, `docs:`, `refactor:`, or `chore:` prefixes. A mock
test cannot replace a required real-Gitea integration test. Never add productive credentials, real
internal domains, personal data, database exports, package contents, or machine-specific paths.
Write public contributions in English. If you used an AI tool, identify it in the PR and describe what you reviewed and tested. Contributions follow the repository's [Apache-2.0 license](LICENSE).

## Triage and maintain contributions

| Who | Responsibility |
| --- | --- |
| Contributor | Claim a ready issue, implement and test it, and keep the draft PR or issue up to date. |
| Independent reviewer | Check the actual head SHA against the issue and evidence. Record findings with locations, impact and a way to reproduce them when practical. |
| Maintainer or authorized collaborator | Keep the public queue usable, handle fork workflow approvals when GitHub requests them, confirm review and required checks, merge and verify the resulting revision. |

Only mark an issue `help wanted` once an outside contributor can act on its scope and acceptance
criteria, with suitable access to synthetic fixtures and no unresolved dependency. Use
`good first issue` for bounded tasks with a clear starting point. Keep GitHub Assignees current.
If work stalls, ask for a handoff in the issue and coordinate reassignment there. A claim reserves
work on the issue and does not grant repository access.

GitHub currently requires a maintainer with write access to approve workflow runs from first-time
contributors. While approval is pending, the contributor can record local results and request
review. The maintainer checks the proposed workflow changes and the exact PR head before using
**Approve workflows to run**. Fork checks use the repository's existing security and merge
controls. See [GitHub's fork approval guide](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/approve-runs-from-forks).

A maintainer can reuse an independent review that covers the current head and the required checks.
Ask for another review when a new commit changes the reviewed work or required coverage is missing.
Leave the issue open until the integrated change passes its acceptance gates.

## Release candidates

Milestone acceptance is separate from implementation review. Candidate artifacts are built once
and identified by source commit and immutable digest. The exact artifacts—not rebuilds—receive the
release acceptance tests. Preparing a candidate does not publish a stable release, update a stable
channel, or authorize a production installation. See [release evidence](docs/release.md).
