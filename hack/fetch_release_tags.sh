#!/usr/bin/env bash
# Gets the history and release tags hack/check_frozen_classes.sh reads, in any clone (#342):
# a shallow clone is unshallowed, and every clone fetches its remote's tags. Without them the
# check finds no GA release and passes, whatever changed. hack/check.sh runs this before it.
#   hack/fetch_release_tags.sh
# Fails only when a shallow clone can't be unshallowed (the check can't run on part of the
# history). A failed tag fetch (offline, no remote) or a clone with no v* tag at all (a fork
# or a --no-tags clone, or no release tagged yet) is a warning: the check can't see releases.
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

if [[ "$(git rev-parse --is-shallow-repository)" == true ]]; then
  echo "shallow clone: fetching the full history and tags"
  if ! git fetch --quiet --unshallow --tags; then
    echo "fetch_release_tags.sh: git fetch --unshallow --tags failed; the check needs the full history" >&2
    exit 1
  fi
elif [[ -z "$(git remote)" ]] || ! git fetch --quiet --tags 2>/dev/null; then
  # With no remote, git fetch does nothing and succeeds: say so too.
  echo "warning: git fetch --tags failed (offline, or no remote): the release tags here may be out of date" >&2
fi

if [[ -z "$(git tag --list 'v*' | head -n 1)" ]]; then
  echo "warning: no v* tag in this clone, so the frozen-classes check sees no release. Expected until" \
       "the first release is tagged; in a fork, fetch the main repository's tags (git fetch --tags <its URL>)." >&2
fi
