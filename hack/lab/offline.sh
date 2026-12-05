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
#   hack/lab/offline.sh cut --local [--allow ADDR]... [--exempt-cgroup PATH]...
#                                 the same on a GitHub-hosted runner, which has no lab: no
#                                 LAB_NETWORK, and the allowlist is only the --allow addresses
#                                 (the job's own bridges and namespaces never leave by the uplink).
#                                 Fails first if the Actions runner's own processes run as root
#                                 (the cut would cut the job off from GitHub) or can't be found.
#                                 The hosted platform's root agent (provjobd) shares the steps'
#                                 cgroup, so the job (Runner.Worker, and with it every later
#                                 step) moves to a cgroup of its own, dciab-offline-job, with
#                                 what earlier steps left running there (sushy-emulator). The
#                                 cgroup it leaves is exempt, as is each --exempt-cgroup that
#                                 exists on this host; it fails, naming each, if anything but
#                                 the platform's agent (provjobd) and what it runs stays there.
#   hack/lab/offline.sh check     fail if the cut refused anything since it was loaded, naming each
#                                 destination; fail if the cut is gone (nothing would be proven).
#                                 With EARLIER_FAILED=1 and no cut ever loaded, says so and passes.
#   hack/lab/offline.sh restore   remove the table, check it's gone, then the timer (idempotent; also
#                                 run first in the job, so nothing an earlier run left can cut this
#                                 one's payload)
#
# Environment: LAB_NETWORK (the lab's network settings), PVE_URL (neither with --local). The time
# of the cut is kept in $RUNNER_TEMP (else $TMPDIR or /tmp) for check. Root work goes through sudo.
#
# A table left behind blocks the runner's own loop (it runs as root and registers each runner
# with api.github.com), so it would take no job until the timer fires or the VM reboots:
# hack/lab/README.md, "The offline proof".
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TABLE=dciab_offline
TIMER=dciab-offline-expire
SINCE="${RUNNER_TEMP:-${TMPDIR:-/tmp}}/dciab-offline.since"
LOCAL_MARK="${SINCE%.since}.local"   # check's wording: the job's own networks, not the lab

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

CGROUPS="${OFFLINE_CGROUP_ROOT:-/sys/fs/cgroup}"
JOB_CGROUP=dciab-offline-job

# --local: the cut spares the runner user only, so the Actions runner must not run as root.
runner_not_root() {
  local procs
  procs="$(ps -eo user=,comm= | awk '$2 ~ /^Runner\.(Listener|Worker)$/')"
  [[ -n "$procs" ]] || die "can't find the Actions runner's processes (Runner.Listener, Runner.Worker): can't tell they aren't root"
  if awk '$1 == "root" {found = 1} END {exit !found}' <<<"$procs"; then
    die "the Actions runner runs as root here, so the cut would cut the job off from GitHub: $(paste -sd, <<<"$procs")"
  fi
  echo "offline: the Actions runner runs as $(awk '{print $1}' <<<"$procs" | sort -u | paste -sd,), not root"
}

# The process PID's parent, comm and executable, from $PROC (fakes in the tests).
PROC="${OFFLINE_PROC:-/proc}"
ppid_of() { sed -n 's/^PPid:[[:space:]]*//p' "$PROC/$1/status" 2>/dev/null; }
comm_of() { cat "$PROC/$1/comm" 2>/dev/null || true; }
exe_of() { sudo readlink "$PROC/$1/exe" 2>/dev/null || true; }
# "pid user comm exe", for the log.
describe() {
  local user
  user="$(stat -c %U "$PROC/$1" 2>/dev/null || echo '?')"
  echo "$1 $user $(comm_of "$1") $(exe_of "$1")"
}
# GitHub's agent runs from a randomly named copy (/tmp/provjobd<digits>, deleted once started,
# comm cut to 15 characters: provjobd4153135), so by prefix.
is_platform_agent() {
  local exe
  exe="$(exe_of "$1")"
  [[ "$(comm_of "$1")" == provjobd* || "${exe##*/}" == provjobd* ]]
}

