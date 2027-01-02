# Durable transfer plans

The local application planner composes the existing organization, repository, team, Git-bundle,
issue and normal-comment operations. It does not introduce another mapping store or journal.
`PlansPanel` reviews, previews, starts, refreshes and cancels local plans, and can prepare another
draft from a saved selection without editing JSON. The first-import UI reaches it through source
selection, source export/download, package intake, and explicit local sender/realm/identity
decisions. This is still not a complete inventory of a source instance or a replacement for
transport-manifest validation.

## Local authority and execution

A plan records its target profile revision and approved connection evidence, selected intents,
original comparison facts, dependencies and a digest. Preparation never writes to Gitea.
Queueing requires the exact reviewed digest. The managed server owns the background worker;
closing an HTTP connection does not cancel queued work. The CLI shares the same executor lock.
Only one local writer can perform remote operations at a time.

Blocked preflight reports identify selection, storage, connection/CA, administrator, structure
(including target collisions), author credential, author identity, metadata, bundle, or journal
checks. These are closed diagnostic categories, shared by API/CLI/UI; remote response bodies and
exception strings are not persisted.

## Read-only prerequisite preview

`POST /api/v1/plans/{id}/preview` with body `{"digest":"<reviewed digest>"}` queues a read-only
target prerequisite check. Results live in the
separate SQLite `plan_previews` table and never authorize execution by themselves. A preview moves
through `queued`, `checking`, `passed`, `blocked`, or `failed`; blocked results include a closed
reason and safe scope. The UI requires a passed preview for the exact current plan digest and
generation. A new request creates a new generation, so stale evidence cannot unlock a changed
plan. The executor performs the same prerequisite checks again before writes.

Preview reads may prepare or block based on local journal state and remote observations; they do
not perform target writes. Local authority/profile changes, collisions, missing accounts or
permissions, unavailable storage, and unknown journal outcomes remain blockers. Preview and
execution share the executor lock so a preview cannot overlap the write executor.

Before any target mutation, the fixed Gitea adapter checks the approved HTTPS connection,
separate technical administrator, every selected structure collision, actual author accounts,
explicitly planned or existing repository access, selected metadata baselines and parents,
bundle integrity, target refs where the repository already exists, and available local space.
Each metadata author needs a local token-file reference for the explicitly bound target account.
There is no fallback to the issue author or administrator for comments. These references are
local configuration, not authority imported from a package.

New repository bundle publication is bounded to empty targets. Confirmed copies must retain
the expected refs. Git publication uses atomic ref creation with absence preconditions and
checks the mapped repository ID; it does not use a blind mirror push. Historical native create
timestamps remain new target timestamps. Selected label changes require a separate supported
operation and are blocked by this planner; labels have not been removed from the product scope.

Space is currently estimated as 64 MiB plus three times selected bundle bytes. This is an
explicit conservative starting estimate, not a measured bound for arbitrary repository expansion
or the planned 30 GB acceptance. Capacity management remains a later roadmap requirement.

## Interfaces

All plan HTTP routes require an authenticated administrator. Mutations also require the existing
CSRF header. Requests are bounded UTF-8 JSON, reject duplicate keys, and accept no execution
callback, URL override, embedded credential or success flag.

- `POST /api/v1/plans/prepare`: validate the explicit local selection and persist a draft.
- `POST /api/v1/plans/{id}/preview`: queue the read-only prerequisite preview for the reviewed
  digest.
- `GET /api/v1/plans` and `GET /api/v1/plans/{id}`: shared plan, operation and event state.
- `POST /api/v1/plans/{id}/queue`: body `{"digest":"<reviewed digest>"}` or, for the UI gate,
  `{"digest":"<reviewed digest>","preview_generation":N}`; requires a live worker. The
  generation is optional for legacy callers, but omitting it does not bypass execution preflight.
- `POST /api/v1/plans/{id}/cancel`: request cancellation at the next safe operation boundary.

Equivalent local operator commands are `gitferry plans prepare --input selection.json`,
`list`, `show --plan-id ID`, `preview --plan-id ID --digest DIGEST`,
`queue --plan-id ID --digest DIGEST --preview-generation N`, `cancel --plan-id ID`, and
`run --plan-id ID`. Each command accepts `--database PATH`; `GITFERRY_STATE_DB` supplies the
default. `run` without an ID selects the next queued or interrupted plan. Package and work roots
use `GITFERRY_PACKAGE_DIR` and `GITFERRY_WORK_DIR`; credentials and CAs use the existing local
reference directories. Execution requires these directories to exist.

