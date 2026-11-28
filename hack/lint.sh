#!/usr/bin/env bash
# Shellcheck every tracked shell script: *.sh files and files with a sh or bash shebang.
# CI's shellcheck job runs this; run it before pushing. Extra arguments go to shellcheck;
# --list prints the scripts instead (the tests use it).
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

scripts=()
while IFS= read -r -d '' f; do
  [[ -f "$f" ]] || continue
  if [[ "$f" == *.sh ]] || head -n 1 "$f" | grep -qE '^#!.*[/ ](ba)?sh([[:space:]]|$)'; then
    scripts+=("$f")
  fi
done < <(git ls-files -z)

if ((${#scripts[@]} == 0)); then
  echo "lint.sh: no shell scripts found" >&2
  exit 1
fi

if [[ "${1:-}" == --list ]]; then
  printf '%s\n' "${scripts[@]}"
  exit 0
fi

echo "shellcheck: ${#scripts[@]} scripts"
shellcheck "$@" "${scripts[@]}"
