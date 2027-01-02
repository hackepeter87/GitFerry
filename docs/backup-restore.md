# Backup and restore

GitFerry backup and restore are local administrative operations. Stop the managed GitFerry
runtime and all GitFerry CLI processes before creating a backup so the database, packages, and
work directory form one quiescent snapshot. The checksummed backup set is sensitive local evidence;
checksums detect accidental corruption but do not authenticate the archive or prove its origin.
It contains the state database, exact database-backed package files, and completed archive receipts;
unconfirmed scratch work is excluded. Do not merge a backup into an existing installation or
downgrade a database as part of restore.

## Create a backup

Confirm the operation explicitly. By default, the database and transfer directories come from the
runtime environment (`GITFERRY_STATE_DB`, `GITFERRY_PACKAGE_DIR`, and `GITFERRY_WORK_DIR`). Use
`--database` only to select a different database; package and work locations still come from the
runtime environment. The SQLite backup API reads committed WAL data, and schema upgrades run on
an isolated clone. The source database is left in its existing schema. Keep space for the staged
SQLite clone, the selected package and archive files, and the reported safety margin.

```sh
gitferry recovery backup --output /secure/location/gitferry-backup --confirm
```

## Restore into a fresh root

Restore to a new, empty root. The resulting layout is `state/gitferry.sqlite3`,
`state/gitferry.sqlite3.restore-hold`, `packages/`, and `work/` under that root. The persistent hold
prevents automatic background work from starting before an operator reviews the restored runtime.

```sh
gitferry recovery restore --backup /secure/location/gitferry-backup \
  --output /var/lib/gitferry-restored --confirm
gitferry recovery status --database /var/lib/gitferry-restored/state/gitferry.sqlite3
```

Before activation, ensure referenced credentials, CA certificates, and signing keys are available
at their configured locations and are valid for this runtime. Backup sets do not replace these
external references. Local package signer public keys and trust records are restored from SQLite.
Deployment CA files and private signing keys remain separate mounts. Users must sign in again
after restore. A held runtime reports `restoreHeld: true` from `recovery status` and in the
managed `/readyz` response; it remains ready for administration but its background plan worker is
not started.

## Activate

Activation verifies the existing database, mounted runtime storage, required transfer evidence
and local credential and CA files for enabled connection profiles before clearing the hold.
Individual transfer plans still validate their own external prerequisites. It requires a
separate explicit confirmation. Restart the managed runtime after activation so background workers
start against the restored state.

```sh
gitferry recovery activate \
  --database /var/lib/gitferry-restored/state/gitferry.sqlite3 --confirm
```

Activation refuses a missing or invalid hold. Managed startup refuses a corrupt or unsafe hold. Backup and restore reject invalid backup
structure, checksum mismatches, unsafe paths, and an incompatible database or newer producer version before publication;
the success report includes schema versions, file and byte counts, saved operation counts, and
external prerequisite counts. Verification covers control checksums, safe member paths and
file types, exact inventory against the restored database, supported schema structure, database
integrity and foreign keys, saved package and archive digests, and the fresh destination boundary.
A verification failure returns a generic JSON failure and exit status 2 without host paths. Activation
does not merge state, change the database schema direction, or start runtime workers itself.

## OCI deployment and rollback

Use the accepted image by digest. Stop the service and run the backup command in a disposable,
network-disabled container with the same state, package, and work mounts and a separate writable
backup mount. Keep the service UID's existing storage permissions. For example, with the three
named volumes from the installation and a bind mount owned by UID 10001:

```sh
docker run --rm --network none \
  --mount type=volume,source=gitferry-state,target=/var/lib/gitferry/state \
  --mount type=volume,source=gitferry-packages,target=/var/lib/gitferry/packages \
  --mount type=volume,source=gitferry-work,target=/var/lib/gitferry/work \
  --mount type=bind,source=/srv/gitferry-backups,target=/backup \
  --entrypoint gitferry "$IMAGE" recovery backup --output /backup/before-upgrade --confirm
```

Restore with the intended new image and `--network none`. Mount the verified backup directory
read-only, and mount a fresh writable parent at `/restore`. Run `recovery restore --backup /backup
--output /restore/runtime --confirm`, using the actual backup mount. Mount the resulting three
sibling directories at the respective application paths. The restored database and its hold use
the standard Compose filename `gitferry.sqlite3`. When selecting a different database path, set
`GITFERRY_STATE_DB` explicitly and keep the hold beside the database with the same basename. Apply the local deployment configuration,
credential references, CA and signer mounts independently. Check `/readyz`, then activate and
restart only after reviewing the retained operations and external prerequisites.

Failed migration or validation leaves the old deployment and its volumes available. Roll back by
stopping the candidate and returning to the preserved old image and volumes, after checking any
external changes made since the backup. A database upgraded for one candidate is never downgraded
in place. If hard interruption leaves a private `.gitferry-recovery-*` sibling, inspect the saved
report and output first. Remove only the abandoned staging directory owned by that attempt.
