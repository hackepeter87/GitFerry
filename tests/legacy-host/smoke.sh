#!/bin/sh
set -eu
umask 077
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"
[ "$(id -u)" = 10001 ]
if [ "${GITFERRY_LEGACY_PROBE:-}" = injected ]; then
  test "$(uname -r)" = "3.10.108"
  printf 'reported_kernel=%s arch=%s\n' "$(uname -r)" "$(uname -m)"
fi
git --version
python - <<'PY'
import os
import ssl
assert len(os.urandom(32)) == len(ssl.RAND_bytes(32)) == 32
print("Python and OpenSSL entropy available")
PY
git init -q -b main source
printf 'local test content\n' > source/example.txt
git -C source add example.txt
git -C source -c user.email=synthetic@example.invalid -c user.name=Synthetic commit -qm first
git -C source bundle create "$work/selected.bundle" --all
git -C source bundle verify "$work/selected.bundle"
git clone -q "$work/selected.bundle" bundled
cmp source/example.txt bundled/example.txt
GITFERRY_SMOKE_WORK="$work" python - <<'PY'
import hashlib
import os
from pathlib import Path
import subprocess

from gitferry.application_package import PackageError, write_package
from gitferry.git_bundle import import_git_bundle
from gitferry.package_archive import _publish_file, receive_package_archive, write_package_archive

root = Path(os.environ["GITFERRY_SMOKE_WORK"])
os.chdir("/app")
bundle = root / "selected.bundle"
bundle_bytes = bundle.read_bytes()
bundle_inbox = root / "bundle-inbox"
bundle_inbox.mkdir()
staged_bundle = bundle_inbox / "selected.bundle.staging"
staged_bundle.write_bytes(bundle_bytes)
received_bundle = bundle_inbox / "selected.bundle"
_publish_file(staged_bundle, received_bundle)
assert not staged_bundle.exists()
bundle_imports = root / "bundle-imports"
bundle_imports.mkdir()
imported = import_git_bundle(
    bundle_inbox,
    "selected.bundle",
    hashlib.sha256(bundle_bytes).hexdigest(),
    len(bundle_bytes),
    bundle_imports,
    "selected.git",
)
assert imported.size == len(bundle_bytes)
assert imported.sha256 == hashlib.sha256(bundle_bytes).hexdigest()
refs = subprocess.check_output(
    ["git", "--git-dir", str(imported.destination), "show-ref"], text=True
)
assert "refs/heads/main" in refs
content = subprocess.check_output(
    ["git", "--git-dir", str(imported.destination), "show", "refs/heads/main:example.txt"]
)
assert content == b"local test content\n"
print("Verified bundle published by hardlink and imported offline with expected ref and bytes")

occupied_bundle = bundle_inbox / "occupied.bundle"
occupied_bundle.write_bytes(b"existing synthetic inbox bundle")
inbox_sentinel = bundle_inbox / "keep.txt"
inbox_sentinel.write_bytes(b"existing synthetic inbox data")
occupied_staging = bundle_inbox / "replacement.staging"
occupied_staging.write_bytes(bundle_bytes)
try:
    _publish_file(occupied_staging, occupied_bundle)
except PackageError:
    pass
else:
    raise SystemExit("file publication unexpectedly replaced an occupied receiver inbox")
assert occupied_bundle.read_bytes() == b"existing synthetic inbox bundle"
assert inbox_sentinel.read_bytes() == b"existing synthetic inbox data"
assert occupied_staging.read_bytes() == bundle_bytes
occupied_staging.unlink()
print("Occupied receiver inbox stayed unchanged")

source = root / "package-source"
source.mkdir()
payload = b"synthetic legacy publication probe"
document = {
    "format": "gitferry.application-package",
    "schema_version": 1,
    "package_id": "legacy-publication-probe",
    "transfer_round_id": "legacy-publication-round",
    "producer_version": "0.5.0rc2",
    "created_at": "2027-01-02T00:00:00Z",
    "mode": "first-import",
    "sender": {"instance_key": "source", "installation_marker": "synthetic-source"},
    "recipient": {"instance_key": "target", "installation_marker": "synthetic-target"},
    "repositories": [{
        "origin": {"instance_key": "source", "global_id": "1"},
        "repository": "synthetic/selected",
        "organization": {
            "origin": {"instance_key": "source", "global_id": "2"},
            "name": "synthetic",
        },
        "teams": [],
        "bundle": {
            "path": "bundles/selected.bundle",
            "size": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
        },
    }],
    "realms": [],
    "metadata": None,
    "inventory_complete": False,
    "limitations": ["Synthetic host-compatibility check; no writes are authorized."],
    "deletion_semantics": "absence-does-not-delete",
}
(source / "bundles").mkdir()
(source / "bundles/selected.bundle").write_bytes(payload)
write_package(source, document)
archive = root / "selected-package.zip"
write_package_archive(source, archive)

