#!/usr/bin/env bash
# dciab services: DNS, NTP, HTTP, DHCP and IPAM on the bootstrap host, for sites that start from
# bare servers (docs/adr/0001-day0-hypervisors-and-services.md, docs/adr/0012-day0-ipam-netbox.md);
# DNS only for the others; nothing for those whose own DNS serves them (spec.dns.servedBy: site).
#
#   dciab services <config> [--state DIR] [--isos DIR] [--payload DIR] [--until STEP] [--print]
#   dciab services <config> --down [--state DIR] [--forget LINE]
#
# Options:
#   --state DIR     the state folder (default: .dciab/state next to the config;
#                   /var/lib/dciab/work/state on the bootstrap appliance)
#   --isos DIR      the installer ISOs to serve (default: spec.bootstrap.workDisk.path/isos; on the
#                   appliance <work>/isos; else <state>/isos); per-host ISOs come from <state>/host-isos
#   --payload DIR   the archive's payload, so nothing is pulled from the internet (default:
#                   DCIAB_PAYLOAD, else <archive>/payload when it exists)
#   --until STEP    stop after this step: preflight, render, address, firewall, images, pod,
#                   ready, ipam
#   --print         show the plan and the rendered files; change nothing
#   --down          undo what this step added to the host, as listed in <state>/services/created,
#                   whatever the config says now
#   --forget LINE   with --down: drop this line from that list without touching the host
#   -h, --help      show this help
#
# CoreDNS, chrony (only with spec.time.servedBy: dciab), Caddy and Kea (only with spec.dhcp) run as
# one podman pod with host networking. CoreDNS and chrony answer only on network.dnsServiceIPs,
# Caddy only on spec.bootstrap.address, Kea on the interface that holds spec.bootstrap.address,
# from that address. Day 0 NetBox (spec.ipam provider netbox, mode dciab): NetBox, its worker,
# PostgreSQL and Valkey run as a second pod (dciab-ipam, its own Quadlet unit dciab-ipam.kube),
# NetBox on spec.bootstrap.address and spec.ipam.netbox.port; it restarts only when its own files
# change. The bootstrap interface below is spec.bootstrap.interface, or with
# spec.bootstrap.managementVLAN: tagged the interface that holds spec.bootstrap.address (the VLAN
# interface: vlan<id> on the bootstrap appliance). A config without spec.hypervisors (its
# servers exist already) gets CoreDNS alone, so registry.<network.domain> resolves to the seed
# registry during bootstrap; dciab seed runs this mode in its dns step.
# Steps, in order; each is safe to re-run:
#   preflight   root, tools, the config is valid; the bootstrap interface holds
#               spec.bootstrap.address (with spec.dhcp or a tagged management VLAN, exactly one
#               interface does; a warning when another process holds UDP 67)
#   render      Corefile, zones, chrony.conf, Caddyfile, kea-dhcp4.conf and pod.yaml (with Day 0
#               NetBox, its settings and the IPAM pod's pod.yaml), staged under
#               <state>/services/.staged (mode 600); the live files don't change yet. NetBox's
#               secrets are generated once (<state>/services/ipam-secrets)
#   address     network.dnsServiceIPs added to the bootstrap interface
#   firewall    firewalld ports for the pod in the bootstrap interface's zone, runtime and
#               permanent, when firewalld runs; each scope is recorded only when this step
#               opened it
#   images      the pinned images present: loaded from the payload's OCI layout when there is
#               one, else pulled. DCiaB's chrony image is one of them (day0.images.chrony,
#               built and published by CI); it is never built here
#   pod         the staged files move into place and the units are written together, then
#               recorded addresses and ports this config no longer wants are removed (a changed
#               config, or another bootstrap interface or zone); the pod runs as a systemd
#               service (Quadlet dciab-services.kube, after dciab-services-addresses.service),
#               so it and its addresses come back after a reboot; restarted only when
#               something changed or it isn't running. A run stopped before this step
#               (--until, a failure) leaves the previous config's files, units and addresses,
#               which still match each other after a reboot
#   ready       DNS (forward, reverse, registry.<domain>) and NTP on each service IP, HTTP on
#               the bootstrap address; with spec.dhcp, Kea holds UDP 67 on the bootstrap address
#               (ss) and still does a few seconds later
#   ipam        with Day 0 NetBox: its API answers (up to DCIAB_IPAM_TIMEOUT seconds, default
#               900: the first start runs every migration), then the config's site, VLANs, prefixes,
#               IP ranges and addresses go into NetBox, tagged dciab; a rerun changes nothing.
#               NetBox's data (<state>/services/ipam-data) and secrets stay after --down
#
# The default state folder comes from lib/dciab_state.
# DCIAB_CHRONY_IMAGE names a chrony image already in local storage instead of the pinned one
# (building and testing DCiaB); the step warns when it is set.
# What it adds to the host (addresses, firewalld ports, the pod) is listed in
# <state>/services/created (dciab_services.lifecycle). --down undoes exactly that list and
# nothing else, whatever the config says now (dciab seed --remove does the same for the
# DNS-only services seed ran).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
STEPS=(preflight render address firewall images pod ready ipam)

