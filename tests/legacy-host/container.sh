#!/bin/sh
set -eu

# Install tooling in the disposable container only, then require identical runtime package revisions.
apk list --installed --manifest | sort >/tmp/packages-before
apk add --no-cache gcc musl-dev strace curl openssl >/dev/null
apk list --installed --manifest | sort >/tmp/packages-after
comm -23 /tmp/packages-before /tmp/packages-after >/tmp/package-replacements
if [ -s /tmp/package-replacements ]; then
  echo "Existing runtime packages were replaced while adding test tooling" >&2
  cat /tmp/package-replacements >&2
  exit 1
fi
cc -shared -fPIC -O2 /lab/legacy-uname.c -o /tmp/legacy-uname.so -ldl
chmod a+r /tmp/legacy-uname.so

case "$1" in
stock)
  if su -s /bin/sh -c 'cd /tmp; LD_PRELOAD=/tmp/legacy-uname.so strace -f -qq       -e trace=getrandom,openat -e inject=getrandom:error=ENOSYS -o stock-trace.log       /bin/sh -ec "git init -q stock; touch stock/a; git -C stock add a"' gitferry >/tmp/stock.log 2>&1; then
    echo "Expected the stock Git to fail under injected ENOSYS" >&2
    exit 1
  fi
  grep 'unable to get random bytes for temporary file' /tmp/stock.log
  grep -q -E 'getrandom.*ENOSYS.*INJECTED' /tmp/stock-trace.log
  ;;
compat)
  su -s /bin/sh -c '/bin/sh /lab/smoke.sh' gitferry
  su -s /bin/sh -c 'cd /tmp; git init -q compat; touch compat/a; \
      LD_PRELOAD=/tmp/legacy-uname.so strace -f -qq -e trace=getrandom,openat \
      -e inject=getrandom:error=ENOSYS -o /tmp/git-add-trace.log git -C compat add a' gitferry
  grep -m1 '"/dev/urandom"' /tmp/git-add-trace.log
  su -s /bin/sh -c 'GITFERRY_LEGACY_PROBE=injected LD_PRELOAD=/tmp/legacy-uname.so       strace -f -qq -e trace=getrandom,openat,renameat2       -e inject=getrandom:error=ENOSYS -e inject=renameat2:error=ENOSYS       -o /tmp/native-trace.log /bin/sh /lab/smoke.sh' gitferry
  grep -m1 -E 'getrandom.*ENOSYS.*INJECTED' /tmp/native-trace.log
  grep -m1 '"/dev/urandom"' /tmp/native-trace.log
  grep -m1 -E 'renameat2.*ENOSYS.*INJECTED' /tmp/native-trace.log
  su -s /bin/sh -c '
    set -eu
    cd /tmp
    timeout 10 git init -q entropy-test
    printf "synthetic content\n" > entropy-test/probe
    if GITFERRY_LEGACY_ENTROPY_DENIED=1 LD_PRELOAD=/tmp/legacy-uname.so \
       timeout 10 git -C entropy-test add probe > /tmp/entropy.log 2>&1; then
      echo "Git accepted denied entropy" >&2
      exit 1
    else
      result=$?
      test "$result" -ne 124
      test "$result" -ne 137
    fi
    grep -q "unable to get random bytes for temporary file.*Permission denied" /tmp/entropy.log
    entries=$(git -C entropy-test ls-files)
    test -z "$entries"
    printf "%s\n" "Git refused unavailable entropy without indexing the file"
  ' gitferry
  ;;
*) exit 2 ;;
esac
