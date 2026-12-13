#!/usr/bin/env bash
# What CI's quick jobs (test, shellcheck, frozen-classes, pins) run, in one local command. Run it
# before pushing; .githooks/pre-push runs it for you once enabled (git config core.hooksPath .githooks).
#   hack/check.sh                  every check; fails if a test that CI runs was skipped
#   hack/check.sh --allow-skips    a skip (a missing tool, such as helm) is a warning instead
# DCIAB_ALLOW_SKIPS=1 does the same as --allow-skips (for the pre-push hook).
#
# Skips: CI's test job runs every test but the pin_lag ones (below), and two kinds of skip are
# expected there, so any other skip means this run tested less than CI will and fails it. Never
# counted:
#   - the Redfish mockup tests: they need DCIAB_REDFISH_MOCKUPS, and CI runs them in their own
#     job (redfish-mockups), not in the test job;
#   - tests that can't run as root (cloud sessions often are): CI runs them as a normal user.
# The usual cause of the others is a missing tool (helm, openssl, age): checked first, so the
# run fails in seconds rather than after the test suite.
#
# Cheap checks run first and the first failure stops the run. The pin_lag tests run last and
# only warn, as CI's pins job isn't a required check: after a recipe change they fail until main
# publishes the image and a follow-up PR pins it. Never hand-edit a pin to make them pass.
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

allow_skips="${DCIAB_ALLOW_SKIPS:-0}"
for arg in "$@"; do
  case "$arg" in
    --allow-skips) allow_skips=1 ;;
    -h|--help) sed -n '2,6p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "check.sh: unknown argument: $arg (try --help)" >&2; exit 2 ;;
  esac
done

step() { printf '\n== %s\n' "$*"; }
fail() { printf '\ncheck.sh: FAILED: %s\n' "$*" >&2; exit 1; }

step "tools"
python3 -c 'import jsonschema, pytest, xdist, yaml' 2>/dev/null \
  || fail "python3 lacks pytest, pytest-xdist, jsonschema or PyYAML: pip install -r requirements-dev.txt"
command -v complexipy >/dev/null || fail "complexipy isn't installed: pip install -r requirements-dev.txt"
command -v shellcheck >/dev/null || fail "shellcheck isn't installed (hack/lint.sh needs it)"
missing=()
for tool in helm openssl age age-keygen; do
  command -v "$tool" >/dev/null || missing+=("$tool")
done
if ((${#missing[@]})); then
  msg="not installed: ${missing[*]}; the tests that need them would be skipped, and CI runs them"
  ((allow_skips)) || fail "$msg. Install them, or pass --allow-skips"
  echo "warning: $msg (--allow-skips)"
fi
echo "ok"

step "CRDs pinned in bundle.lock (hack/fetch_crds.py)"
python3 hack/fetch_crds.py >/dev/null || fail "hack/fetch_crds.py couldn't fetch the CRDs"
echo "ok"

step "shellcheck (hack/lint.sh)"
hack/lint.sh || fail "hack/lint.sh: fix the shellcheck findings above"

step "schema is valid JSON Schema 2020-12"
python3 -c "import json; from jsonschema import Draft202012Validator as V; V.check_schema(json.load(open('schema/dciab.schema.json')))" \
  || fail "schema/dciab.schema.json isn't valid JSON Schema 2020-12"
echo "ok"

step "docs/CONFIG.md matches the schema (hack/gen_config_docs.py --check)"
python3 hack/gen_config_docs.py --check || fail "run python3 hack/gen_config_docs.py and commit docs/CONFIG.md"

step "docs/CLI.md matches the commands (hack/gen_cli_docs.py --check)"
python3 hack/gen_cli_docs.py --check || fail "run python3 hack/gen_cli_docs.py and commit docs/CLI.md"

step "cognitive complexity doesn't grow (hack/complexity.sh)"
hack/complexity.sh || fail "a function's cognitive complexity grew past the limit: split it (hack/complexity.sh says how)"

step "released ClusterClasses are unchanged (hack/check_frozen_classes.sh)"
# It reads the release tags and needs the full history, as CI's checkout (fetch-depth: 0) has:
# fetched in any clone, with a warning when no v* tag is there to compare against.
hack/fetch_release_tags.sh || fail "the frozen-classes check needs the full history and the release tags"
hack/check_frozen_classes.sh || fail "a released ClusterClass changed: put the change in the next revision (docs/VERSIONING.md)"

step "test suite (python3 -m pytest -n auto), without pin_lag tests, like CI's test job"
log="$(mktemp)"
trap 'rm -f "$log"' EXIT
set +e
python3 -m pytest -n auto -q -rs -m "not pin_lag" 2>&1 | tee "$log"
status="${PIPESTATUS[0]}"
set -e
((status == 0)) || fail "the test suite failed (exit $status)"

# -rs lists each skip as: SKIPPED [count] file:line: reason
allowed='needs DCIAB_REDFISH_MOCKUPS'
if ((EUID == 0)); then
  allowed+='|: runs as root$|: root reads any (folder|file)$'
fi
counted="$(grep -E '^SKIPPED ' "$log" | grep -Ev -- "$allowed" || true)"
if [[ -n "$counted" ]]; then
  echo
  echo "Skipped here, but CI runs them:"
  printf '%s\n' "$counted"
  ((allow_skips)) || fail "tests were skipped (above). Install what they need, or pass --allow-skips"
  echo "warning: tests were skipped (--allow-skips)"
fi

# Last, like CI's pins job, which ci-ok doesn't wait for: after a recipe change these fail until
# main publishes the image and a follow-up PR pins it. Warn, don't fail, and never hand-edit a pin.
# pytest exits 5 when it collects no test: no pin_lag test exists, nothing to warn about.
step "bundle.lock pins this recipe's images (warning only)"
set +e
python3 -m pytest -q -m pin_lag
pin_status=$?
set -e
if ((pin_status != 0 && pin_status != 5)); then
  echo "check.sh: warning: a pin_lag test failed (exit $pin_status). Expected after a recipe change: pin the image CI publishes on main in a follow-up PR; don't edit bundle.lock by hand to make it pass." >&2
fi

printf '\ncheck.sh: every check passed\n'
