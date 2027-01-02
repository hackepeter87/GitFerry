# Receive a package and prepare a local first-import plan

The receiving application uses its own SQLite database, connection profiles,
credential references and local signer registry. The signed envelope authenticates
the archived bytes and signer for a purpose. Local identity and target
configuration decisions still govern which writes can occur.

1. Approve the sender's public Ed25519 key for **provision** or **return** in
   **Transport trust** on the receiving desktop. Obtain and check the public key
   through a separate trusted channel. Upload the archive to the receiving
   application. For the operator CLI, receive it into a new directory under
   `GITFERRY_PACKAGE_DIR` and use its directory name as `--package-ref`.
2. Register the known sender installation and approve the local target connection using the
   existing connection workflow. Names and URLs alone do not establish installation identity.
3. Review and admit the files with the exact digest reported by the review:

   ```sh
   gitferry intake review --package-ref received --target-instance target --profile-revision 1
   gitferry intake admit --package-ref received --target-instance target --profile-revision 1 \
     --expected-digest <reviewed-package-sha256>
   ```

4. Review the selection and its prerequisites:

   ```sh
   gitferry intake plan-review --package-ref received --target-instance target --profile-revision 1 \
     --author-credential issue-binding=issue-token-reference \
     --author-credential comment-binding=comment-token-reference
   ```

   Author references require previously confirmed, realm-qualified local identity bindings.
   A missing binding or author credential blocks metadata planning. `--apply-members` enables
   explicitly mapped team memberships; it does not create accounts. `--exclude-metadata` permits
   an explicit structure/Git-only selection. These omissions remain visible in plan limitations.

5. Call `intake prepare-plan` with the same selection arguments and
   `--expected-review-digest <review-digest>`. Review the resulting existing draft plan before
   its separate execution. Changed selection, package bytes or local prerequisites require a
   fresh review. Unknown outcomes require the existing controlled reconciliation procedure.

For an inventory-bound request, the package must contain a ready inventory whose repository
scope, selected classes, source installation and digest exactly match the request. The plan is
not ready when a requested class is unsupported, unknown, excluded, or blocked. Labels and
label assignments, split or additional team units, direct collaborators, and technical-owner
teams remain explicit limitations; no new metadata transfer capability follows from admission.

All intake commands accept `--database` or use `GITFERRY_STATE_DB`; package and work paths use
the existing runtime environment. `gitferry intake list` lists locally admitted receipts. An
admitted receipt is not an applied or completed transfer.

The authenticated REST equivalents are `GET /api/v1/packages` and POST
`/api/v1/packages/{package_ref}/review`, `/admit`, `/plan-review`, `/prepare-plan`. POST requests
require the existing admin session and CSRF token. Common JSON fields are `target_instance_key`
and `profile_revision`; admission additionally requires `expected_digest`, and preparation
requires `expected_review_digest`. Plan options are `include_metadata` (default true),
`apply_members` (default false) and `author_credential_refs` (binding ID to local secret reference).
Requests contain references, never token values. No intake endpoint sends Gitea writes.

Existing manifest-v1/v2 files retain their exact bytes and digests, and package v1 remains
unchanged. Current native source-copy IDs remain distinct from portable object origins. There is
no signature verification yet: hashes check
consistency, not authenticated sender provenance. See [ADR 0015](decisions/0015-package-admission-and-local-plan.md)
for transaction and trust boundaries.

## Upload through the administration screen

Choose a generated ZIP in **Upload a migration package**, then select **Send package**. The
saved receipt shows the intended recipient, selected repositories, metadata presence, limitations
and byte digests. Refreshing or reopening the screen only reads receipts; it does not submit a
migration. **Cancel upload** records the stop on the existing receipt. If the archive hash and
byte count have been saved, use **Restart validation** to finish with the same bytes and receipt
after a cancellation or process restart. If the body is incomplete, reselect the same file and
resend it under the saved upload ID. Selecting a different file starts a new receipt.

The REST cancel and resume endpoints are `POST /api/v1/package-uploads/{id}/cancel` and
`POST /api/v1/package-uploads/{id}/resume`. Both require an administrator session, CSRF token
and an empty JSON object. Existing clients see a cancelled receipt as `failed` with
`error_code: upload-cancelled`. A package is eligible for review and admission only when
its managed receipt is ready, even if verified files already exist on disk.

Open a saved upload and find **Upload history** to inspect the recorded receipt, body, validation,
cancellation and restart transitions. The detail endpoint `GET /api/v1/package-uploads/{id}`
and `gitferry intake upload-history --upload-id ID` expose the same ordered events.
The history belongs to that receipt. Retention of the receipt governs retention of its events,
and package or blueprint exports do not include them. Upgraded receipts begin with a snapshot
of the saved status.

A ready upload makes its `package_ref` available to the admission workflow above. It does not
approve identities or a target connection, admit transport facts, or write to Gitea.
Historical source timestamps are still separate from native target timestamps.

## Local decisions and plan review in the browser

Select a ready receipt and an enabled, locally approved target, then **Load prerequisites**.
Review the package digest, selected repositories, bundle byte estimate and limitations.
The estimate is not a complete capacity guarantee.

1. Confirm the sender installation and required realms locally when they are not registered.
   Review the installation marker and qualified realm. A source URL is a registration value;
   this step does not reconnect to the offline source or authenticate the package signer.
