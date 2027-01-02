#!/bin/sh
set -eu

if [ "$#" -ne 2 ]; then
  echo "Usage: $0 STOCK_LOCAL_IMAGE COMPATIBILITY_LOCAL_IMAGE" >&2
  exit 2
fi
root=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
stock=$(docker image inspect --format '{{.Id}}' "$1")
compat=$(docker image inspect --format '{{.Id}}' "$2")
test "$stock" != "$compat"
test "$(docker image inspect --format '{{index .Config.Labels "org.gitferry.git.csprng"}}' "$compat")" = urandom
test "$(docker image inspect --format '{{.Config.User}}' "$compat")" = 10001:10001
printf 'stock_image=%s\ncompatibility_image=%s\n' "$stock" "$compat"

docker run --rm --user 0:0 -v "$root:/lab:ro" --entrypoint /bin/sh "$stock" /lab/container.sh stock
docker run --rm --user 0:0 -v "$root:/lab:ro" --entrypoint /bin/sh "$compat" /lab/container.sh compat

# An unreadable device fixture exercises failure rather than a weak fallback. It is
# visible only inside this disposable container and never replaces host entropy.
entropy=$(mktemp -d)
trap 'rm -rf "$entropy"' EXIT
trap 'exit 130' HUP INT TERM
: > "$entropy/unavailable"
chmod 000 "$entropy/unavailable"
docker run --rm --pull never --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --user 10001:10001 \
  --tmpfs /tmp:rw,noexec,nosuid,nodev,size=16m,mode=1700,uid=10001,gid=10001 \
  --mount "type=bind,source=$entropy/unavailable,target=/dev/urandom,readonly" \
  --entrypoint /bin/sh "$compat" -eu -c '
    timeout 10 git init -q /tmp/entropy-test
    printf "synthetic content\n" > /tmp/entropy-test/probe
    if timeout 10 git -C /tmp/entropy-test add probe > /tmp/entropy.log 2>&1; then
      echo "Git accepted unavailable entropy" >&2
      exit 1
    else
      result=$?
      test "$result" -ne 124
      test "$result" -ne 137
    fi
    grep -q "unable to get random bytes for temporary file" /tmp/entropy.log
    entries=$(git -C /tmp/entropy-test ls-files)
    test -z "$entries"
    printf "%s\n" "Git refused unavailable entropy without indexing the file"
  '
