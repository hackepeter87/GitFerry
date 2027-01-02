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
the restore hold and its inventory alongside the database, and sibling `packages/` and `work/`
under that root. The persistent hold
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
Individual transfer plans still validate their own external prerequisites. Keep the recovered files
until activation completes. Run retention only after the recovered installation is active. It requires a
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
network-disabled container. Reference Compose uses one named volume at `/var/lib/gitferry`.
Find that volume from the stopped service container. The separate backup bind directory must
be writable by the runtime UID (10001 in the reference image).

```sh
docker compose -f deploy/compose.yaml stop gitferry
service_id=$(docker compose -f deploy/compose.yaml ps -aq gitferry)
data_volume=$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/var/lib/gitferry"}}{{.Name}}{{end}}{{end}}' "$service_id")
test -n "$data_volume" && docker run --rm --network none \
  --mount "type=volume,source=$data_volume,target=/var/lib/gitferry" \
  --mount type=bind,source=/srv/gitferry-backups,target=/backup \
  --entrypoint gitferry "$IMAGE" recovery backup --output /backup/before-upgrade --confirm
```

Restore with the intended new image. Mount the backup set read-only and an existing writable
scratch parent at `/restore`. Keep the old Compose volume intact.

```sh
docker run --rm --network none \
  --mount type=bind,source=/srv/gitferry-backups/before-upgrade,target=/backup,readonly \
  --mount type=bind,source=/srv/gitferry-restore,target=/restore \
  --entrypoint gitferry "$NEW_IMAGE" recovery restore \
  --backup /backup --output /restore/runtime --confirm
```

Mount `/srv/gitferry-restore/runtime` at `/var/lib/gitferry` in the candidate deployment.
For reference Compose, override the service mount with a bind at the same container path, using
a separate candidate project and an available loopback port. The restored database uses the
standard filename `gitferry.sqlite3`. If you change `GITFERRY_STATE_DB`, keep the database and
its restore sidecars together under the same basename. Apply credential, CA and signer mounts
independently. Check `/readyz`, then activate and restart after reviewing retained operations.

Failed migration or validation leaves the old deployment and its volumes available. Roll back by
stopping the candidate and returning to the preserved old image and volumes, after checking any
external changes made since the backup. A database upgraded for one candidate is never downgraded
in place. If hard interruption leaves a private `.gitferry-recovery-*` sibling, inspect the saved
report and output first. Remove only the abandoned staging directory owned by that attempt.