2. For each required identity, inspect its realm, external ID and OU. Enter the intended target
   login and, for authors, a mounted local credential reference. **Check target account** reads
   the target; **Confirm binding** independently rechecks and persists that explicit decision.
   Existing bindings cannot be retargeted. No business accounts are created.
3. Choose metadata and team-membership inclusion explicitly. Both can be excluded for a
   structure/Git-only plan without business-user bindings. The exclusions remain visible.
4. **Admit package locally**, then **Review plan selection**. Admission alone grants no target
   permission. Missing bindings, credentials, parents or unresolved operations block draft
   preparation. Review the selected repositories, team permissions, metadata and limitations.
5. **Prepare draft for Transfer plans**, inspect the saved plan, then explicitly start it.
   Execution belongs to the background worker. Reopening the application observes durable
   progress instead of resubmitting writes. Conflicts and unknown outcomes use the existing
   controlled recovery workflow.

Changed options require another review. An expired session returns to sign-in; changed local
authority or package facts require fresh review rather than a blind retry. The new administrator
POST routes are `/prerequisites`, `/confirm-sender`, `/confirm-realm`, `/check-account` and
`/confirm-binding` below `/api/v1/packages/{package_ref}`. They share the existing authentication,
CSRF, digest and profile-revision checks. See [ADR 0018](decisions/0018-guided-local-package-decisions.md).
The complete Issue #10 acceptance, including all supported viewports and accessibility checks,
remains separate from implementation of these controls.

## Upload API

The administrator-only API is under `/api/v1/package-uploads`:

- `GET /api/v1/package-uploads` lists recent receipts.
- `GET /api/v1/package-uploads/{upload_id}` returns one receipt and its summary.
- `PUT /api/v1/package-uploads/{upload_id}` streams one `application/zip` body. Supply
  `X-GitFerry-Archive-Size`; if `Content-Length` is present it must match.
- `POST /api/v1/package-uploads/{upload_id}/resume` explicitly retries validation/recovery with
  an empty JSON object.

Write requests require the authenticated administrator session and CSRF protection. The service
stores the raw ZIP and extracted package under the application-owned work/package directories,
records size and SHA-256 evidence in local SQLite, and exposes a `ready` receipt only after the
existing package/archive validation succeeds.

The shared local executor lock covers receiving and validation. A busy lock is a conflict to
retry later. A receiving timeout is controlled by `GITFERRY_UPLOAD_TIMEOUT_SECONDS`; the archive
size limit is controlled by `GITFERRY_UPLOAD_MAX_BYTES`. These are distinct limits. The protocol
never resumes a partial byte stream: retry the same complete file when the candidate is
incomplete or unavailable.


SQLite schema 16 adds the durable inventory and upload receipt state; package v1 and manifest
v1/v2 remain unchanged.
See [ADR 0017](decisions/0017-durable-package-upload-receipt.md) for publication and restart
boundaries, and [testing](testing.md) for executed evidence.


## Signer lifecycle and earlier package versions

Configure the exporting runtime with a private PKCS8 PEM Ed25519 key mounted at
`GITFERRY_SIGNING_KEY_FILE`. Use a file owned by the runtime user or safely
mounted for that user with read access limited to its owner. Keep it outside the
state and export volumes. In the operator CLI, trust decisions use the local
receiver database:

```sh
gitferry packages trust --database STATE.sqlite3 approve-signer provision PUBLIC_KEY_BASE64
gitferry packages trust --database STATE.sqlite3 list
gitferry packages trust --database STATE.sqlite3 revoke-signer provision KEY_FINGERPRINT
gitferry packages trust --database STATE.sqlite3 approve-legacy provision EXACT_ARCHIVE_SHA256
```

The public key is the base64 encoding of the raw 32-byte Ed25519 public key. Key
rotation requires both sides to apply their own local decisions. Keep incoming
packages untrusted until their signer and purpose are confirmed. If an earlier
unsigned archive is intentionally allowed, verify the SHA-256 of the entire
archive through a trusted channel, approve it for the intended purpose, and rerun
validation on the same saved upload. This keeps the original package reference and
compares the retained ZIP with its already-published files. Create a fresh signed
export when the old source archive is no longer an available download.

For an existing CLI package, keep its original managed directory and run
`gitferry packages receive ORIGINAL.zip --output PACKAGE_ROOT/REF --database STATE.sqlite3 --revalidate-existing`
after approving the exact archive under the receiver's current trust policy. A
matching archive records evidence for the same package and plan reference.
Revalidation scans the archive in private staging and preserves all published
files and their digests.

If publication was interrupted after reserving a new reference, repeat
`packages receive` with the exact original archive and output path. To receive a
different archive, choose a new reference. This preserves any reserved verification
evidence and still requires the current local signer or exact legacy approval.

The existing standalone `gitferry transport verify` command still inspects v1/v2
manifest files unchanged. Standalone legacy admission requires an explicit
`approve-legacy` entry for the exact manifest byte digest and purpose. Signed
application packages use `gitferry packages receive` or the desktop upload.
See [ADR 0031](decisions/0031-signed-transport-envelope.md).

See [package storage and capacity checks](storage.md) for sizing and retry after
a local capacity shortfall.