die() { echo "dciab services: $*" >&2; exit 1; }
# The usage lines (header, from "#   dciab services") and, for --help, the Options block after them.
header() { awk -v blocks="$1" '/^#   dciab /{on=1} on && /^#$/ && ++n > blocks {exit} on {sub(/^# ?/, ""); print}' "${BASH_SOURCE[0]}"; }
usage() { header 0 | sed 's/^ *//' >&2; exit 2; }

config="" state="" isos="" until="" print=0 down=0 forget="" payload="${DCIAB_PAYLOAD:-}"
while (( $# )); do
  case "$1" in
    --state) state="${2:?}"; shift 2 ;;
    --payload) payload="${2:?}"; shift 2 ;;
    --isos) isos="${2:?}"; shift 2 ;;
    --until) until="${2:?}"; shift 2 ;;
    --print) print=1; shift ;;
    --down) down=1; shift ;;
    --forget) forget="${2:?}"; shift 2 ;;
    -h|--help) header 1; exit 0 ;;
    -*) echo "dciab services: unknown option '$1'" >&2; usage ;;
    *) [[ -z "$config" ]] || usage; config="$1"; shift ;;
  esac
done
[[ -n "$config" ]] || config="$(PYTHONPATH="$ROOT/lib${PYTHONPATH:+:$PYTHONPATH}" python3 -m dciab_state --site-config "dciab services")" || usage
[[ -f "$config" ]] || die "no such config: $config"
[[ -z "$forget" ]] || (( down )) || die "--forget goes with --down"
if [[ -n "$until" ]] && ! printf '%s\n' "${STEPS[@]}" | grep -qx "$until"; then
  die "--until must be one of: ${STEPS[*]}"
fi
config="$(cd "$(dirname "$config")" && pwd)/$(basename "$config")"
if [[ -z "$state" ]]; then
  migrate=(); (( print )) && migrate=(--no-migrate)  # --print changes nothing
  state="$(PYTHONPATH="$ROOT/lib" python3 -m dciab_state "${migrate[@]}" "$config")"
fi
state="$(realpath -m "$state")"
export PYTHONPATH="$ROOT/lib${PYTHONPATH:+:$PYTHONPATH}"
# Every podman call closes fd 9, the services lock: podman's helpers inherit it otherwise, and
# SELinux denies pasta_t the file (lab run 48500493270: "podman info" ran "pasta --version").
podman() { command podman "$@" 9>&-; }

if (( down )); then
  # Teardown needs no valid config: it undoes what <state>/services/created lists.
  (( print )) && die "--down and --print don't go together"
  [[ $EUID -eq 0 ]] || die "must run as root (try: sudo dciab services ... --down)"
  exec 9>>/run/dciab-services.lock
  flock -n 9 || die "another dciab services is running on this host"
  echo "== services: down"
  # The helper checks that fd 9 is the lock and holds it (lifecycle.locked); its own children
  # (podman, systemctl) don't inherit it: Python closes fds for subprocesses.
  if [[ -n "$forget" ]]; then
    # Drops one listed line without touching the host: for a change the operator knows is gone.
    DCIAB_SERVICES_LOCKED=1 python3 -m dciab_services.lifecycle down "$state/services" --forget "$forget"
    exit $?
  fi
  DCIAB_SERVICES_LOCKED=1 python3 -m dciab_services.lifecycle down "$state/services"
  exit $?
