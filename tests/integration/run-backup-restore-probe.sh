#!/bin/sh
set -eu

image=${1:?pass an immutable sha256:<64 lowercase hex> OCI image ID}
if ! printf '%s\n' "$image" | grep -Eq '^sha256:[a-f0-9]{64}$'; then
  echo "expected an immutable sha256:<64 lowercase hex> image ID" >&2
  exit 2
fi
docker image inspect "$image" >/dev/null
image_id=$(docker image inspect --format '{{.Id}}' "$image")
if [ "$image_id" != "$image" ]; then
  echo "candidate does not resolve to the requested immutable image ID" >&2
  exit 2
fi
platform=$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$image")

run_id="gitferry-it-recovery-$(date +%s)-$$"
label="gitferry.integration.project=$run_id"
containers=""
volumes=""
fixture="$(CDPATH= cd -- "$(dirname "$0")" && pwd)/backup_restore_probe_fixture.py"
seed_json=""
verify_json=""
cleanup_ok=true

cleanup() {
  status=$?
  trap - EXIT HUP INT TERM
  for container in $containers; do
    if ! docker rm -f "$container" >/dev/null 2>&1; then
      echo "failed to remove owned container $container" >&2
      cleanup_ok=false
    fi
  done
  for volume in $volumes; do
    if ! docker volume rm "$volume" >/dev/null 2>&1; then
      echo "failed to remove owned volume $volume" >&2
      cleanup_ok=false
    fi
  done
  if [ "$cleanup_ok" != true ] && [ "$status" -eq 0 ]; then status=1; fi
  if [ "$status" -eq 0 ]; then
    printf '{"candidate_image_id":"%s","platform":"%s","outcome":"passed","cleanup_ok":true,"signed_admitted_package_preserved":true,"package_digest_preserved":true,"journal_preserved":true,"readyz_restore_held":true,"incompatible_backup_rejected":true,"corrupt_backup_rejected":true,"external_writes":false}\n' \
      "$image_id" "$platform"
  else
    printf '{"candidate_image_id":"%s","platform":"%s","outcome":"failed","cleanup_ok":%s}\n' \
      "$image_id" "$platform" "$cleanup_ok"
  fi
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' HUP INT TERM

# Let Docker assign fresh identifiers and only record successful creations.
state_volume=$(docker volume create --label "$label")
volumes="$volumes $state_volume"
backup_volume=$(docker volume create --label "$label")
volumes="$volumes $backup_volume"
restored_volume=$(docker volume create --label "$label")
volumes="$volumes $restored_volume"
reject_volume=$(docker volume create --label "$label")
volumes="$volumes $reject_volume"

# Named volume roots begin root-owned. Grant the image's fixed runtime UID access
# through a root setup container with only CHOWN capability and no network.
for volume in "$state_volume" "$backup_volume" "$restored_volume" "$reject_volume"; do
  docker run --rm --pull never --network none --read-only --cap-drop ALL --cap-add CHOWN \
    --user 0:0 --security-opt no-new-privileges --label "$label" \
    --mount "type=volume,source=$volume,target=/probe-volume" \
    --entrypoint python "$image" -c \
    'import os; os.chown("/probe-volume", 10001, 10001)'
done

docker run --rm --pull never --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --label "$label" \
  --mount "type=volume,source=$state_volume,target=/var/lib/gitferry" \
  --mount "type=bind,source=$fixture,target=/probe-fixture.py,readonly" \
  --tmpfs /tmp:rw,nosuid,nodev,noexec,size=16m,mode=1700,uid=10001,gid=10001 \
  --entrypoint python "$image" /probe-fixture.py seed >/dev/null
seed_json=$(docker run --rm --pull never --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --label "$label" \
  --mount "type=volume,source=$state_volume,target=/var/lib/gitferry" \
  --mount "type=bind,source=$fixture,target=/probe-fixture.py,readonly" \
  --tmpfs /tmp:rw,nosuid,nodev,noexec,size=16m,mode=1700,uid=10001,gid=10001 \
  --entrypoint python "$image" /probe-fixture.py verify-source)
case "$seed_json" in
  *'"confirmed_operation": "confirmed"'*'"package_signed_and_admitted": true'*'"unknown_operation": "outcome_unknown"'*) ;;
  *) echo "source fixture did not verify signed admission and journal states" >&2; exit 1 ;;
esac

docker run --rm --pull never --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --label "$label" \
  --mount "type=volume,source=$state_volume,target=/var/lib/gitferry" \
  --mount "type=volume,source=$backup_volume,target=/probe-backup" \
  --entrypoint gitferry "$image" recovery backup \
  --output /probe-backup/snapshot --confirm >/dev/null

# Restore into a new child of the mounted volume. The volume mount itself is never
# given as --output because recovery correctly refuses to replace a mountpoint.
docker run --rm --pull never --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --label "$label" \
  --mount "type=volume,source=$restored_volume,target=/restore" \
  --mount "type=volume,source=$backup_volume,target=/probe-backup,readonly" \
  --entrypoint gitferry "$image" recovery restore --backup /probe-backup/snapshot \
  --output /restore/runtime --confirm >/dev/null

verify_json=$(docker run --rm --pull never --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --label "$label" \
  --mount "type=volume,source=$restored_volume,target=/var/lib/gitferry,volume-subpath=runtime" \
  --mount "type=bind,source=$fixture,target=/probe-fixture.py,readonly" \
  --tmpfs /tmp:rw,nosuid,nodev,noexec,size=16m,mode=1700,uid=10001,gid=10001 \
  --entrypoint python "$image" /probe-fixture.py verify-restored)
