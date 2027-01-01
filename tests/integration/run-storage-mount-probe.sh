#!/bin/sh
set -eu

root=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd)
image=${1:?pass the immutable local image ID of an existing GitFerry OCI build}
if ! printf '%s\n' "$image" | grep -Eq '^sha256:[a-f0-9]{64}$'; then
  echo "specify a local GitFerry image ID as sha256:<64 lowercase hex characters>" >&2
  exit 2
fi
docker image inspect "$image" >/dev/null
project="gitferry-it-storage-mount-$(date +%s)-$$"
docker run --rm --pull never --network none --read-only --cap-drop ALL \
  --user 10001:10001 --security-opt no-new-privileges \
  --label "gitferry.integration.project=$project" \
  --tmpfs /probe-state:rw,nosuid,nodev,noexec,size=16m,mode=0700,uid=10001,gid=10001 \
  --tmpfs /probe-data:rw,nosuid,nodev,noexec,size=16m,mode=0700,uid=10001,gid=10001 \
  --tmpfs /probe-seed:rw,nosuid,nodev,noexec,size=64m,mode=0700,uid=10001,gid=10001 \
  --mount "type=bind,source=$root/backend/src,target=/probe-source,readonly" \
  --mount "type=bind,source=$root/tests/integration/storage_mount_probe.py,target=/storage-probe.py,readonly" \
  --env PYTHONPATH=/probe-source --entrypoint python "$image" /storage-probe.py
