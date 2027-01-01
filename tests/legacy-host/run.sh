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