fi
if [[ -z "$payload" && -f "$ROOT/payload/images.yaml" ]]; then
  payload="$ROOT/payload"
fi
if [[ -n "$payload" ]]; then
  [[ -f "$payload/images.yaml" && -d "$payload/images" ]] || die "$payload: not an archive payload (no images.yaml or images/)"
  payload="$(cd "$payload" && pwd)"
fi

dhcp_nic=""   # with spec.dhcp: the interface that holds spec.bootstrap.address; Kea's file names it
helper() {
  local args=(--root "$ROOT" --state "$state")
  [[ -n "$isos" ]] && args+=(--isos "$isos")
  [[ -n "$payload" ]] && args+=(--payload "$payload")
  [[ -n "$dhcp_nic" ]] && args+=(--dhcp-nic "$dhcp_nic")
  python3 -m dciab_services "${args[@]}" "$config" "$@"
}
current="" started=0
step_done() {   # "== services: <step> done in Ns" for the step that just finished
  if [[ -n "$current" ]]; then echo "== services: $current done in $(( SECONDS - started ))s"; fi
  current=""
}
step() { step_done; echo; echo "== services: $1"; current="$1"; started=$SECONDS; }
finish_if() { if [[ "$until" == "$1" ]]; then step_done; echo "dciab services: stopped after '$1' (--until)"; exit 0; fi; }

# Read the plan: shell assignments from the helper, which validates the config.
MODE="" DNS="" INTERFACE="" TAGGED="" PREFIX="" SERVICE_IPS="" BOOTSTRAP_ADDRESS="" NTP="" DHCP="" IMAGES=""
IMAGE_LAYOUTS="" CHRONY_IMAGE="" CONF_DIR="" ISOS_DIR="" HOST_ISOS_DIR="" POD="" PORTS="" FINGERPRINT=""
IPAM="" IPAM_POD="" IPAM_URL="" IPAM_DATA="" POSTGRES_UID="" IPAM_FINGERPRINT=""
# Root first, before the plan: a run as a user on a root-only state folder would otherwise
# get --print's advice from the helper (#434).
(( print )) || [[ $EUID -eq 0 ]] || die "must run as root: the pod binds ports 53, 67, 80 and 123 (those it needs) on the site network (try: sudo dciab services ...)"
plan="$(helper env)" || exit $?
eval "$plan"
if [[ "$MODE" == none ]]; then
  # The site serves DNS and its hypervisors exist (ADR 0001, amendment 4): no Day 0 service.
  echo "dciab services: nothing to run: the site serves DNS (spec.dns.servedBy: site) and there is no spec.hypervisors"
  echo "dciab services: the site's DNS must hold these records (dciab seed checks registry.<domain>):"
  helper site-zone | sed 's/^/  /'
  if [[ -s "$CONF_DIR/created" ]]; then
    echo "dciab services: an earlier run left services here; dciab services --down removes them"
  fi
  exit 0
fi
# The interfaces that hold an IPv4 address, one per line (any NIC: a tagged VLAN's address is on
# the VLAN interface, not on spec.bootstrap.interface).
addr_nics() {
  ip -o -4 addr show 2>/dev/null \
    | awk -v a="$1" '{split($4, c, "/"); if (c[1] == a) {sub(/@.*/, "", $2); print $2}}' | sort -u
}
# With spec.dhcp or a tagged management VLAN, the services go where the address is (#412).
dhcp_nics=""
if [[ "$DHCP" == 1 || "$TAGGED" == 1 ]]; then
  dhcp_nics="$(addr_nics "$BOOTSTRAP_ADDRESS")"
fi
if [[ "$DHCP" == 1 ]]; then
  if [[ -n "$dhcp_nics" && "$dhcp_nics" != *$'\n'* ]]; then
    dhcp_nic="$dhcp_nics"
    # Kea's file names it, so the fingerprint again (the config's notes were shown already).
    plan="$(helper env 2>/dev/null)" || plan="$(helper env)" || exit $?
    eval "$plan"
  fi
fi
dns_only() { [[ "$MODE" == dns ]]; }
chrony_local=""
if [[ "$NTP" == 1 && -n "${DCIAB_CHRONY_IMAGE:-}" ]]; then
  chrony_local=" (DCIAB_CHRONY_IMAGE: a local image, not the pinned one)"
  echo "dciab services: warning: DCIAB_CHRONY_IMAGE is set; chrony runs $CHRONY_IMAGE instead of bundle.lock day0.images.chrony" >&2