## Stop and resume a transfer

A cancelled phase remains attached to its original ID and reviewed input. Refresh or reopen
the application to observe its saved state. Request an explicit resume to continue.

| Phase | Safe stop | Resume |
| --- | --- | --- |
| Source inventory | A queued job stops immediately. A running job stops between bounded observations and publishes no incomplete inventory. | **Resume inventory** re-observes the same source selection and classes. The local CLI provides `gitferry inventories cancel` and `resume` with `--inventory-id ID`. |
| Source export | Stops before the next capture step or before claiming verified ZIP publication. After the publication claim completes, the archive remains available. | **Resume this export** retains the export ID and verifies and reuses a saved capture or publication candidate. |
| Package upload | Stops receiving chunks or at a validation checkpoint. A published directory cannot enter admission until the upload receipt is ready. | **Restart validation** reuses confirmed archive bytes. Resend an incomplete body with the same upload ID. |
| Target plan | A stop recorded before the next journal claim prevents that operation from starting. A claimed operation can finish. An unconfirmed remote result, including a failed local confirmation, requires reconciliation and can leave dependents `blocked_parent`. | Recheck prerequisites and start the same reviewed plan to reuse confirmed steps. Resolve unknown results and conflicts through the existing controls first. A changed intent requires a fresh review. |

Inventory and export progress distinguish queued, running, cancellation requested, stopped and
terminal success or failure. Target plans also expose per-operation status, the plan's event
history and any blocked dependencies. Safe points are cooperative. An ongoing Git or HTTP call
can run until its configured timeout, and an external effect already accepted by Gitea remains
visible. Cancellation grants no permission to replay or roll back that effect.

Open **History** on a saved inventory to see its ordered lifecycle, including a running stop
request, the worker acknowledgement, and an explicit resume or recovery after interruption.
`GET /api/v1/inventories/{id}` and `gitferry inventories show --inventory-id ID` expose
the same events. Each status transition and its event commit together. Upgrading a database
with existing jobs records a starting snapshot of their current status. Earlier transitions
are unavailable in the new history.

## Return selected changes

On B, select the repositories to return, choose **Return selected Git changes from an admitted
package**, and select the known forward receipt and the A recipient. Select **Include supported
metadata changes** to include the supported fields and payloads from the confirmed forward
import. Create the export and download its archive.

On A, upload that archive and choose the approved A connection in the package review.
Confirm required realms and authors locally, admit the package, review changes and prepare the
draft. Request a prerequisite preview and start the reviewed plan only after it passes. Use
**Origin and comparison** in Transfer plans to trace recorded changes and results. The browser
can close while the worker runs.

## Recovery

The plan screen keeps the selected scope, operation state and closed diagnostic reason visible.
Open **Origin and comparison** for the selected operation to inspect its origin, locally mapped
target and parent, original baseline, desired values and the last recorded target observation,
where available. Opening it reads the local journal. It does not refresh Gitea or change the
baseline. Selected Git ref drift records the observed ref and blocks another attempt even after
the live ref is restored. A fresh comparison requires a new explicitly reviewed transfer round.

The recovery link opens this guide. Observation and reload never repeat a write.

| Visible condition | Operator action |
| --- | --- |
| Connection, CA or administrator prerequisite | Restore the local token/CA file, check the selected profile and explicitly approve changed identity evidence. Retry the preview after correcting the prerequisite. |
| Missing author credential or identity | Supply the token of the explicitly bound non-admin account and check its native identity. Never substitute the technical administrator. |
| Insufficient storage | Compare the displayed saved-plan estimate with free space on both package and work filesystems. Free capacity, then request a new preview. |
| Structure collision, metadata drift or changed Git refs | Inspect the existing target and durable binding/baseline. Do not overwrite it, rename an origin, or repackage to bypass the conflict. |
| Reconciliation required (`outcome_unknown`) | Independently identify the existing target, then use **Verify an existing target** on supported operations. The operator CLI remains available for operations without a desktop action. A new package or plan does not clear the halt. |
| Waiting for parent (`blocked_parent`) | The child was not sent. Resolve the parent first; do not treat the child as an uncertain completed write. |
| Invalid offline package | Correct the transport files at their source or select the intended package. Never edit recorded digests or admitted facts to force acceptance. |
| Connection loss or stale review | Refresh the saved plan first. Recheck its digest and preview generation; do not infer that a lost response means the operation failed. |

