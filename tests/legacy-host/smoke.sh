#!/bin/sh
set -eu
umask 077
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"
[ "$(id -u)" = 10001 ]
if [ "${GITFERRY_LEGACY_PROBE:-}" = injected ]; then
  test "$(uname -r)" = "3.10.108"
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
