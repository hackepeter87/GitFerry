# Codex collaboration model

GitFerry uses project-scoped Codex configuration so milestone work can be split without relying on
personal settings. The main agent remains accountable for the complete result; subagents handle
bounded work whose coordination and review cost is lower than doing it in the main thread.

## Client baseline and configured roles

Check the signed-in CLI with `codex debug models` and the desktop session with its live model
catalog. Availability and role loading can differ across clients.

| Role | Model | Reasoning | Responsibility |
|---|---|---:|---|
| Main | `gpt-6.2-sol` | `medium` | Planning, architecture, implementation, integration and acceptance |
| Explorer | `gpt-6-luna` | `low` | Read-only, targeted repository evidence and existing patterns |
| Mechanic | `gpt-6-luna` | `medium` | Narrow pattern-driven edits with explicit files and acceptance checks |
| Reviewer | `gpt-6.2-sol` | `high` | Independent review when risk warrants it |
| Visual | `gpt-6.1-terra` | `medium` | Browser operation, screenshots and visual UI checks |
| Unnamed subagent default | `gpt-6-luna` | `medium` | Bounded tasks without a named profile |

Raise Sol to `high` for difficult debugging or architecture decisions. Reserve
`gpt-6.3-astra` at `high` for especially difficult unresolved cases. Use `gpt-6.1-sol` at the
same effort when the preferred Sol is unavailable. These are explicit selections. Report a
change in model tier and verify browser tooling is available before assigning visual work.
If the desktop host does not expose the named Visual role, select Terra explicitly.

## Delegation contract

Delegate when a task has a concrete boundary, useful independent work, and verifiable output.
Good candidates are targeted exploration, fixture or documentation updates derived from confirmed
behavior, focused tests, and repetitive implementation following an established pattern. Keep
architecture decisions, unclear root-cause analysis, overlapping edits, integration, and milestone
acceptance with the main agent.

Each delegated task states the file scope, relevant constraints, expected result, checks, and the
required concise return format. The main agent sequences dependent tasks and caps concurrency at
three subagents. Sol takes over when Luna misses a clear assignment due to a model error.
Diagnose unclear requirements, missing permissions, and broken tests before changing models.
After two failed attempts on the same problem, the main agent reassesses the approach.

Fully determined changes belong in existing formatters, scripts, or codemods. A subagent is only
economical when its separate context, execution, review and possible rework cost less than handling
the work directly.

## Activation and verification

Codex loads `.codex/config.toml` and `.codex/agents/*.toml` only for trusted projects. Start a new
Codex chat or CLI session from the repository root after changing these files. Existing sessions
may keep the configuration with which they started.
To set the current desktop chat explicitly, open the model picker beside the message field,
choose **GPT-6.2 Sol**, and set reasoning to **Medium** there.

Check the setup with:

```text
codex --version
codex debug models | jq -r '.models[] | [.slug, .default_reasoning_level] | @tsv'
codex doctor --json
codex --strict-config exec --ephemeral "Delegate a read-only repository lookup to the explorer and report its model."
```

The first three commands confirm the client, active model catalog and accepted configuration. A
role file records the configured choice; it does not prove which model served a particular run.
For runtime confirmation, inspect the subagent activity in the app or `/subagents` in the CLI and
record the model shown for that agent thread. If the client surface does not expose model identity,
mark runtime model verification as unavailable rather than inferring it from the role name.

Custom agent instructions can require read-only behavior, but they do not create a separate
read-only sandbox. Subagents inherit the parent's sandbox, approval mode, provider and MCP servers.
The main agent therefore supplies explicit file ownership and reviews the resulting diff.

No token or cost number is claimed unless the client exposes it for the actual run. Economy is
assessed from the whole completed milestone: model tier, parallel time saved, coordination, review,
failed attempts and rework.
