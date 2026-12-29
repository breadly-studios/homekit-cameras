#!/bin/sh
# Pairs with an older version and checks that this one keeps the pairing, the
# cameras and their numbers. Usage: tests/upgrade_check.sh [older commit or tag]
# The older version gets its own copy of the libraries from its own lockfile.
set -eu
cd "$(dirname "$0")/.."
old_ref="${1:-origin/main}"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir "$work/old" "$work/run"
git archive "$old_ref" | tar -x -C "$work/old"
(cd "$work/old" && uv sync -q --frozen)
# Both versions are driven by the tests of this one.
rm -rf "$work/old/tests"
cp -r tests "$work/old/tests"

step() { # version, label, recording
    folder=$PWD
    [ "$1" = new ] || folder="$work/old"
    (cd "$folder" && uv run --no-sync python tests/upgrade_step.py "$work/run" "$2" "$3") \
        >"$work/log" 2>&1 || {
        cat "$work/log"
        exit 1
    }
    tail -n 1 "$work/log"
}
step old "old version ($old_ref), recording on" on
step new "new version, recording on" on
step new "new version, recording off" off
step new "new version, recording off again" off
step new "new version, recording back on" on
step new "new version, recording off once more" off
echo "ok"
