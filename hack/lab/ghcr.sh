#!/usr/bin/env bash
# GHCR helpers for the lab publish workflows (source this file; it defines functions only).
#
# Every read, login and push uses one auth file of this job's own, $GHCR_AUTH (default
# $RUNNER_TEMP/ghcr-auth.json, which the runner empties after the job), and never a saved
# login: a login left by an earlier job holds a GITHUB_TOKEN that expired with that job, and
# GHCR refuses it even for a public package (#299). skopeo, oras and podman all read the same
# file (skopeo/podman --authfile, oras --registry-config).
#
#   ghcr_login              log in to ghcr.io with this job's GH_TOKEN (and GITHUB_ACTOR)
#   ghcr_has image|artifact REF
#                           0: REF is published; 1: it isn't (no such tag or package);
#                           2: can't tell (any other failure), with the registry's message
#   ghcr_forget_root        drop any ghcr.io login root saved (run before root pulls anything)
#   ghcr_logout             remove this job's auth file, and root's saved login

ghcr_auth() { echo "${GHCR_AUTH:-${RUNNER_TEMP:?RUNNER_TEMP is not set}/ghcr-auth.json}"; }

ghcr_login() {
  local auth
  auth="$(ghcr_auth)" || return 1
  : "${GH_TOKEN:?GH_TOKEN is not set}" "${GITHUB_ACTOR:?GITHUB_ACTOR is not set}"
  (umask 077 && echo '{}' > "$auth") || return 1
  printf '%s\n' "$GH_TOKEN" | skopeo login --authfile "$auth" -u "$GITHUB_ACTOR" --password-stdin ghcr.io >/dev/null \
    || { echo "lab: can't log in to ghcr.io as $GITHUB_ACTOR" >&2; return 1; }
}

# What GHCR (through skopeo or oras) says when a tag or a package doesn't exist. Anything else,
# an expired token ("unauthorized", "denied") or the network, is "can't tell", never "absent".
GHCR_ABSENT='manifest unknown|name unknown|: not found'

ghcr_has() {
  local kind="${1:?image or artifact}" ref="${2:?ref}" auth err rc=0
  auth="$(ghcr_auth)" || return 2
  [[ -s "$auth" ]] || { echo "lab: no GHCR login for this job ($auth): run ghcr_login first" >&2; return 2; }
  case "$kind" in
    image) err="$(skopeo inspect --raw --authfile "$auth" "docker://$ref" 2>&1 >/dev/null)" || rc=$? ;;
    artifact) err="$(oras manifest fetch --registry-config "$auth" "$ref" 2>&1 >/dev/null)" || rc=$? ;;
    *) echo "lab: ghcr_has: image or artifact, not '$kind'" >&2; return 2 ;;
  esac
  (( rc != 0 )) || return 0
  # Matched without the ref itself, whose tag could hold any of those words.
  if grep -qiE "$GHCR_ABSENT" <<<"${err//"$ref"/REF}"; then return 1; fi
  echo "lab: can't tell whether $ref is on GHCR: ${err:-exit status $rc, no message}" >&2
  return 2
}

# Root's saved login (sudo podman login in runs before #299, in /run/containers/0/auth.json,
# which outlives the job). podman logout says "not logged in" when there is none: that's fine.
ghcr_forget_root() {
  sudo -n podman logout ghcr.io >/dev/null 2>&1 || true
}

ghcr_logout() {
  local auth
  auth="$(ghcr_auth)" || return 0
  rm -f "$auth"
  ghcr_forget_root
}