# platform, job or leftover, for a process in the cgroup the job left. The platform's: GitHub's
# agent (provjobd*, by comm or executable), the processes in that cgroup it runs under, and what
# it started (the Actions runner's listener) that isn't the job's. The job's: Runner.Worker's
# descendants (this step's own shell). A leftover: anything else, which can only have come from
# an earlier step (the cgroup is inherited from the parent) and outlived it, reparented away
# from the job: setup.sh's nohup sushy-emulator.
# $1: the pid; $2: the cgroup's pids, space-separated with a space at each end.
classify() {
  local pid="$1" in=" $2 " p seen=0 c
  while [[ -n "$pid" && "$pid" != 0 && "$pid" != 1 && "$seen" -lt 64 ]]; do
    c="$(comm_of "$pid")"
    [[ "$c" != Runner.Worker ]] || { echo job; return; }
    if is_platform_agent "$pid"; then echo platform; return; fi
    pid="$(ppid_of "$pid")"
    seen=$((seen + 1))
  done
  # Above the agent: the service it runs under (ancestors of a provjobd, in this cgroup).
  for p in $2; do
    is_platform_agent "$p" || continue
    pid="$(ppid_of "$p")"
    while [[ -n "$pid" && "$pid" != 0 && "$pid" != 1 && "$in" == *" $pid "* ]]; do
      [[ "$pid" != "$1" ]] || { echo platform; return; }
      pid="$(ppid_of "$pid")"
    done
  done
  echo leftover
}

# Moves PID to $JOB_CGROUP; a process that exited meanwhile is fine, any other failure dies.
move_to_job() {
  echo "$1" | sudo tee -a "$CGROUPS/$JOB_CGROUP/cgroup.procs" >/dev/null && return 0
  [[ -e "$PROC/$1" ]] || return 0
  die "can't move $2 ($1) to $JOB_CGROUP"
}