empty_target = root / "received-empty"
if os.getenv("GITFERRY_LEGACY_PROBE") == "injected":
    try:
        receive_package_archive(archive, empty_target)
    except PackageError:
        pass
    else:
        raise SystemExit("receipt unexpectedly published while renameat2 returned ENOSYS")
    assert not empty_target.exists()
    assert not list(root.glob(".received-empty.*"))
    print("Injected renameat2 ENOSYS: empty-target receipt failed closed with staging cleaned")
else:
    received = receive_package_archive(archive, empty_target)
    assert (received.directory / "bundles/selected.bundle").read_bytes() == payload
    print("Package receipt published into a new target")

occupied = root / "received-occupied"
occupied.mkdir()
sentinel = occupied / "keep.txt"
sentinel.write_bytes(b"existing synthetic target data")
try:
    receive_package_archive(archive, occupied)
except PackageError:
    pass
else:
    raise SystemExit("receipt unexpectedly replaced an occupied target")
assert sentinel.read_bytes() == b"existing synthetic target data"
assert not list(root.glob(".received-occupied.*"))
print("Package receipt refused the occupied target and preserved its existing data")
PY
mkdir serve
git clone -q --bare bundled serve/selected.git
git -C serve/selected.git update-server-info
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj '/CN=localhost' \
  -addext 'subjectAltName=DNS:localhost' -keyout tls.key -out tls.crt > /dev/null 2>&1
python /lab/https-fixture.py "$work/serve" "$work/tls.crt" "$work/tls.key" > https.log 2>&1 &
tls_pid=$!
trap 'kill "$tls_pid" 2>/dev/null || true; rm -rf "$work"' EXIT
for i in $(seq 1 50); do
  if curl --silent --fail --cacert tls.crt https://localhost:8443/selected.git/info/refs > /dev/null; then break; fi
  sleep .2
done
if git ls-remote https://localhost:8443/selected.git > rejected.log 2>&1; then
  printf '%s\n' 'Unexpected untrusted TLS success' >&2
  exit 1
fi
grep -i 'certificate' rejected.log
git -c http.sslCAInfo="$work/tls.crt" clone -q https://localhost:8443/selected.git from-https
cmp source/example.txt from-https/example.txt
printf '%s\n' 'Git commit, bundle verification and clone; verified HTTPS clone and untrusted TLS refused'
export GITFERRY_HOST=127.0.0.1
export GITFERRY_STATE_DB="$work/state/state.sqlite3"
export GITFERRY_PACKAGE_DIR="$work/packages"
export GITFERRY_WORK_DIR="$work/transfer"
for start in 1 2; do
  python -m gitferry.server > app.log 2>&1 &
  app_pid=$!
  trap 'kill "$app_pid" "$tls_pid" 2>/dev/null || true; rm -rf "$work"' EXIT
  ready=
  for i in $(seq 1 40); do
    if python -m gitferry.healthcheck; then ready=yes; break; fi
    if ! kill -0 "$app_pid" 2>/dev/null; then cat app.log >&2; exit 1; fi
    sleep .25
  done
  test "$ready" = yes
  if [ "$start" = 1 ]; then
    python -c 'import os; from gitferry.state_store import StateStore; StateStore(os.environ["GITFERRY_STATE_DB"]).register_instance("legacy-probe", "Synthetic", "https://legacy.invalid", "synthetic-install")'
  else
    python -c 'import os; from gitferry.state_store import StateStore; assert StateStore(os.environ["GITFERRY_STATE_DB"]).get_instance("legacy-probe").installation_marker == "synthetic-install"'
  fi
  kill "$app_pid"
  wait "$app_pid" || true
done
printf '%s\n' 'OCI application ready and persistent state recovered after restart as UID 10001'