seed_digest=$(printf '%s' "$seed_json" | sed -n 's/.*"package_digest":[[:space:]]*"\([0-9a-f]*\)".*/\1/p')
restored_digest=$(printf '%s' "$verify_json" | sed -n 's/.*"package_digest":[[:space:]]*"\([0-9a-f]*\)".*/\1/p')
if [ -z "$seed_digest" ] || [ "${#seed_digest}" -ne 64 ] || [ "$seed_digest" != "$restored_digest" ]; then
  echo "restored package digest is empty, malformed, or differs from the source" >&2
  exit 1
fi
case "$verify_json" in
  *'"confirmed_operation": "confirmed"'*'"package_signed_and_admitted": true'*'"restore_held": true'*'"unknown_operation": "outcome_unknown"'*) ;;
  *) echo "restored fixture fields did not verify" >&2; exit 1 ;;
esac

# Copy the known-good control and database files aside, then set the real SQLite
# user_version beyond the candidate's supported range and reseal manifest evidence.
docker run --rm --pull never --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --label "$label" \
  --mount "type=volume,source=$backup_volume,target=/probe-backup" \
  --entrypoint python "$image" -c \
  'import hashlib,json,pathlib,shutil,sqlite3; root=pathlib.Path("/probe-backup"); p=root/"snapshot/backup.json"; sha=pathlib.Path(str(p)+".sha256"); db=root/"snapshot/state/gitferry.sqlite3"; shutil.copyfile(p,root/".probe-manifest"); shutil.copyfile(sha,root/".probe-manifest.sha256"); shutil.copyfile(db,root/".probe-database"); c=sqlite3.connect(db); c.execute("PRAGMA user_version=2147483647"); c.close(); rawdb=db.read_bytes(); d=json.loads(p.read_bytes()); d["files"]["state/gitferry.sqlite3"]=[len(rawdb),hashlib.sha256(rawdb).hexdigest()]; raw=json.dumps(d,sort_keys=True,separators=(",",":")).encode(); p.write_bytes(raw); sha.write_text(hashlib.sha256(raw).hexdigest()+"\n")'
if docker run --rm --pull never --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --label "$label" \
  --mount "type=volume,source=$reject_volume,target=/restore" \
  --mount "type=volume,source=$backup_volume,target=/probe-backup,readonly" \
  --entrypoint gitferry "$image" recovery restore --backup /probe-backup/snapshot \
  --output /restore/runtime --confirm >/dev/null 2>&1; then
  echo "restore accepted a SQLite database with an unsupported future user_version" >&2
  exit 1
else
  restore_status=$?
  if [ "$restore_status" -ne 2 ]; then
    echo "newer SQLite restore returned $restore_status; expected CLI status 2" >&2
    exit 1
  fi
fi
docker run --rm --pull never --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --label "$label" \
  --mount "type=volume,source=$reject_volume,target=/restore,readonly" \
  --entrypoint python "$image" -c \
  'import pathlib,sys; sys.exit(0 if not pathlib.Path("/restore/runtime").exists() else 1)'

# Restore the exact valid backup before corrupting only its manifest digest.
docker run --rm --pull never --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --label "$label" \
  --mount "type=volume,source=$backup_volume,target=/probe-backup" \
  --entrypoint python "$image" -c \
  'import pathlib,shutil; root=pathlib.Path("/probe-backup"); p=root/"snapshot/backup.json"; shutil.copyfile(root/".probe-manifest",p); shutil.copyfile(root/".probe-manifest.sha256",pathlib.Path(str(p)+".sha256")); shutil.copyfile(root/".probe-database",root/"snapshot/state/gitferry.sqlite3")'

# The manifest is compatible and correctly sealed again; corrupt only its digest.
docker run --rm --pull never --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --label "$label" \
  --mount "type=volume,source=$backup_volume,target=/probe-backup" \
  --entrypoint sh "$image" -c 'printf corrupt > /probe-backup/snapshot/backup.json.sha256'
if docker run --rm --pull never --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --label "$label" \
  --mount "type=volume,source=$reject_volume,target=/restore" \
  --mount "type=volume,source=$backup_volume,target=/probe-backup,readonly" \
  --entrypoint gitferry "$image" recovery restore --backup /probe-backup/snapshot \
  --output /restore/runtime --confirm >/dev/null 2>&1; then
  echo "restore accepted a backup with a corrupt manifest digest" >&2
  exit 1
else
  restore_status=$?
  if [ "$restore_status" -ne 2 ]; then
    echo "corrupt restore returned $restore_status; expected CLI status 2" >&2
    exit 1
  fi
fi
docker run --rm --pull never --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --label "$label" \
  --mount "type=volume,source=$reject_volume,target=/restore,readonly" \
  --entrypoint python "$image" -c \
  'import pathlib,sys; sys.exit(0 if not pathlib.Path("/restore/runtime").exists() else 1)'

app=$(docker run -d --pull never --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --label "$label" \
  --mount "type=volume,source=$restored_volume,target=/var/lib/gitferry,volume-subpath=runtime" \
  "$image")
containers="$containers $app"
ready=false
attempt=0
while [ "$attempt" -lt 30 ]; do
  if response=$(docker exec "$app" python -c \
    'import json,urllib.request; print(json.dumps(json.load(urllib.request.urlopen("http://127.0.0.1:8080/readyz", timeout=2))))' 2>/dev/null); then
    case "$response" in *'"status": "ready"'*'"restoreHeld": true'*) ready=true; break ;; esac
  fi
  attempt=$((attempt + 1))
  sleep 1
done
if [ "$ready" != true ]; then
  echo "restored candidate did not report ready with restoreHeld=true" >&2
  exit 1
fi
