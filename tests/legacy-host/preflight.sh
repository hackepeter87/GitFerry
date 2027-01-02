#!/bin/sh
set -eu

if [ "$#" -ne 1 ] || [ -z "$1" ]; then
  echo "usage: $0 IMAGE_ID" >&2
  exit 2
fi
image_id=$1
actual_id=$(docker image inspect --format '{{.Id}}' "$image_id")
if [ "$actual_id" != "$image_id" ]; then
  echo "requested image reference did not resolve to the supplied image ID" >&2
  exit 1
fi
docker image inspect --format 'image={{.Id}} version={{index .Config.Labels "org.opencontainers.image.version"}} platform={{.Os}}/{{.Architecture}}' "$actual_id"
docker run --rm --network none --entrypoint /bin/sh "$actual_id" -ec '
  umask 077
  work=$(mktemp -d)
  trap '\''rm -rf "$work"'\'' 0 HUP INT TERM
  printf "kernel=%s arch=%s\n" "$(uname -r)" "$(uname -m)"
  python -c '\''import os, ssl; assert len(os.urandom(32)) == 32; assert len(ssl.RAND_bytes(32)) == 32; print("Python and OpenSSL random sources: passed")'\''
  cd "$work"
  git --version
  git init -q probe
  printf "synthetic preflight\n" > probe/check.txt
  git -C probe add check.txt
  git -C probe -c user.name=GitFerry-preflight -c user.email=preflight@example.invalid commit -qm check
  git -C probe status --short
  echo "Git temporary-file and commit check: passed"
'
