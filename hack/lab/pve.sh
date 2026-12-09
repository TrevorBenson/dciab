#!/usr/bin/env bash
# Proxmox VE API helpers for the lab CI scripts (source this file; it defines functions only).
#
# Needs PVE_URL, PVE_TLS_FINGERPRINT, PVE_TOKEN_ID and PVE_TOKEN_SECRET (the lab-read and
# lab-write Environments set them). Nothing here uses SSH to a Proxmox host. The server's
# certificate is self-signed, so pve_init checks its sha256 fingerprint against
# PVE_TLS_FINGERPRINT and then pins its public key for every call.
#
# Every call is bounded, so an API call that hangs fails its step instead of holding the job
# (and its cleanup) until the job's timeout: PVE_CONNECT_TIMEOUT (seconds to connect, default
# 10) and PVE_MAX_TIME (seconds for the whole call, default 120). A long call raises its own
# bound, for example PVE_MAX_TIME=1800 pve POST .../upload.

lab_die() { echo "lab: $*" >&2; exit 1; }
lab_log() { echo "== $*"; }

# lab_retry_once CMD...: prints CMD's output; a CMD that fails is run once more after 10 seconds,
# so one API blip doesn't fail a check, and its second failure is the answer. For reads only:
# CMD runs twice. Explicit returns: errexit is off inside callers' $(...) || ...
lab_retry_once() {
  local out
  if out="$("$@")"; then printf '%s\n' "$out"; return 0; fi
  echo "lab: $1 failed; trying once more in 10s" >&2
  sleep 10
  "$@"
}

# Proxmox answers a missing privilege with HTTP 403 "Permission check failed (<path>, <privilege>)".
# CAPMOX logs the refusal; mgmt.sh denials and cluster.sh denials scan its logs for it.
CAPMOX_DENIAL='permission check failed|403 forbidden|status code:? ?403'

# capmox_denials LOG...: prints each log's Proxmox permission failures (the count and the first
# 20 lines) and fails when any log has one. A log that isn't there is skipped.
capmox_denials() {
  local log found=0
  for log in "$@"; do
    [[ -e "$log" ]] || continue
    if grep -qiE "$CAPMOX_DENIAL" "$log"; then
      echo "$(basename "$log"): $(grep -ciE "$CAPMOX_DENIAL" "$log") permission failure line(s), the first 20:"
      grep -iE "$CAPMOX_DENIAL" "$log" | head -20 || true   # head may close the pipe early
      found=1
    fi
  done
  return "$found"
}

pve_init() {
  local host cert got pin
  : "${PVE_URL:?PVE_URL is not set}" "${PVE_TLS_FINGERPRINT:?PVE_TLS_FINGERPRINT is not set}"
  : "${PVE_TOKEN_ID:?PVE_TOKEN_ID is not set}" "${PVE_TOKEN_SECRET:?PVE_TOKEN_SECRET is not set}"
  # Mask the secret in Actions logs. Only there: elsewhere the line would print it.
  [[ "${GITHUB_ACTIONS:-}" == true ]] && echo "::add-mask::$PVE_TOKEN_SECRET"
  PVE_URL="${PVE_URL%/}"; PVE_URL="${PVE_URL%/api2/json}"
  host="${PVE_URL#https://}"; host="${host%%/*}"
  cert="$(timeout "${PVE_CONNECT_TIMEOUT:-10}" openssl s_client -connect "$host" -servername "${host%%:*}" </dev/null 2>/dev/null \
    | openssl x509)" \
    || lab_die "cannot read the TLS certificate of $host"
  got="$(printf '%s' "$cert" | openssl x509 -noout -fingerprint -sha256 | cut -d= -f2)"
  [[ "${got^^}" == "${PVE_TLS_FINGERPRINT^^}" ]] || lab_die "TLS fingerprint of $host is $got, expected $PVE_TLS_FINGERPRINT"
  pin="$(printf '%s' "$cert" | openssl x509 -noout -pubkey | openssl pkey -pubin -outform der \
    | openssl dgst -sha256 -binary | base64)"
  PVE_PIN="sha256//$pin"
  export PVE_URL PVE_PIN
}

# pve METHOD PATH [curl args...]: prints the JSON "data" of a successful call. The token is
# handed to curl in a header file, never on the command line. Bounded by PVE_CONNECT_TIMEOUT
# and PVE_MAX_TIME (above).
pve() {
  local method="$1" path="$2"; shift 2
  curl -sS --fail-with-body -k --pinnedpubkey "$PVE_PIN" -X "$method" \
    --connect-timeout "${PVE_CONNECT_TIMEOUT:-10}" --max-time "${PVE_MAX_TIME:-120}" \
    -H @<(printf 'Authorization: PVEAPIToken=%s=%s\n' "$PVE_TOKEN_ID" "$PVE_TOKEN_SECRET") \
    "$@" "$PVE_URL/api2/json$path" | python3 -c 'import sys, json; d = json.load(sys.stdin).get("data"); print("" if d is None else (d if isinstance(d, str) else json.dumps(d)))'
}

