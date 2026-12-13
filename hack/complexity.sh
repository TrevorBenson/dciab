#!/usr/bin/env bash
# The cognitive-complexity ratchet (complexipy, pinned in requirements-dev.txt). A function may
# score at most LIMIT, except those listed in complexipy-snapshot.json, which held more when the
# ratchet started (before r1alpha1) and may not get worse. A listed function that improves is
# lowered in the snapshot by the next --update; one that drops to LIMIT or below leaves it.
#
#   hack/complexity.sh            check (CI's test job and hack/check.sh run this)
#   hack/complexity.sh --update   rewrite the snapshot after making functions simpler
#
# Over the limit? Split the function: one step or decision per helper. Don't add to the
# snapshot to get a change through: it only shrinks.
set -euo pipefail
cd "$(dirname "$0")/.."
LIMIT=25
PATHS=(lib build hack)
want="$(grep -oP '^complexipy==\K\S+' requirements-dev.txt)"
have="$(complexipy --version | awk '{print $NF}')"
[[ "$have" == "$want" ]] || { echo "hack/complexity.sh: complexipy $have, want $want (pip install -r requirements-dev.txt)" >&2; exit 2; }
if [[ "${1:-}" == --update ]]; then
  before="$(python3 -c 'import json; print(sum(len(f["functions"]) for f in json.load(open("complexipy-snapshot.json"))))')"
  cp complexipy-snapshot.json complexipy-snapshot.json.old
  complexipy "${PATHS[@]}" --max-complexity-allowed "$LIMIT" --snapshot-create -q >/dev/null
  if ! python3 hack/complexity_snapshot.py complexipy-snapshot.json.old complexipy-snapshot.json; then
    mv complexipy-snapshot.json.old complexipy-snapshot.json
    exit 1
  fi
  rm -f complexipy-snapshot.json.old
  after="$(python3 -c 'import json; print(sum(len(f["functions"]) for f in json.load(open("complexipy-snapshot.json"))))')"
  echo "complexipy-snapshot.json: $before -> $after functions over $LIMIT"
  exit 0
fi
# The snapshot itself only shrinks: compared with main's when main can be fetched.
if base="$(git fetch -q --depth=1 origin main 2>/dev/null && git show FETCH_HEAD:complexipy-snapshot.json 2>/dev/null)"; then
  tmp="$(mktemp)"; trap 'rm -f "$tmp"' EXIT
  printf '%s\n' "$base" > "$tmp"
  python3 hack/complexity_snapshot.py "$tmp" complexipy-snapshot.json
else
  echo "hack/complexity.sh: couldn't read main's complexipy-snapshot.json; not comparing the snapshot with it" >&2
fi
complexipy "${PATHS[@]}" --max-complexity-allowed "$LIMIT" -q --color no || {
  echo "hack/complexity.sh: over $LIMIT, or worse than complexipy-snapshot.json: split the function" >&2
  exit 1
}
echo "ok: no function over $LIMIT outside complexipy-snapshot.json, and none there got worse"