For a supported operation on a stopped plan, expand **Verify an existing target** and enter its
Gitea global ID. For issues, also enter the issue number within the repository. For a returned Git
ref, enter the native ID of the mapped repository. **Check target** reads the live target using the
locally approved connection and displays the checked identity and values. Metadata creates also
require the native identity from the verified create response in the journal. If the response
was lost before GitFerry could record it, the operation stays halted. **Confirm verified outcome**
checks the live evidence again and
records the result atomically in the local journal. The action sends no Gitea write. Resume the
plan separately after reviewing its prerequisites. The proof expires after five minutes, and
a different session, application restart, changed target or changed local approval needs a fresh review. A foreign writer can still change Gitea between the read and local commit.

The desktop action uses the saved repository mapping and the operation's bounded verifier.
The integration suite exercises recovery of issues, labels, releases, normal comments,
attachments and release files after interrupted creates. Its separate Git probe checks
selected ref drift, reconciliation and restart replay. The bounded desktop return uses the same
saved plan and backend. The live integration verifies the file-only roundtrip and reopening
without target writes. It also checks browser reconciliation after the local confirmation of a
successful Gitea issue creation is interrupted. The dependent comment waits for confirmation and an explicit
resume. Acceptance of the exact release candidate remains separate.
CLI recovery remains available for LFS, wiki and other existing operator commands. [Durable-state commands](verification-durable-state-restart.md)


A confirmed plan is a no-op on replay. A new plan ID cannot bypass unknown or conflicting
journal work for the same origin and target. If Gitea may have accepted a write before local
confirmation, recovery leaves it `outcome_unknown`; it does not repeat the POST. A dependent
comment that was never sent remains `blocked_parent`. These statuses are not successful imports.
The local prerequisites display the recipient and referenced forward package and digest.
The read-only Git preview records the observed target object for comparison before starting the plan.
If the selection changes before draft preparation, review the package again. The selected plan
announces status changes throughout execution.

After explicit reconciliation, the operation comparison shows the recorded confirmation time
from the local audit event. It remains visible after a reload or process restart.

Use the existing explicit reconciliation mechanism; comment resolution verifies the expected
repository, parent, native author ID/login and body. Requeueing does not resolve uncertainty.
Cancellation does not roll back confirmed writes. No API or CLI plan command can mark unexecuted
operations successful.

For an ambiguous Git ref push, use the dedicated live-read reconciliation path rather than the
generic state command:

```sh
gitferry plans resolve-git-ref --operation-id OPERATION_ID \
  --evidence "Reason for accepting the exact live target ref"
```

The command uses the locally approved target profile, credential reference and CA trust. It
re-reads the mapped repository identity and all remote refs, and confirms the operation only when
the intended ref points to the exact intended object. It performs no write. A caller cannot supply
an object ID or repository identity as evidence. After successful reconciliation, recheck and queue
the existing plan; a conflicting live target remains blocked.

The preview, execution preflight, and subsequent Gitea writes do not form a distributed
transaction. Other writers can still change remote data between checks, including the documented
comment-read/PATCH gap. There is no general exactly-once guarantee, timestamp restoration, or
atomic PATCH contract. Replay is safe for confirmed reads and writes; an unknown write remains
blocked until explicit reconciliation.

## LFS and wiki unknown outcomes

Native payload steps use the same durable plan and writer lock. An interrupted LFS
upload, wiki initialization or wiki push must not be retried under another package
ID to bypass `outcome_unknown`. Inspect the operation and the mapped target first.
The bounded operator reconciliation command is:

```sh
gitferry plans resolve-native --operation-id OPERATION_ID \
  --evidence "Reason for the explicit target verification"
```

Use the configured `GITFERRY_STATE_DB` or supply `--database`. Target connection, CA
and credentials remain locally approved references. LFS verification reads and
hashes the actual target object; wiki publication requires exact remote refs.
For unknown wiki bootstrap also supply `--wiki-commit SHA`: the mapped repository,
page, sole root commit and technical content must agree. The command performs no
remote write and cannot confirm unrelated history. Recheck and queue the existing
plan after successful resolution. UI-based general conflict/reconciliation flows
remain in the return milestone.

Wiki pushes record compact ref-count/digest confirmation, with full ref facts kept
in the immutable intent. A changed bundle path, size or digest cannot inherit a
prior completion, even when its ref map looks the same.
