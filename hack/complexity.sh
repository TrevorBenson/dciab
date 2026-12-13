#!/usr/bin/env bash
# The cognitive-complexity ratchet (complexipy, pinned in requirements-dev.txt). A function may
# score at most LIMIT, except those listed in complexipy-snapshot.json, which held more when the
# ratchet started (before r1alpha1) and may not get worse. The snapshot itself only shrinks.
#
#   hack/complexity.sh            check (CI's test job and hack/check.sh run this); changes nothing
#   hack/complexity.sh --update   lower the snapshot after making functions simpler, then commit it
#
# Over the limit? Split the function: one step or decision per helper. A listed function is
# known by its file and name, so moving or renaming it counts as a new function: split it below
# LIMIT first. tests/ is left out on purpose: test fakes may be long and flat.
set -euo pipefail
cd "$(dirname "$0")/.."
LIMIT=25
PATHS=(lib build hack addons)
SNAP=complexipy-snapshot.json
want="$(grep -oP '^complexipy==\K\S+' requirements-dev.txt)"
have="$(complexipy --version | awk '{print $NF}')"
[[ "$have" == "$want" ]] || { echo "hack/complexity.sh: complexipy $have, want $want (pip install -r requirements-dev.txt)" >&2; exit 2; }
count() { python3 -c 'import json, sys; print(sum(len(f["functions"]) for f in json.load(open(sys.argv[1]))))' "$1"; }
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT

if [[ "${1:-}" == --update ]]; then
  cp "$SNAP" "$tmp/old.json"
  complexipy "${PATHS[@]}" --max-complexity-allowed "$LIMIT" --snapshot-create -q >/dev/null
  if ! python3 hack/complexity_snapshot.py "$tmp/old.json" "$SNAP"; then
    cp "$tmp/old.json" "$SNAP"
    exit 1
  fi
  echo "$SNAP: $(count "$tmp/old.json") -> $(count "$SNAP") functions over $LIMIT; commit it"
  exit 0
fi

# The snapshot only shrinks: compared with main's at the merge base (main's tip when the
# history is too short to find one). Never prompts or hangs a pre-push hook, never makes a
# full clone shallow, and leaves FETCH_HEAD alone.
depth=(); [[ "$(git rev-parse --is-shallow-repository)" == true ]] && depth=(--depth=1)
if GIT_TERMINAL_PROMPT=0 GIT_SSH_COMMAND="${GIT_SSH_COMMAND:-ssh -o BatchMode=yes}" \
    timeout 60 git fetch -q --no-write-fetch-head "${depth[@]}" origin +refs/heads/main:refs/remotes/origin/main 2>/dev/null \
    && base="$(git merge-base HEAD origin/main 2>/dev/null || git rev-parse origin/main)" \
    && git show "$base:$SNAP" > "$tmp/main.json" 2>/dev/null; then
  python3 hack/complexity_snapshot.py "$tmp/main.json" "$SNAP"
elif [[ "${CI:-}" == true ]] && git cat-file -e "origin/main:$SNAP" 2>/dev/null; then
  echo "hack/complexity.sh: couldn't compare $SNAP with main's" >&2
  exit 1
else
  echo "hack/complexity.sh: couldn't read main's $SNAP; not comparing the snapshot with it" >&2
fi

# complexipy lowers or drops entries in the snapshot when functions improve: a check must not
# change files, so put it back and say how to record the improvement.
cp "$SNAP" "$tmp/snap.json"
rc=0
complexipy "${PATHS[@]}" --max-complexity-allowed "$LIMIT" --failed --color no || rc=$?
if ! cmp -s "$SNAP" "$tmp/snap.json"; then
  cp "$tmp/snap.json" "$SNAP"
  if (( rc == 0 )); then
    echo "hack/complexity.sh: functions in $SNAP got simpler: run hack/complexity.sh --update and commit $SNAP" >&2
    exit 1
  fi
fi
if (( rc != 0 )); then
  echo "hack/complexity.sh: a function is over $LIMIT, or worse than $SNAP (above): split it" >&2
  exit 1
fi
echo "ok: no function over $LIMIT outside $SNAP, and none there got worse"
