#!/usr/bin/env bash
# The offline proof (#418): from the payload on, DCiaB's own processes on the runner reach nothing
# outside the lab, so a step that quietly pulls from the internet fails the run with its
# destination named instead of passing here and failing at a site.
#
#   hack/lab/offline.sh cut       load table inet dciab_offline (hack/lab/offline.py rules): refuse
#                                 root's and forwarded (container) packets leaving by the uplink for
#                                 anything but the lab's addresses (LAB_NETWORK, PVE_URL's host, DNS
#                                 to the lab's resolvers). The runner user (GitHub) is untouched.
#                                 Delete-then-add, so a cut left by anything earlier is replaced.
#                                 First arms a transient timer that removes the table after
#                                 OFFLINE_EXPIRE (default 190min) in case nothing else does.
#                                 Then the canary: root's connection to OFFLINE_CANARY (default
#                                 https://1.1.1.1, an address, so no DNS) must be refused and
#                                 counted, or the cut is removed and this fails.
#   hack/lab/offline.sh check     fail if the cut refused anything since it was loaded, naming each
#                                 destination; fail if the cut is gone (nothing would be proven).
#                                 With EARLIER_FAILED=1 and no cut ever loaded, says so and passes.
#   hack/lab/offline.sh restore   remove the table, check it's gone, then the timer (idempotent; also
#                                 run first in the job, so nothing an earlier run left can cut this
#                                 one's payload)
#
# Environment: LAB_NETWORK (the lab's network settings), PVE_URL. The time of the cut is kept in
# $RUNNER_TEMP (else $TMPDIR or /tmp) for check. Root work goes through sudo.
#
# A table left behind blocks the runner's own loop (it runs as root and registers each runner
# with api.github.com), so it would take no job until the timer fires or the VM reboots:
# hack/lab/README.md, "The offline proof".
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TABLE=dciab_offline
TIMER=dciab-offline-expire
SINCE="${RUNNER_TEMP:-${TMPDIR:-/tmp}}/dciab-offline.since"

die() { echo "offline: $*" >&2; exit 1; }

# The interfaces the default routes (IPv4 and IPv6) leave by: the way to the internet.
uplinks() {
  { ip -j -4 route show default; ip -j -6 route show default; } 2>/dev/null \
    | jq -r '.[] | (.dev // (.nexthops[]?.dev)) // empty' | sort -u
}

# The DNS servers the host itself uses (glibc reads /etc/resolv.conf).
resolvers() { awk '$1 == "nameserver" {print $2}' /etc/resolv.conf 2>/dev/null || true; }

# "yes" or "no"; dies when nft fails for any other reason than the table being absent.
loaded() {
  local err
  if err="$(sudo nft list table inet "$TABLE" 2>&1 >/dev/null)"; then
    echo yes
  elif grep -q 'No such file or directory' <<<"$err"; then
    echo no
  else
    die "can't tell whether table inet $TABLE is loaded: ${err:-nft failed}"
  fi
}

# The refused counter's packets.
refused() {
  sudo nft -j list counter inet "$TABLE" refused \
    | jq -er '[.nftables[] | .counter? | select(.) | .packets][0]' \
    || die "can't read the refused counter of table inet $TABLE"
}

restore() {
  local state
  state="$(loaded)"
  if [[ "$state" == yes ]]; then
    sudo nft delete table inet "$TABLE" || die "can't delete table inet $TABLE: root's egress is still cut"
    echo "offline: removed table inet $TABLE"
  else
    echo "offline: no table inet $TABLE to remove"
  fi
  state="$(loaded)"
  [[ "$state" == no ]] || die "table inet $TABLE is still there: root's egress is still cut"
  # Only once the table is gone: until then the timer is its safety net.
  sudo systemctl stop "$TIMER.timer" 2>/dev/null || true
  sudo systemctl reset-failed "$TIMER.timer" "$TIMER.service" 2>/dev/null || true
}