fi

nic_name() {   # spec.bootstrap.interface is a NIC name or its MAC
  local want="$1" dev
  if [[ "$want" =~ ^([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$ ]]; then
    for dev in /sys/class/net/*; do
      if [[ "$(cat "$dev/address" 2>/dev/null)" == "${want,,}" ]]; then
        basename "$dev"; return 0
      fi
    done
    return 1
  fi
  [[ -e "/sys/class/net/$want" ]] && echo "$want"
}
# With a tagged management VLAN: the one interface ($2, addr_nics' lines) that holds
# spec.bootstrap.address, which the bootstrap interface ($1, the parent NIC) carries tagged.
tagged_nic() {
  local parent="$1" holders="$2"
  if [[ -z "$holders" ]]; then
    echo "dciab services: no interface on this host holds spec.bootstrap.address $BOOTSTRAP_ADDRESS; with spec.bootstrap.managementVLAN: tagged it goes on the VLAN interface on $parent; configure the bootstrap host's network first" >&2
    return 1
  fi
  if [[ "$holders" == *$'\n'* ]]; then
    echo "dciab services: spec.bootstrap.address $BOOTSTRAP_ADDRESS is on more than one interface ($(tr '\n' ' ' <<<"$holders" | sed 's/ $//')); the services need exactly one" >&2
    return 1
  fi
  if ! rides_on "$holders" "$parent"; then
    echo "dciab services: warning: spec.bootstrap.address is on $holders, which isn't a VLAN on (or a bridge over) $parent, spec.bootstrap.interface's NIC; the services go on $holders" >&2
  fi
  echo "$holders"
}
# The link an interface sits on: vlan110@eth1 -> eth1 (ip's @parent); empty for a NIC or bridge.
link_parent() { ip -o link show dev "$1" 2>/dev/null | awk -F': ' 'NR == 1 {n = $2; if (sub(/^[^@]*@/, "", n)) print n}'; }
# The interface ($1) carries the NIC ($2) tagged: a VLAN on it, or a bridge over it or over a
# VLAN on it.
rides_on() {
  local dev="$1" parent="$2" port
  [[ "$(link_parent "$dev")" == "$parent" ]] && ip -d -o link show dev "$dev" 2>/dev/null | grep -q ' vlan protocol ' && return 0
  [[ -d "/sys/class/net/$dev/bridge" ]] || return 1
  for port in "/sys/class/net/$dev/brif/"*; do
    [[ -e "$port" ]] || continue
    port="${port##*/}"
    [[ "$port" == "$parent" || "$(link_parent "$port")" == "$parent" ]] && return 0
  done
  return 1
}
has_addr() { ip -o -4 addr show dev "$1" | awk '{print $4}' | cut -d/ -f1 | grep -qxF "$2"; }
# The ip/prefix entries on a NIC that carry this IP (any prefix), one per line.
cidrs_of() { ip -o -4 addr show dev "$1" | awk '{print $4}' | grep -E "^${2//./\\.}/" || true; }
recorded() { grep -qxF "$*" "$CONF_DIR/created" 2>/dev/null; }
# Adds the DNS service IPs to the NIC ($1). An IP counts as there only with the wanted prefix:
# the record and prune compare ip/prefix.
add_service_ips() {
  local nic="$1" ip want have others c
  for ip in $SERVICE_IPS; do
    want="$ip/$PREFIX"
    have="$(cidrs_of "$nic" "$ip")"
    if grep -qxF "$want" <<<"$have"; then
      echo "$want already on $nic"
      continue
    fi
    others=""
    for c in $have; do recorded address "$nic" "$c" || others+=" $c"; done
    if [[ -n "$others" ]]; then
      # Someone else's address with another prefix: never touched; the pod still binds the IP.
      echo "dciab services: $ip is on $nic as${others}, which dciab services didn't add; leaving it (the config wants $want)" >&2
      continue
    fi
    record address "$nic" "$want"   # before the change: a crash can't leave it unlisted
    ip addr add "$want" dev "$nic"
    echo "added $want to $nic${have:+ (the old prefix, ${have//$'\n'/ }, goes in the pod step)}"
  done
}
pod_running() {   # every container of the pod ($1, default the services pod) is running
  local states
  states="$(podman pod inspect "${1:-$POD}" --format '{{range .Containers}}{{.State}} {{end}}' 2>/dev/null)" || return 1
  [[ -n "$states" ]] && ! grep -qv '^running$' < <(tr ' ' '\n' <<<"$states" | sed '/^$/d')
}
# Kea isn't probed with a DHCP request from this host (its raw socket answers the link, not the
# host itself). Ready when it holds UDP 67 on the bootstrap address (with raw sockets, the UDP
# socket that keeps the port; ss names its process) and still does a few seconds later. Its log
# isn't proof: DHCP4_STARTED comes even when it opened no socket. Sets kea_why when not ready.
KEA_TRIES=30 KEA_SETTLE=3   # seconds
kea_bound() { ss -H -ulnp 'sport = :67' 2>/dev/null | python3 -m dciab_services.probe kea-bound "$BOOTSTRAP_ADDRESS"; }
kea_ready() {
  local i logs fail
  kea_why=""
  for (( i = 0; i < KEA_TRIES; i++ )); do
    kea_bound && break
    # Read whole first: grep -q closing a pipe early would fail it under pipefail.
    logs="$(podman logs "$POD-kea" 2>&1 || true)"
    fail="$(grep -E 'DHCPSRV_NO_SOCKETS_OPEN|DHCP4_OPEN_SOCKETS_FAILED|DHCPSRV_OPEN_SOCKET_FAIL' <<<"$logs" | tail -n1 || true)"
    if [[ -n "$fail" ]]; then
      kea_why="Kea opened no socket on $BOOTSTRAP_ADDRESS:67: ${fail#* * }"
      grep -q 'is not running' <<<"$logs" && kea_why+=" (the interface has no link: check its cable or switch port)"
      return 1
    fi
    sleep 1
  done
  if ! kea_bound; then
    kea_why="Kea holds no socket on $BOOTSTRAP_ADDRESS:67 after ${KEA_TRIES}s"
    local others; others="$(ss -H -ulnp 'sport = :67' 2>/dev/null | python3 -m dciab_services.probe dhcp-others || true)"
    [[ -n "$others" ]] && kea_why+="; UDP 67 is held by $(tr '\n' ' ' <<<"$others" | sed 's/ $//')"
    return 1
  fi
  sleep "$KEA_SETTLE"
  kea_bound || { kea_why="Kea held UDP 67 on $BOOTSTRAP_ADDRESS, then let it go (restarting?)"; return 1; }
}
applied() { [[ -f "$CONF_DIR/applied" && "$(cat "$CONF_DIR/applied")" == "$FINGERPRINT" ]]; }
ipam_applied() { [[ -f "$CONF_DIR/ipam-applied" && "$(cat "$CONF_DIR/ipam-applied")" == "$IPAM_FINGERPRINT" ]]; }
# systemd with Podman's Quadlet generator: the pod and the addresses come back after a reboot.
persistent() {
  [[ -d /run/systemd/system ]] && command -v systemctl >/dev/null \
    && { [[ -x /usr/libexec/podman/quadlet ]] || [[ -x /usr/lib/podman/quadlet ]]; }
}
# What this step added to the host, one line each, so it can be undone (dciab seed --remove):
# "address <nic> <ip>/<prefix>", "port <zone> <port> runtime|permanent", "pod <name>".
record() {
  local f="$CONF_DIR/created"
  if ! grep -qxF "$*" "$f" 2>/dev/null; then echo "$*" >> "$f"; chmod 600 "$f"; fi
}

if (( print )); then
  echo "dciab services plan (--print: nothing is changed)"
  dns_only && echo "  mode:        DNS only (the config has no spec.hypervisors)"
  echo "  interface:   $INTERFACE ($(nic_name "$INTERFACE" || echo 'not found on this host'))"
  if [[ "$TAGGED" == 1 ]]; then
    one="$dhcp_nics"; [[ "$one" == *$'\n'* ]] && one=""
    echo "  services on: ${one:-the interface that holds $BOOTSTRAP_ADDRESS (not exactly one here)} (tagged management VLAN)"
  fi
  uses="DNS"
  [[ "$DNS" == 1 ]] || uses=""
  [[ "$NTP" == 1 ]] && uses="${uses:+$uses, }NTP"
  for ip in $SERVICE_IPS; do echo "  address:     $ip/$PREFIX ($uses)"; done
  if [[ "$DNS" != 1 ]]; then
    echo "  DNS:         the site's (spec.dns.servers); it must hold these records:"
    helper site-zone | sed 's/^/                 /'
  fi
  dns_only || echo "  HTTP:        http://$BOOTSTRAP_ADDRESS:80 (ISOs from $ISOS_DIR, per-host ISOs from $HOST_ISOS_DIR)"
  [[ "$IPAM" == 1 ]] && echo "  IPAM:        NetBox on $IPAM_URL (pod $IPAM_POD; data in $IPAM_DATA)"
  [[ "$DHCP" == 1 ]] && echo "  DHCP:        Kea from $BOOTSTRAP_ADDRESS on ${dhcp_nic:-the interface that holds it (not exactly one here)} (leases in $CONF_DIR/kea-leases)"
  echo "  images:      $IMAGES${payload:+ (from $payload)}"
  [[ "$NTP" == 1 ]] && echo "  chrony:      $CHRONY_IMAGE$chrony_local"
  if [[ $EUID -eq 0 ]] && type -P podman >/dev/null; then
    if applied && pod_running; then echo "  pod $POD:  running with this config (no change)"
    else echo "  pod $POD:  would be (re)created"; fi
    if [[ "$IPAM" == 1 ]]; then
      if ipam_applied && pod_running "$IPAM_POD"; then echo "  pod $IPAM_POD:  running with this config (no change)"
      else echo "  pod $IPAM_POD:  would be (re)created"; fi
    fi
  fi
  echo
  helper show
  exit 0
fi

step preflight
[[ $EUID -eq 0 ]] || die "must run as root: the pod binds ports 53, 67, 80 and 123 (those it needs) on the site network (try: sudo dciab services ...)"
for tool in podman ip flock python3; do
  type -P "$tool" >/dev/null || die "$tool is not on PATH"
done
nic="$(nic_name "$INTERFACE")" || die "no network interface matches spec.bootstrap.interface ($INTERFACE)"
if [[ "$TAGGED" == 1 ]]; then
  # The VLAN interface on $nic holds the address (vlan<id> on the bootstrap appliance): the
  # service IPs, the firewalld zone and Kea all go there.
  nic="$(tagged_nic "$nic" "$dhcp_nics")" || exit 1
fi
if [[ "$DHCP" == 1 ]]; then
  command -v ss >/dev/null || die "ss is not on PATH (iproute2): the ready step checks Kea's socket with it"
  # Kea listens where the address is, and refuses to start on an interface without it.
  [[ -n "$dhcp_nics" ]] || die "no interface on this host holds spec.bootstrap.address $BOOTSTRAP_ADDRESS; configure the bootstrap host's network first"
  [[ -n "$dhcp_nic" ]] || die "spec.bootstrap.address $BOOTSTRAP_ADDRESS is on more than one interface ($(tr '\n' ' ' <<<"$dhcp_nics")); Kea needs exactly one"
  if [[ "$dhcp_nic" != "$nic" ]]; then   # untagged only: a tagged site's $nic is $dhcp_nic
    echo "dciab services: warning: spec.bootstrap.address is on $dhcp_nic, not $nic; Kea listens on $dhcp_nic, the DNS service IPs still go on $nic" >&2
  fi
  others="$(ss -H -ulnp 'sport = :67' 2>/dev/null | python3 -m dciab_services.probe dhcp-others || true)"
  if [[ -n "$others" ]]; then
    echo "dciab services: warning: something other than Kea holds UDP 67 ($(tr '\n' ' ' <<<"$others" | sed 's/ $//')); Kea won't start while it does (another DHCP server on this host?)" >&2
  fi
else
  has_addr "$nic" "$BOOTSTRAP_ADDRESS" \
    || die "$nic doesn't have spec.bootstrap.address $BOOTSTRAP_ADDRESS; configure the bootstrap host's network first"
fi
mkdir -p "$state" && chmod 700 "$state"
# Root writes here: refuse a state folder someone else could have prepared.
[[ "$(stat -c %u "$state")" == 0 ]] || die "$state must be owned by root"
# One run at a time per host, whatever the state folder: there is one pod.
exec 9>>/run/dciab-services.lock
flock -n 9 || die "another dciab services is running on this host"
export DCIAB_SERVICES_LOCKED=1   # the helper's record changes run under this lock (fd 9; it checks)
# Commands that leave processes behind must not inherit the lock: "9>&-" (the podman wrapper
# does it for every podman call).
finish_if preflight

step render
helper write
# Kea's leases: state kept across restarts, under the folder the pod reads (mode 700).
if [[ "$DHCP" == 1 ]]; then mkdir -p "$CONF_DIR/kea-leases" && chmod 700 "$CONF_DIR/kea-leases"; fi
# NetBox's data: state kept across restarts, reboots and --down. PostgreSQL's folder belongs to
# the postgres image's user; its entrypoint and Valkey's own the rest of theirs at start.
if [[ "$IPAM" == 1 ]]; then
  mkdir -p "$IPAM_DATA"/{postgres,postgres-run,valkey,media}
  chmod 700 "$IPAM_DATA" "$IPAM_DATA"/{postgres,valkey,media}
  chown "$POSTGRES_UID:$POSTGRES_UID" "$IPAM_DATA/postgres"
fi
selinux_dirs=("$CONF_DIR")
if ! dns_only; then
  mkdir -p "$ISOS_DIR" "$HOST_ISOS_DIR"
  chmod 700 "$HOST_ISOS_DIR"   # each host's ISO carries its root password hash
  selinux_dirs+=("$HOST_ISOS_DIR" "$ISOS_DIR")
fi
if command -v selinuxenabled >/dev/null && selinuxenabled; then
  chcon -R -t container_file_t "${selinux_dirs[@]}"
fi
finish_if render

firewalld_zone() {   # the bootstrap interface's zone, or nothing when firewalld isn't running
  if command -v firewall-cmd >/dev/null && firewall-cmd --state >/dev/null 2>&1; then
    firewall-cmd --get-zone-of-interface="$1" 2>/dev/null || firewall-cmd --get-default-zone
  fi
}
zone="$(firewalld_zone "$nic")"

step address
# What the old config added and this one doesn't want goes in the pod step, with the old files.
add_service_ips "$nic"
finish_if address

step firewall
if [[ -n "$zone" ]]; then
  read -ra ports <<<"$PORTS"
  for p in "${ports[@]}"; do
    # Runtime for now, permanent for after a reboot. Each scope is recorded, before the change,
    # only when this step opens it: a rule that was there already (the operator's) is left alone.
    if ! firewall-cmd --zone="$zone" --query-port="$p" >/dev/null; then
      record port "$zone" "$p" runtime
      firewall-cmd --zone="$zone" --add-port="$p" >/dev/null || die "firewalld refused to open $p in zone $zone"
      echo "opened $p in zone $zone (runtime)"
    fi
    if ! firewall-cmd --permanent --zone="$zone" --query-port="$p" >/dev/null; then
      record port "$zone" "$p" permanent
      firewall-cmd --permanent --zone="$zone" --add-port="$p" >/dev/null \
        || die "firewalld refused to keep $p open in zone $zone"
      echo "opened $p in zone $zone (permanent)"
    fi
  done
else
  echo "firewalld isn't running; nothing to open"
fi
finish_if firewall

step images
read -ra refs <<<"$IMAGES"
read -ra layouts <<<"$IMAGE_LAYOUTS"
for i in "${!refs[@]}"; do
  img="${refs[$i]}"
  if podman image exists "$img"; then
    echo "$img already present"
  elif [[ -n "$payload" ]]; then
    # From the payload's OCI layout, then named as bundle.lock pins it (repo:tag; the digest
    # is the layout's own), so the pod finds it without a registry.
    id="$(podman pull -q "oci:$payload/images:${layouts[$i]}" 9>&- | tail -n1)"
    podman tag "$id" "${img%@*}"
    podman image exists "$img" || die "$img: the payload's copy (${layouts[$i]}) doesn't match the pinned digest"
    echo "loaded $img from the payload"
  else
    podman pull "$img" 9>&-
  fi
done
# DCiaB's chrony image comes with the others (or is a local one named by DCIAB_CHRONY_IMAGE).
if [[ "$NTP" == 1 ]] && ! podman image exists "$CHRONY_IMAGE"; then
  die "chrony image $CHRONY_IMAGE isn't in local storage; dciab services doesn't build it"
fi
finish_if images

step pod
mark_applied() { echo "$FINGERPRINT" > "$CONF_DIR/applied"; chmod 600 "$CONF_DIR/applied"; }
apply=(--nic "$nic" --zone "$zone")
if persistent; then
  graphroot="$(podman info --format '{{.Store.GraphRoot}}' 2>/dev/null || true)"
  apply+=(--units ${graphroot:+--graphroot "$graphroot"})
fi
# The staged files, the units and the pruning of what the old config added, together.
out="$(helper apply "${apply[@]}")" || { [[ -n "$out" ]] && echo "$out"; exit 1; }
[[ -n "$out" ]] && echo "$out"
# Only these lines are changes (notes go to stderr); anything else must not restart the pod.
# IPAM's own changes ("ipam: wrote ...") restart only the IPAM pod; retiring it without spec.ipam
# ("ipam: stopped ...", "ipam: removed pod ...") restarts neither.
changed="$(grep -E '^(wrote|removed|stopped|no longer wanted|re-added|closed) ' <<<"$out" || true)"
ipam_changed="$(grep -E '^ipam: wrote ' <<<"$out" || true)"
if persistent; then
  # systemd brings the addresses and the pod back after a reboot (Quadlet: dciab-services.kube).
  if grep -Eq '^(ipam: )?wrote /' <<<"$changed"$'\n'"$ipam_changed"; then systemctl daemon-reload; fi
  systemctl enable --quiet dciab-services-addresses.service
  systemctl start dciab-services-addresses.service 9>&-
  if [[ -z "$changed" ]] && applied && pod_running && systemctl is-active --quiet dciab-services.service; then
    echo "pod $POD already runs this config"
  else
    record pod "$POD"
    systemctl restart dciab-services.service 9>&- \
      || die "dciab-services.service didn't start (journalctl -u dciab-services.service)"
    mark_applied
    echo "started pod $POD (dciab-services.service; it comes back after a reboot)"
  fi
else
  echo "dciab services: warning: no systemd with Quadlet here; the pod and its addresses won't come back after a reboot" >&2
  if [[ -z "$changed" ]] && applied && pod_running; then
    echo "pod $POD already runs this config"
  else
    record pod "$POD"
    podman kube play --replace "$CONF_DIR/pod.yaml" 9>&-
    mark_applied
  fi
fi
if [[ "$IPAM" == 1 ]]; then
  mark_ipam_applied() { echo "$IPAM_FINGERPRINT" > "$CONF_DIR/ipam-applied"; chmod 600 "$CONF_DIR/ipam-applied"; }
  if persistent; then
    if [[ -z "$ipam_changed" ]] && ipam_applied && pod_running "$IPAM_POD" && systemctl is-active --quiet dciab-ipam.service; then
      echo "pod $IPAM_POD already runs this config"
    else
      record pod "$IPAM_POD"
      systemctl restart dciab-ipam.service 9>&- \
        || die "dciab-ipam.service didn't start (journalctl -u dciab-ipam.service)"
      mark_ipam_applied
      echo "started pod $IPAM_POD (dciab-ipam.service; it comes back after a reboot)"
    fi
  elif [[ -z "$ipam_changed" ]] && ipam_applied && pod_running "$IPAM_POD"; then
    echo "pod $IPAM_POD already runs this config"
  else
    record pod "$IPAM_POD"
    podman kube play --replace "$CONF_DIR/ipam/pod.yaml" 9>&-
    mark_ipam_applied
  fi
fi
finish_if pod

step ready
helper check
if [[ "$DHCP" == 1 ]]; then
  kea_ready || die "not ready: DHCP: $kea_why (podman logs $POD-kea)"
  echo "ready: DHCP (Kea holds UDP 67 on $BOOTSTRAP_ADDRESS, $dhcp_nic)"
fi
finish_if ready

if [[ "$IPAM" == 1 ]]; then
  step ipam
  helper ipam || die "IPAM: NetBox isn't ready or refused a change (podman logs $IPAM_POD-netbox)"
fi
step_done
