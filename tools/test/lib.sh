# shellcheck shell=sh
# Shared by pcrecomp_next.sh and release_check.sh (the same file in each
# recomp's repository): sourced, with OUT set, from the repository's top.
UPSTREAM=https://github.com/sp00nznet/pcrecomp
PY=${PYTHON:-.venv/bin/python}
[ -x "$PY" ] || { echo "no $PY: uv venv .venv && uv pip install --python .venv/bin/python -r requirements.txt (or set PYTHON)" >&2; exit 2; }
PY=$(cd "$(dirname "$PY")" && pwd)/$(basename "$PY")
mkdir -p "$OUT/logs"
OUT=$(cd "$OUT" && pwd)
rm -f "$OUT"/logs/*.log
steps=0 failed=0

# locked_pcrecomp DIR: app/pcrecomp.lock's commit, checked out clean in DIR.
locked_pcrecomp() {
  _repo=$(sed -n 's/^repository=//p' app/pcrecomp.lock)
  _ref=$(sed -n 's/^ref=//p' app/pcrecomp.lock)
  [ -d "$1/.git" ] || git init -q "$1"
  git -C "$1" cat-file -e "$_ref^{commit}" 2>/dev/null ||
    git -C "$1" fetch -q --filter=blob:none "https://github.com/$_repo" "$_ref"
  git -C "$1" -c advice.detachedHead=false checkout -q --force --detach "$_ref"
  git -C "$1" clean -qfdx
}

# step NAME COMMAND...: run it, its output in a log; one line says how it went,
# and a failure shows the log's end. The steps after it still run.
step() {
  _name=$1; shift
  steps=$((steps + 1))
  _log=$OUT/logs/$(printf %02d "$steps").log
  _t=$(date +%s)
  if "$@" > "$_log" 2>&1; then
    printf 'ok    %-34s %4d s\n' "$_name" $(($(date +%s) - _t))
    return 0
  fi
  failed=$((failed + 1))
  printf 'FAIL  %-34s %4d s  %s\n' "$_name" $(($(date +%s) - _t)) "$_log"
  tail -25 "$_log" | sed 's/^/      /'
  return 1
}

# finish: the tally, and the exit code.
finish() {
  echo "$((steps - failed)) of $steps passed"
  [ "$failed" = 0 ] && exit 0
  exit 1
}