# pve_get_status PATH FILE: GET PATH; prints the HTTP status, and on 200 writes the answer's
# "data" to FILE as JSON, otherwise the raw answer (Proxmox VE's reason). For a read whose refusal
# the caller handles itself; fails only when there is no answer at all (TLS, timeout) or a 200
# that isn't JSON.
pve_get_status() {
  local path="$1" out="$2" raw code
  raw="$(mktemp)"
  code="$(curl -sS -k --pinnedpubkey "$PVE_PIN" --connect-timeout "${PVE_CONNECT_TIMEOUT:-10}" \
    --max-time "${PVE_MAX_TIME:-120}" -o "$raw" -w '%{http_code}' \
    -H @<(printf 'Authorization: PVEAPIToken=%s=%s\n' "$PVE_TOKEN_ID" "$PVE_TOKEN_SECRET") \
    "$PVE_URL/api2/json$path")" || { rm -f "$raw"; return 1; }
  if [[ "$code" == 200 ]]; then
    python3 -c 'import sys, json; json.dump(json.load(open(sys.argv[1])).get("data"), open(sys.argv[2], "w"))' \
      "$raw" "$out" || { rm -f "$raw"; return 1; }
  else
    cp "$raw" "$out"   # Proxmox VE's own reason, for the caller to show
  fi
  rm -f "$raw"
  echo "$code"
}

# pve_wait UPID [seconds]: waits for a task on $PVE_NODE and fails unless it ended OK.
pve_wait() {
  local upid="$1" limit="${2:-1800}" start status
  start="$(date +%s)"
  while :; do
    status="$(pve GET "/nodes/$PVE_NODE/tasks/$(python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "$upid")/status")"
    if [[ "$(jq -r .status <<<"$status")" == stopped ]]; then
      [[ "$(jq -r .exitstatus <<<"$status")" == OK ]] || lab_die "task failed: $(jq -r .exitstatus <<<"$status") ($upid)"
      return 0
    fi
    (( $(date +%s) - start < limit )) || lab_die "task still running after ${limit}s: $upid"
    sleep 5
  done
}

# pve_vmid_free VMID: succeeds when no VM or template has that ID.
pve_vmid_free() { ! pve GET "/cluster/resources?type=vm" | jq -e --argjson id "$1" 'any(.[]; .vmid == $id)' >/dev/null; }

# pve_free_vmid FIRST LAST [SKIP...]: prints the first unused VMID in the range that isn't a SKIP
# (a VMID kept for one job, such as vmid.templateReplace).
pve_free_vmid() {
  local used id first="$1" last="$2"
  shift 2
  used="$(pve GET "/cluster/resources?type=vm" | jq -r '.[].vmid')"
  used+=$'\n'"$(printf '%s\n' "$@")"
  for ((id = first; id <= last; id++)); do grep -qx "$id" <<<"$used" || { echo "$id"; return 0; }; done
  lab_die "no free VMID between $first and $last${*:+ (kept: $*)}"
}

# pve_vms [NODE]: prints one JSON array of every VM and template on NODE, else on every online
# node, from each node's own VM list, which reads the VMs' configs: /cluster/resources lags, and
# a VM made seconds ago can be listed there without its name (lab run 46166604667: "no template
# called ..."). Fails when it can't tell (the node list or a VM list fails): one missing list
# makes "no such VM" unknowable, and callers delete, create or pass a teardown check on that
# answer. Explicit returns: errexit is off inside callers' $(...).
pve_vms() {
  local nodes node list vms=""
  if [[ -n "${1:-}" ]]; then
    nodes="$1"
  else
    nodes="$(pve GET /nodes | jq -r '.[] | select(.status == "online") | .node')" \
      || { echo "lab: can't list the Proxmox nodes" >&2; return 1; }
    [[ -n "$nodes" ]] || { echo "lab: no online Proxmox node visible to this token" >&2; return 1; }
  fi
  for node in $nodes; do
    list="$(pve GET "/nodes/$node/qemu")" || { echo "lab: can't list the VMs on $node" >&2; return 1; }
    vms+="$list"$'\n'
  done
  jq -cs 'add // []' <<<"$vms" || { echo "lab: can't read the VM lists" >&2; return 1; }
}