# --local: sets FROM_CGROUP to the cgroup the job's steps ran in (relative to $CGROUPS), after
# moving the job to $JOB_CGROUP: Runner.Worker (so every later step), this script (so its
# canary), and every process of the job's or an earlier step's still in the old cgroup. What
# stays there must be the platform's (on GitHub's runners, hosted-compute-agent.service with its
# root provjobd), which the caller exempts; anything else fails here, named. Run again, it finds
# the job already moved and uses the cgroup it came from, as recorded.
FROM_CGROUP=""
separate_job() {
  local pids pid from record="${SINCE%.since}.cgroup" left p kind bad=()
  pids="$(ps -eo pid=,comm= | awk '$2 == "Runner.Worker" {print $1}')"
  [[ "$(wc -w <<<"$pids")" == 1 ]] || die "want one Runner.Worker process, found: ${pids:-none}"
  pid="${pids//[[:space:]]/}"
  from="$(sed -n 's|^0::/||p' "$PROC/$pid/cgroup")"
  if [[ "$from" == "$JOB_CGROUP" ]]; then
    [[ -s "$record" ]] || die "the job is in $JOB_CGROUP already, but $record doesn't say where it came from"
    from="$(cat "$record")"
  else
    [[ -n "$from" ]] || die "can't read Runner.Worker's cgroup (cgroup v2 only)"
    echo "$from" > "$record"
  fi
  sudo mkdir -p "$CGROUPS/$JOB_CGROUP"
  move_to_job "$pid" Runner.Worker
  move_to_job "$$" "this script"
  # What else is still in the old cgroup: the platform's stays (exempt); the job's and earlier
  # steps' leftovers follow the job.
  left="$(sudo cat "$CGROUPS/$from/cgroup.procs" 2>/dev/null | tr '\n' ' ')" \
    || die "can't list $CGROUPS/$from/cgroup.procs"
  for p in $left; do
    kind="$(classify "$p" "$left")"
    [[ "$kind" != platform ]] || continue
    echo "offline: moving $kind $(describe "$p") to $JOB_CGROUP"
    move_to_job "$p" "$(comm_of "$p")"
  done
  # Only the platform's may stay: its root sockets aren't cut.
  left="$(sudo cat "$CGROUPS/$from/cgroup.procs" 2>/dev/null | tr '\n' ' ')" \
    || die "can't list $CGROUPS/$from/cgroup.procs"
  for p in $left; do
    if [[ "$(classify "$p" "$left")" == platform ]]; then
      echo "offline: stays exempt in $from (the platform's): $(describe "$p")"
    else
      bad+=("$(describe "$p")")
    fi
  done
  if (( ${#bad[@]} )); then
    for p in "${bad[@]}"; do echo "offline: not the platform's, but still in $from: $p" >&2; done
    die "${#bad[@]} process(es) in $from aren't the platform's, so it can't be exempt"
  fi
  FROM_CGROUP="$from"
}

cut() {
  local local_mode="" allow=() extra=""
  while (( $# )); do
    case "$1" in
      --local) local_mode=1; shift ;;
      --allow) [[ $# -ge 2 ]] || die "--allow takes an address, range or CIDR"; allow+=(--allow "$2"); extra=1; shift 2 ;;
      --exempt-cgroup)
        [[ $# -ge 2 ]] || die "--exempt-cgroup takes a cgroup path"
        extra=1
        # Hosted runners differ: some run no Azure VM agent at all. nft can't name a cgroup that
        # doesn't exist, and there is nothing in it to spare.
        if [[ "$2" == *..* || -d "$CGROUPS/${2#/}" ]]; then
          allow+=(--exempt-cgroup "$2")
        else
          echo "offline: no cgroup $2 on this host: nothing to exempt"
        fi
        shift 2 ;;
      *) die "cut: unknown argument $1" ;;
    esac
  done
  [[ -n "$local_mode" || -z "$extra" ]] || die "--allow and --exempt-cgroup go with --local; the lab's allowlist is LAB_NETWORK"
  command -v nft >/dev/null || die "nft is not installed"
  local devs args=() d r rules
  [[ -n "$local_mode" ]] || [[ -n "${LAB_NETWORK:-}" && -f "$LAB_NETWORK" ]] \
    || die "LAB_NETWORK must name the lab's network settings file"
  devs="$(uplinks)"
  [[ -n "$devs" ]] || die "no default route: can't tell which interface leads out"
  while read -r d; do args+=(--uplink "$d"); done <<<"$devs"
  if [[ -n "$local_mode" ]]; then
    # The arguments first: a bad --allow or --exempt-cgroup fails before anything moves.
    python3 "$ROOT/hack/lab/offline.py" rules --local "${allow[@]}" "${args[@]}" >/dev/null
    runner_not_root
    separate_job
    allow+=(--exempt-cgroup "$FROM_CGROUP")
    echo "offline: the job's steps now run in cgroup $JOB_CGROUP; root's sockets in $FROM_CGROUP (the platform's) aren't cut"
    rules="$(python3 "$ROOT/hack/lab/offline.py" rules --local "${allow[@]}" "${args[@]}")"
  else
    while read -r r; do [[ -z "$r" ]] || args+=(--resolver "$r"); done < <(resolvers)
    rules="$(python3 "$ROOT/hack/lab/offline.py" rules --network "$LAB_NETWORK" --pve-url "${PVE_URL:-}" "${args[@]}")"
  fi
  # Restore first: an earlier timer would otherwise remove this cut part-way through the job.
  restore >/dev/null
  rm -f "$SINCE" "$LOCAL_MARK"
  # The safety net, armed before the table exists: removes it once the job can't still be
  # running (lab-mgmt.yml's timeout is 180 minutes from the job's start, and this runs after
  # the payload; the hosted jobs' timeouts are shorter).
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
  local to="the lab"
  [[ -z "$local_mode" ]] || { to="the job's own networks"; touch "$LOCAL_MARK"; }
  date +%s > "$SINCE"
  echo "offline: root's and the containers' egress is cut except to $to (uplink: $(paste -sd, <<<"$devs"))"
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
  local scope=()
  [[ ! -e "$LOCAL_MARK" ]] || scope=(--local)
  python3 "$ROOT/hack/lab/offline.py" report "${scope[@]}" --counter "$counter" --log "$log" || rc=$?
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
  cut) shift; cut "$@" ;; check) check ;; restore) restore ;;
  *) sed -n '2,34p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2; exit 2 ;;
esac
