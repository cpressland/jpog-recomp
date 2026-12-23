#!/bin/sh
# Before a tag: this checkout, with the pcrecomp app/pcrecomp.lock names, built
# from the game's DLLs and tested, headless. Needs the game, so no CI can do it.
#
#   tools/test/release_check.sh GAME
#
# GAME: the game folder (it is only read). The engine's DLLs are lifted, not
# SimJP.exe, which these tests do without: play the game itself by hand.
# Everything goes in work/release-check, with each step's log in logs/. Exits 0
# only if every step passed.
set -eu
case ${1:-} in ''|-h|--help) sed -n '2,/^set -eu/{/^set -eu/d;p;}' "$0"; exit 2;; esac
GAME=$(cd "$1" && pwd)
cd "$(dirname "$0")/../.."
OUT=work/release-check
. tools/test/lib.sh
echo "$(git log -1 --format="%h %s")$([ -z "$(git status --porcelain)" ] || echo " (and changes not committed)")"
locked_pcrecomp "$OUT/pcrecomp"
export PCRECOMP="$OUT/pcrecomp"

step "the tools' tests" "$PY" -I tools/test/test_tools.py || :
step "the host on no lifted code" tools/test/host_build.sh "$OUT/host-build" || :
DLLS=$("$PY" -c 'import sys; sys.path.insert(0, "tools/gen"); import modules; print(*(m[0] for m in modules.MODULES if m[0] != "simjp"))')
# shellcheck disable=SC2086
step 'analysis' "$PY" -I tools/gen/analyse.py "$GAME" "$OUT/analysis" $DLLS || finish
step 'lift' "$PY" -I run_lift.py --work "$OUT/analysis" --out "$OUT/gen" --modules "$(echo "$DLLS" | tr ' ' ,)" || finish
step 'configure' cmake -G Ninja -S . -B "$OUT/build" -DPCRECOMP="$PCRECOMP" -DGEN_DIR="$OUT/gen" || finish
step 'compile' cmake --build "$OUT/build" || finish

HOST=$OUT/build/jpog
step 'the selftest' "$HOST" --game "$GAME" --selftest || :
step 'the park' "$PY" tools/test/park.py "$HOST" "$GAME" || :
step 'every dialog' "$PY" tools/test/gui.py "$HOST" "$GAME" --locales || :
step 'the terrain' "$PY" tools/test/terrain.py "$HOST" "$GAME" || :
step 'every model' "$PY" tools/test/models.py "$HOST" "$GAME" "$OUT/models" || :
finish
