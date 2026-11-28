#!/usr/bin/env bash
# Shellcheck every shell script in the repository: *.sh files and files with a sh or bash
# shebang, tracked or new (untracked files that .gitignore doesn't exclude).
# CI's shellcheck job runs this; run it before pushing.
#   hack/lint.sh [shellcheck options]   check them
#   hack/lint.sh --list                 print them instead (the tests use this)
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

SHEBANG='^#!.*[/ ](ba)?sh([[:space:]]|$)'
scripts=()
while IFS= read -r -d '' f; do
  [[ -f "$f" ]] || continue
  first=""
  IFS= read -r first < "$f" || true
  if [[ "$f" == *.sh || "$first" =~ $SHEBANG ]]; then
    scripts+=("$f")
  fi
done < <(git ls-files -z --cached --others --exclude-standard)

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