# pve_vmid_by_name NAME [NODE]: prints the VMID of the template or VM called NAME (on NODE, else on
# any online node), or nothing; fails when it can't tell (pve_vms). Names needn't be unique: a
# template comes before a VM, then the lowest VMID.
pve_vmid_by_name() {
  local want="${1:?name}" vms
  vms="$(pve_vms "${2:-}")" || return 1
  jq -r --arg n "$want" '[.[] | select(.name == $n)]
    | sort_by(((.template // 0) | tonumber) != 1, (.vmid | tonumber)) | first | .vmid // empty' <<<"$vms"
}

# pve_vms_named PREFIX [NODE]: prints the VMID of every VM or template whose name starts with
# PREFIX (on NODE, else on any online node), lowest first, one per line, or nothing; fails when
# it can't tell (pve_vms), so a teardown check never reads a failed list as "nothing left".
pve_vms_named() {
  local prefix="${1:?prefix}" vms
  vms="$(pve_vms "${2:-}")" || return 1
  jq -r --arg p "$prefix" '[.[] | select((.name // "") | startswith($p)) | .vmid | tonumber] | sort | .[]' <<<"$vms"
}

# pve_wait_vms_gone PREFIX NODE SECONDS: waits until no VM whose name starts with PREFIX is left
# on NODE. Fails after SECONDS, naming what is left, or saying the lists couldn't be read (a
# failed read is retried, never taken as "gone").
pve_wait_vms_gone() {
  local prefix="${1:?prefix}" node="${2:?node}" limit="${3:?seconds}" start left
  start="$(date +%s)"
  while :; do
    if left="$(pve_vms_named "$prefix" "$node")"; then
      [[ -n "$left" ]] || return 0
      left="VMs $(tr '\n' ' ' <<<"$left")are left"
    else
      left="the VM list can't be read"
    fi
    (( $(date +%s) - start < limit )) || { echo "lab: after ${limit}s, $prefix* on $node: $left" >&2; return 1; }
    sleep 10
  done
}

# lab_get KEY.PATH: reads the lab's network settings from the file LAB_NETWORK names (for example
# lab_get network.gateway). In CI, .github/actions/lab-pve writes it from the repository variable
# LAB_NETWORK; by hand, point LAB_NETWORK at a copy of that variable (hack/lab/README.md).
lab_get() {
  [[ -n "${LAB_NETWORK:-}" && -f "$LAB_NETWORK" ]] \
    || lab_die "LAB_NETWORK must name a file with the lab's network settings (the repository variable LAB_NETWORK)"
  python3 -c 'import sys, yaml; d = yaml.safe_load(open(sys.argv[1]))
for k in sys.argv[2].split("."): d = d[k]
print(d if not isinstance(d, (list, dict)) else __import__("json").dumps(d))' "$LAB_NETWORK" "$1"
}

# lab_route_to_gateway src|dev: this host's address (src) or interface (dev) on its route to the
# lab network's gateway.
lab_route_to_gateway() {
  ip -4 route get "$(lab_get network.gateway)" | sed -n "s/.* ${1:?src or dev} \([^ ]*\).*/\1/p" | head -1
}

# lab_offline_iface: this host's interface on the offline proof's VNet (#421): the one that holds
# offline.runner with offline.prefix (the lab runner's net1, hack/lab/README.md). Fails, saying
# why, when no interface or more than one holds it, when the route to offline.gateway leaves by
# another interface, or when a default route uses it (the VNet must never be the way out).
# Explicit returns: errexit is off inside callers' $(...).
lab_offline_iface() {
  local want prefix gw held n via defaults
  want="$(lab_get offline.runner)" && prefix="$(lab_get offline.prefix)" && gw="$(lab_get offline.gateway)" || return 1
  held="$(ip -j -4 addr show | jq -r --arg a "$want" --argjson p "$prefix" \
    '[.[] | select(any(.addr_info[]?; .local == $a and .prefixlen == $p)) | .ifname] | unique | .[]')" \
    || { echo "lab: can't list this host's addresses" >&2; return 1; }
  n="$(grep -c . <<<"$held" || true)"
  if [[ "$n" != 1 ]]; then
    echo "lab: offline.runner $want/$prefix is on ${n} interfaces here$([[ -z "$held" ]] || echo " ($(paste -sd, <<<"$held"))"): it must be on exactly one, the runner's NIC on the VNet $(lab_get offline.vnet) (hack/lab/README.md)" >&2
    return 1
  fi
  via="$(ip -4 route get "$gw" 2>/dev/null | sed -n 's/.* dev \([^ ]*\).*/\1/p' | head -1)"
  [[ "$via" == "$held" ]] || { echo "lab: the route to offline.gateway $gw leaves by '${via:-nothing}', not $held, which holds offline.runner" >&2; return 1; }
  defaults="$(ip -j -4 route show default | jq -r '.[] | (.dev // (.nexthops[]?.dev)) // empty')" \
    || { echo "lab: can't read the default routes" >&2; return 1; }
  if grep -qx "$held" <<<"$defaults"; then
    echo "lab: a default route uses $held, the VNet's interface: the VNet must never be the way out (ipv4.never-default)" >&2
    return 1
  fi
  echo "$held"
}

# lab_site_config mgmt|templates TEMPLATE_VMID ADMIN_KEY.pub [AGE_RECIPIENT...]: prints the lab's
# site config, with this host as the bootstrap host (hack/lab/site_config.py, the one builder
# for mgmt.sh config and template.sh dciab). Needs PVE_URL, PVE_TLS_FINGERPRINT, CAPMOX_TOKEN_ID,
# and PVE_TOKEN_ID for templates. mgmt is the offline proof's: MGMT on the VNet, with this host's
# address and interface there (offline.runner, lab_offline_iface); templates is on the lab network.
lab_site_config() {
  local purpose="${1:?mgmt or templates}" tpl="${2:?template VMID}" key="${3:?admin public key file}" addr iface r args=()
  shift 3
  if [[ "$purpose" == mgmt ]]; then
    iface="$(lab_offline_iface)" || return 1
    addr="$(lab_get offline.runner)" || return 1
  else
    # || true: when ip itself fails (no route at all), the message below says what's wrong.
    addr="$(lab_route_to_gateway src)" || true; iface="$(lab_route_to_gateway dev)" || true
    [[ -n "$addr" && -n "$iface" ]] || { echo "lab: no route to the lab gateway $(lab_get network.gateway)" >&2; return 1; }
  fi
  for r in "$@"; do args+=(--recipient "$r"); done
  python3 "$(dirname "${BASH_SOURCE[0]}")/site_config.py" "$purpose" --template-id "$tpl" \
    --address "$addr" --interface "$iface" --admin-key "$(cat "$key")" "${args[@]}"
}

# pve_sweep PREFIX: destroys every VM on the lab's node whose name starts with PREFIX, and the
# bootstrap ISOs CAPMOX made for them (user-data-<vmid>.iso), as the lab's janitor token
# (JANITOR_TOKEN_ID/SECRET, hack/lab/README.md), the identity for removing leftover CI VMs.
# Only for what CAPI didn't delete, and only a prefix no other job uses (the dciab-lab group).
pve_sweep() {
  local prefix="${1:?a VM name prefix, such as lab01-}"
  : "${JANITOR_TOKEN_ID:?the janitor token (lab-write)}" "${JANITOR_TOKEN_SECRET:?the janitor token (lab-write)}"
  local PVE_TOKEN_ID="$JANITOR_TOKEN_ID" PVE_TOKEN_SECRET="$JANITOR_TOKEN_SECRET"
  export PVE_NODE; PVE_NODE="$(lab_get proxmox.node)"; pve_init
  local ids id isos left upid Q="/nodes/$PVE_NODE/qemu"
  ids="$(pve_vms_named "$prefix" "$PVE_NODE")" || lab_die "can't list the VMs on $PVE_NODE"
  for id in $ids; do
    echo "sweep: destroying VM $id (${prefix}*) on $PVE_NODE"
    # A stopped VM refuses stop: that's fine, the delete below is what has to work.
    ( pve_wait "$(pve POST "$Q/$id/status/stop" | tr -d '"')" 120 ) >/dev/null 2>&1 || true
    # CAPMOX may delete it after the list (MGMT's clean-up sweeps while it may still be at it):
    # no task, and no VM, means it's gone. No task with the VM still there fails the sweep.
    upid="$(pve DELETE "$Q/$id?purge=1&destroy-unreferenced-disks=1" 2>/dev/null | tr -d '"')" || upid=""
    if [[ -n "$upid" && "$upid" != null ]]; then
      pve_wait "$upid" 300
    elif pve GET "$Q/$id/config" >/dev/null 2>&1; then
      lab_die "sweep: VM $id is still on $PVE_NODE and its delete started no task"
    else
      echo "sweep: VM $id is already gone"
    fi
    # CAPMOX may have deleted it already: the check below is what decides.
    pve DELETE "/nodes/$PVE_NODE/storage/local/content/local:iso/user-data-$id.iso" >/dev/null 2>&1 || true
  done
  pve_wait_vms_gone "$prefix" "$PVE_NODE" 60
  [[ -n "$ids" ]] || return 0
  # Once the VM is gone nothing ties its ISO to that cluster any more, so a failed delete is reported now.
  isos="$(pve GET "/nodes/$PVE_NODE/storage/local/content?content=iso")" || lab_die "can't list the ISOs on $PVE_NODE's local storage"
  left="$(jq -r --arg ids "$ids" '($ids | split("\n") | map("local:iso/user-data-" + . + ".iso")) as $want
    | .[] | .volid | select(. as $v | $want | index($v))' <<<"$isos")"
  [[ -z "$left" ]] || lab_die "sweep: delete these by hand, their VMs are gone: $(tr '\n' ' ' <<<"$left")"
}
