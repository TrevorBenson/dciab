#!/usr/bin/env bash
# Prints heavy=true or heavy=false for ci.yml's changes job (#305): false only for a pull
# request whose every changed file is documentation, so its jobs that don't test docs skip.
# Every push and dispatch is heavy, and so is anything this can't tell.
#   hack/ci/changes.sh <event> [<from> <to>]   files changed from..to; default HEAD^1 HEAD (a PR's
#                                              merge commit against its base, fetch-depth: 2)
#   hack/ci/changes.sh --docs <path>...         print the paths that count as docs (the tests use this)
set -euo pipefail

# Docs: the top-level pages, docs/, handoff/, and a README.md elsewhere, except under the folders
# whose READMEs ship in charts (charts/, addons/) or sit next to code and CI (the others).
is_docs() {
  case "$1" in
    README.md | CONTRIBUTING.md | CLAUDE.md | docs/* | handoff/*) return 0 ;;
    .github/* | tests/* | hack/* | lib/* | charts/* | addons/* | schema/*) return 1 ;;
    */README.md) return 0 ;;
  esac
  return 1
}

if [[ "${1:-}" == --docs ]]; then
  shift
  for path in "$@"; do
    if is_docs "$path"; then printf '%s\n' "$path"; fi
  done
  exit 0
fi

event="${1:?usage: hack/ci/changes.sh <event> [<from> <to>]}"
from="${2:-HEAD^1}" to="${3:-HEAD}"

heavy() { echo "heavy=true"; echo "heavy: $*" >&2; exit 0; }

[[ "$event" == pull_request ]] || heavy "a $event event runs every job"
list="$(mktemp)"
trap 'rm -f "$list"' EXIT
git diff --no-renames --name-only -z "$from" "$to" > "$list" || heavy "git diff $from $to failed"
files=()
while IFS= read -r -d '' f; do
  files+=("$f")
done < "$list"
((${#files[@]})) || heavy "no changed files found"
for f in "${files[@]}"; do
  # %q: a file name can hold spaces, newlines or escapes; print it as one quoted word.
  is_docs "$f" || heavy "$(printf '%q' "$f") isn't docs"
done
echo "heavy=false"
echo "docs only: ${#files[@]} files; the jobs that don't test docs skip" >&2
