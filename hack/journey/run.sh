#!/usr/bin/env bash
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-29
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Plays the steps that a new user follows with one engine, as written, and
#              reports what each one gave and how long it took. A step that fails is a
#              result, not a reason to stop: only this script failing fails the job.
#              Usage: run.sh knative|keda
set -uo pipefail

steps=$(cd "$(dirname "$0")/$1" && pwd) || exit 1
shopt -s nullglob
files=("$steps"/[0-9]*.sh)
[ ${#files[@]} -gt 0 ] || { echo "::error::no step in $steps"; exit 1; }

# A home of its own: nothing comes from the machine, as on the computer of a new user.
work=$(mktemp -d)
export HOME="$work/home"
mkdir -p "$HOME" "$work/dir"
cd "$work/dir" || exit 1

for file in "${files[@]}"; do
  name=$(basename "$file" .sh)
  echo
  echo "=== $name"
  sed -n 1p "$file"
  start=$SECONDS
  timeout --kill-after=10 540 bash -x "$file" </dev/null
  code=$?
  echo "::notice::$1/$name: exit $code, $((SECONDS - start))s"
done
