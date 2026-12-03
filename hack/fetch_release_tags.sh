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

# Never waits on a person or a dead link (a pre-push hook mustn't hang): no password or
# passphrase prompt, a 10-second SSH connect timeout (added to the ssh command git would use),
# and a bound on the whole fetch where timeout(1) exists. DCIAB_FETCH_TAGS_TIMEOUT sets the tag
# fetch's bound (seconds).
# A GIT_SSH wrapper (with no GIT_SSH_COMMAND or core.sshCommand) is left alone: setting
# GIT_SSH_COMMAND would override it, and a wrapper may not take ssh's options.
ssh_cmd="${GIT_SSH_COMMAND:-$(git config --get core.sshCommand || true)}"
ssh_env=()
if [[ -n "$ssh_cmd" || -z "${GIT_SSH:-}" ]]; then
  ssh_env=(GIT_SSH_COMMAND="${ssh_cmd:-ssh} -o BatchMode=yes -o ConnectTimeout=10")
fi
fetch() {   # fetch SECONDS ARGS...: git fetch ARGS, non-interactive and bounded
  local seconds="$1"; shift
  local bound=()
  if command -v timeout >/dev/null; then bound=(timeout "$seconds"); fi
  # Empty arrays, safely in bash 3.2 too.
  env GIT_TERMINAL_PROMPT=0 ${ssh_env[@]+"${ssh_env[@]}"} ${bound[@]+"${bound[@]}"} git fetch --quiet "$@"
}

if [[ "$(git rev-parse --is-shallow-repository)" == true ]]; then
  echo "shallow clone: fetching the full history and tags"
  if ! fetch 300 --unshallow --tags; then
    echo "fetch_release_tags.sh: git fetch --unshallow --tags failed; the check needs the full history" >&2
    exit 1
  fi
elif [[ -z "$(git remote)" ]] || ! fetch "${DCIAB_FETCH_TAGS_TIMEOUT:-30}" --tags 2>/dev/null; then
  # With no remote, git fetch does nothing and succeeds: say so too.
  echo "warning: git fetch --tags failed (offline, timed out, or no remote): the release tags here may be out of date" >&2
fi

if [[ -z "$(git tag --list 'v*' | head -n 1)" ]]; then
  echo "warning: no v* tag in this clone, so the frozen-classes check sees no release. Expected until" \
       "the first release is tagged; in a fork, fetch the main repository's tags (git fetch --tags <its URL>)." >&2
fi
