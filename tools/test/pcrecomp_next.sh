#!/bin/sh
# Will the next pcrecomp do? The checks that need no game files, on
# app/pcrecomp.lock's commit with today's upstream main merged into it (which,
# for a lock on main, is main). A lock on a fork's commit keeps what it adds;
# if it no longer merges, its commits have probably gone upstream, or need a
# rebase. .github/workflows/pcrecomp-next.yml runs this each week.
#
#   tools/test/pcrecomp_next.sh        # in work/pcrecomp-next; nothing else changes
set -eu
cd "$(dirname "$0")/../.."
OUT=work/pcrecomp-next
. tools/test/lib.sh

PC=$OUT/pcrecomp
locked_pcrecomp "$PC"
git -C "$PC" fetch -q --filter=blob:none "$UPSTREAM" main
locked=$(git -C "$PC" rev-parse HEAD) main=$(git -C "$PC" rev-parse FETCH_HEAD)
echo "locked: $(git -C "$PC" log -1 --format='%h %cs %s' "$locked")"
echo "main:   $(git -C "$PC" log -1 --format='%h %cs %s' "$main")"
echo "new on main: $(git -C "$PC" rev-list --count "$locked..$main") commits; ours alone: $(git -C "$PC" rev-list --count "$main..$locked")"
git -C "$PC" log --format='  %h %s' "$locked..$main" | head -40
if ! git -C "$PC" -c user.name=pcrecomp-next -c user.email=pcrecomp-next@localhost merge -q --no-edit "$main"; then
  echo "FAIL  the locked commit does not merge with upstream main:"
  git -C "$PC" diff --name-only --diff-filter=U | sed 's/^/      /'
  git -C "$PC" merge --abort
  exit 1
fi

export PCRECOMP="$PC"
step "the tools' tests" "$PY" -I tools/test/test_tools.py || :
step 'the lift driver loads' "$PY" run_lift.py --help || :
step 'the host builds and starts' tools/test/host_build.sh "$OUT/host" || :
finish
