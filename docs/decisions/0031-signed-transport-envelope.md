# ADR 0031: Signed outer transport envelope and local trust

## Context

The existing package descriptor, manifest and payload digests are byte-level
compatibility contracts. An ordinary SHA-256 sidecar detects inconsistency but
offers no signer authentication. The import operator needs an offline trust
decision before any transported facts can enter domain state.

## Decision

Keep application package and manifest bytes intact. Store `envelope.json` and
the detached 64-byte `envelope.ed25519` in the same stored ZIP as its payloads.
The bounded envelope v1 contains the package ID, package schema version and
original creation time, explicit algorithm and purpose, signer fingerprint and
the ordered inventory of names, lengths and SHA-256 digests. The fingerprint is
SHA-256 of the raw 32-byte Ed25519 public key. Sign exact stored UTF-8 envelope
bytes with the `gitferry:transport-envelope:v1` domain prefix and a NUL delimiter.
Use the maintained `cryptography` Ed25519 implementation. The Python standard
library does not provide detached Ed25519 signing. The packaged JSON Schema is
local and has no remotely resolved references.

Reject unsafe, colliding, duplicated or undeclared ZIP members before publishing
anything. Verify the envelope and local signer's permitted purpose, then hash
each payload while extracting to private staging. Compare this inventory with
the complete validated inner package. A signed archive can have at most 4,096
ZIP members including its two control files, and its envelope is at most 1 MiB.
During CLI intake, snapshot a bounded external archive in private staging to
bind the digest and extracted bytes to the same file. Managed uploads already
hold a bounded owned copy.

Keep signers, purpose and explicit historical exceptions in the receiving
instance's SQLite database. Store detached proof with the local intake
reference. Recheck it during review, before admission, and at plan execution
preflight. Revocation and trust-sensitive plan preparation use the same local
writer lock as external execution. Revocation can take effect at the next
executor boundary once an active writer releases that lock. An invalid or
incomplete signature cannot fall back to unsigned compatibility. A legacy
archive can proceed after explicit approval of its exact byte SHA-256 and purpose.
The separately exposed standalone manifest CLI requires approval of the exact
historical manifest digest, which binds its own declared payloads. An approved
legacy package never appears as signed.

Create and store private signing keys outside runtime state and package
directories. Mount the PKCS8 PEM key as a private file and set
`GITFERRY_SIGNING_KEY_FILE`. Rotate signers by approving the new public key on
the receiving instance, switching the source's local key reference and revoking
the prior key if appropriate. Packages and blueprints convey no approved
signers, credentials or identity and access grants.

## Consequences

Authentication binds a public key to the exact package inventory. It makes no
claim about the truth of domain assertions. Encryption and public PKI remain
outside this contract. Older downloaded files retain their original bytes and can
use the explicit legacy path. The current service never promotes an old unsigned
download into a newly signed export. A previously staged local upload can regain
trust under its original reference by checking the retained archive against the
already-published inventory.
