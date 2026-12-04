#!/usr/bin/env bash
# Checks that every credential a lab job uses reached it: each named environment variable is
# set and not empty. Names each missing one (an Actions error), never prints a value. Each lab
# job runs it right after .github/actions/lab-pve, before any step that uses the lab, with the
# job's credentials in its environment (the janitor token only on this step and Clean up).
#
#   hack/lab/check-credentials.sh NAME...
set -euo pipefail
(( $# )) || { echo "usage: hack/lab/check-credentials.sh NAME..." >&2; exit 2; }
missing=()
for name in "$@"; do
  [[ "$name" =~ ^[A-Z_][A-Z0-9_]*$ ]] || { echo "check-credentials: '$name' isn't an environment variable name" >&2; exit 2; }
  [[ -n "${!name:-}" ]] || missing+=("$name")
done
if (( ${#missing[@]} )); then
  for name in "${missing[@]}"; do
    echo "::error::$name is empty. Check that it is a secret (PVE_URL and PVE_TLS_FINGERPRINT: a variable) of this job's environment (lab-write, hack/lab/README.md) under that exact name, and that the caller sets secrets: inherit."
  done
  exit 1
fi
echo "every credential this job uses is set: $*"