cut() {
  command -v nft >/dev/null || die "nft is not installed"
  [[ -n "${LAB_NETWORK:-}" && -f "$LAB_NETWORK" ]] || die "LAB_NETWORK must name the lab's network settings file"
  local devs args=() d r rules
  devs="$(uplinks)"
  [[ -n "$devs" ]] || die "no default route: can't tell which interface leads out"
  while read -r d; do args+=(--uplink "$d"); done <<<"$devs"
  while read -r r; do [[ -z "$r" ]] || args+=(--resolver "$r"); done < <(resolvers)
  rules="$(python3 "$ROOT/hack/lab/offline.py" rules --network "$LAB_NETWORK" --pve-url "${PVE_URL:-}" "${args[@]}")"
  # Restore first: an earlier timer would otherwise remove this cut part-way through the job.
  restore >/dev/null
  rm -f "$SINCE"
  # The safety net, armed before the table exists: removes it once the job can't still be
  # running (lab-mgmt.yml's timeout is 180 minutes from the job's start, and this runs after
  # the payload).
  sudo systemd-run --quiet --collect --unit "$TIMER" --on-active="${OFFLINE_EXPIRE:-190min}" \
    --timer-property=AccuracySec=1min nft delete table inet "$TABLE" \
    || die "can't arm the $TIMER timer, so the cut isn't loaded (it could be left behind)"
  sudo nft -f - <<<"$rules" || { restore; die "can't load table inet $TABLE"; }
  canary
  # Counted from here: the canary's packet isn't DCiaB's. A second's pause so the kernel log's
  # canary line falls before the check's --since.
  sudo nft reset counter inet "$TABLE" refused >/dev/null || { restore; die "can't reset the refused counter"; }
  sleep 1
  # Only now: check takes a missing file for "never cut" (fine after an earlier failure).
  date +%s > "$SINCE"
  echo "offline: root's and the containers' egress is cut except to the lab (uplink: $(paste -sd, <<<"$devs"))"
  sudo nft list table inet "$TABLE"
}

# Proof that the cut works on this host: root reaching for the internet by the uplink is refused
# and counted. A wrong uplink or an allowlist that covers the internet fails here, not silently.
canary() {
  local url="${OFFLINE_CANARY:-https://1.1.1.1}" before after
  before="$(refused)" || { restore; exit 1; }
  if sudo curl -sS -m 5 -o /dev/null "$url" 2>/dev/null; then
    restore; die "the canary reached $url as root: the cut doesn't cover the way out, so it would prove nothing"
  fi
  after="$(refused)" || { restore; exit 1; }
  (( after > before )) || { restore; die "the canary to $url failed but the refused counter didn't rise ($before -> $after): the cut isn't what stopped it"; }
  echo "offline: the canary (root to $url) was refused"
}

check() {
  if [[ ! -f "$SINCE" ]]; then
    [[ "${EARLIER_FAILED:-}" == 1 ]] && { echo "offline: the cut was never loaded (an earlier step failed): nothing to check"; return 0; }
    die "the cut was never loaded ($SINCE is missing): nothing is proven"
  fi
  local since counter log
  since="$(cat "$SINCE")"
  for chain in output forward egress; do
    sudo nft list chain inet "$TABLE" "$chain" >/dev/null 2>&1 \
      || die "table inet $TABLE has no chain $chain any more: something removed the cut, so nothing is proven"
  done
  counter="$(mktemp)"; log="$(mktemp)"
  # shellcheck disable=SC2064
  trap "rm -f '$counter' '$log'" RETURN
  # shellcheck disable=SC2024  # the file is the runner user's own
  sudo nft -j list counter inet "$TABLE" refused > "$counter" || die "can't read the refused counter"
  sudo journalctl -k --since "@$since" -o cat --no-pager 2>/dev/null | grep -F 'dciab-offline:' > "$log" || true
  local rc=0
  python3 "$ROOT/hack/lab/offline.py" report --counter "$counter" --log "$log" || rc=$?
  if (( rc )); then
    # What else ran while the cut was on: a root timer of the VM's own that reached out would
    # show up here too, and isn't DCiaB's.
    echo "offline: systemd units started since the cut (to tell DCiaB's from the VM's own):"
    sudo journalctl --since "@$since" _PID=1 -o cat --no-pager 2>/dev/null \
      | sed -nE 's/^(Starting|Started|Finished) (.*[^.])\.+$/  \2/p' | grep -v -e libpod -e '^  dciab' | sort -u | head -40 || true
    return "$rc"
  fi
}

case "${1:-}" in
  cut) cut ;; check) check ;; restore) restore ;;
  *) sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2; exit 2 ;;
esac
