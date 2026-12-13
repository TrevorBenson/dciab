#!/usr/bin/env bash
# dciab seed and dciab mgmt on Proxmox (task 0007's steps), one subcommand per step:
#
#   hack/lab/mgmt.sh vnet                       the offline VNet (#421): this host holds offline.runner on one
#                                               interface, and pve1's firewall keeps the VNet in (API)
#   hack/lab/mgmt.sh payload                    build the archive payload (cached by bundle.lock)
#   hack/lab/mgmt.sh config TEMPLATE_NAME       write dciab.yaml for the lab and validate it
#   hack/lab/mgmt.sh token                      validate --live: MGMT's token holds docs/PROXMOX.md's
#                                               privileges, and (lab only) nothing more (task 0008)
#   hack/lab/mgmt.sh seed                       dciab seed (root), then again: nothing may change
#   hack/lab/mgmt.sh mgmt                       dciab mgmt (root), each step line timed
#   hack/lab/mgmt.sh checks                     MGMT manages itself, keeps no volumes and trusts the site's
#                                               OIDC issuer with the platform roles; replace a control plane Machine
#   hack/lab/mgmt.sh egress                     from each MGMT node: the runner and pve1 on the VNet answer; the
#                                               runner's uplink counts no VNet packet; nothing else answers (#421)
#   hack/lab/mgmt.sh rerun                      dciab mgmt again: no step changes, no Machine rolls
#   hack/lab/mgmt.sh diagnostics                after a failure: Cluster API state and controller logs
#   hack/lab/mgmt.sh denials                    no Proxmox permission failure in CAPMOX's logs (task 0008)
#   hack/lab/mgmt.sh down                       delete MGMT, the bootstrap cluster and what seed added, then
#                                               leftovers
#   hack/lab/mgmt.sh leftovers                  no MGMT VM and no orphaned user-data ISO left on Proxmox
#
# MGMT is on the offline VNet (LAB_NETWORK's offline block, #421): the site config's Proxmox URL is
# pve1 there (offline.pveURL), while this host's own API calls (pve.sh) keep using PVE_URL.
# Environment: PVE_* (hack/lab/pve.sh), CAPMOX_TOKEN_ID/CAPMOX_TOKEN_SECRET (MGMT's token),
# LAB_NETWORK (hack/lab/pve.sh lab_get). MGMT's token is the only credential dciab and CAPMOX get, and
# nothing here uses SSH to a Proxmox host: the run is task 0008's token-only end-to-end.
# UNTAINT_CONTROL_PLANE=1 removes the control plane NoSchedule taint on MGMT after Cilium,
# the workaround for issue #112 (off by default, so CI shows the failure).
# Root work runs through sudo with state in /root/.dciab/ci-state, which the lab runner
# removes with its other per-job state.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck disable=SC1091
. "$ROOT/hack/lab/pve.sh"
LAB_DIR="${LAB_DIR:-$HOME/.dciab-ci}"; mkdir -p "$LAB_DIR"; chmod 700 "$LAB_DIR"
CACHE=/var/cache/dciab-lab
STATE=/root/.dciab/ci-state
# The cache key covers bundle.lock and payload()'s own text, so a change to either rebuilds it
# (not a change only to the scripts it runs).
KEY="$( { cat "$ROOT/bundle.lock"; sed -n '/^payload() {/,/^}/p' "$ROOT/hack/lab/mgmt.sh"; } | sha256sum | cut -c1-16)"
PAYLOAD="$CACHE/payload-$KEY"
CONFIG="$LAB_DIR/dciab.yaml"
# The token reaches root's dciab through the environment (sudo --preserve-env), never on a command line.
export DCIAB_PVE_TOKEN="${CAPMOX_TOKEN_SECRET:-}"
rootenv() { sudo --preserve-env=DCIAB_PVE_TOKEN env "PATH=$PAYLOAD/bin:$PATH" "$@"; }
sk() { sudo kubectl --kubeconfig "$STATE/$1.kubeconfig" "${@:2}"; }

# The offline proof's network, before anything else (#421; hack/lab/README.md, "The offline VNet").
# This host: offline.runner on exactly one interface, the route to pve1 there by it, and no
# default route by it (lab_offline_iface). pve1: the host firewall on nftables with the forward
# DROP rules for the subnet (what keeps it in), read with the publisher token (PVE_TOKEN_*: Sys.Audit
# on /nodes); the datacenter's and the VNet's firewall too, where that token may read them (it
# can't, on the lab: they are a manual precondition, and egress tests them from a node).
vnet() {
  local iface subnet vnet node dir code what f args=()
  iface="$(lab_offline_iface)" || lab_die "this host isn't on the offline VNet as LAB_NETWORK says (above)"
  subnet="$(python3 -c 'import ipaddress, sys; print(ipaddress.ip_interface(sys.argv[1] + "/" + sys.argv[2]).network)' \
    "$(lab_get offline.gateway)" "$(lab_get offline.prefix)")"
  vnet="$(lab_get offline.vnet)"
  echo "this host holds offline.runner $(lab_get offline.runner) on $iface, the VNet $vnet ($subnet)"
  export PVE_NODE; PVE_NODE="$(lab_get proxmox.node)"; pve_init
  node="$PVE_NODE"; dir="$LAB_DIR/vnet"; rm -rf "$dir"; mkdir -p "$dir"
  for what in "node-options /nodes/$node/firewall/options" "node-rules /nodes/$node/firewall/rules" \
              "cluster-options /cluster/firewall/options" \
              "vnet-options /cluster/sdn/vnets/$vnet/firewall/options" "vnet-rules /cluster/sdn/vnets/$vnet/firewall/rules"; do
    f="$dir/${what%% *}.json"
    code="$(lab_retry_once pve_get_status "${what#* }" "$f")" || lab_die "can't read ${what#* }"
    case "$code" in
      200) args+=("--${what%% *}" "$f") ;;
      403) args+=("--${what%% *}" -) ;;    # vnet_firewall.py: a manual precondition (a notice)
      400)
        # Run 48011855109: Proxmox VE 9.3 answered the VNet firewall reads 400 for this token, not
        # 403. Unreadable either way: a manual precondition, as for 403. The egress step's leak
        # counter and probes are what prove nothing leaves the VNet.
        echo "::notice::GET ${what#* } answered HTTP 400 ($(head -c 300 "$f" | tr '\n' ' ')): checked by hand (hack/lab/README.md)"
        args+=("--${what%% *}" -) ;;
      *) lab_die "GET ${what#* } answered HTTP $code: $(head -c 300 "$f" | tr '\n' ' ')" ;;
    esac
  done
  python3 "$ROOT/hack/lab/vnet_firewall.py" --subnet "$subnet" --node "$node" --vnet "$vnet" "${args[@]}"
}

payload() {
  # One payload per bundle.lock hash is ~13G; the lab runner's disk is 100G. Keep only this hash
  # (jobs share the dciab-lab concurrency group, so nothing else is using an older one).
  find "$CACHE" -maxdepth 1 -name 'payload-*' ! -name "payload-$KEY" -exec rm -rf {} + 2>/dev/null || true
  [[ ! -e "$PAYLOAD/.complete" ]] || { echo "payload $KEY cached ($(du -sh "$PAYLOAD" | cut -f1))"; return 0; }
  sudo install -d -o "$(id -u)" -g "$(id -g)" "$CACHE"; rm -rf "${PAYLOAD:?}"
  cd "$ROOT"
  local crds; crds="$(python3 hack/fetch_crds.py)"
  addons/cilium/install.sh charts/capi-cluster/ci/proxmox-values.yaml --template > "$LAB_DIR/cilium.yaml"
  addons/kubelet-csr-approver/install.sh charts/capi-cluster/ci/proxmox-values.yaml --template > "$LAB_DIR/kubelet-csr-approver.yaml"
  # kubeadm's own images (the control plane, etcd, CoreDNS, pause), as the archive lists them
  # (ci.yml): offline, MGMT's nodes pull them from the seed registry or not at all (lab run
  # 49043047551: kubeadm init's preflight failed on every one). kubeadm only lists them here.
  local k8s; k8s="$(python3 -c 'import sys, yaml; print(yaml.safe_load(open(sys.argv[1]))["kubernetes"]["version"])' bundle.lock)"
  [[ "$k8s" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || lab_die "bad kubernetes.version: $k8s"
  curl -fsSL --connect-timeout 20 --max-time 300 -o "$LAB_DIR/kubeadm" "https://dl.k8s.io/release/$k8s/bin/linux/amd64/kubeadm"
  echo "$(curl -fsSL --connect-timeout 20 --max-time 60 "https://dl.k8s.io/release/$k8s/bin/linux/amd64/kubeadm.sha256")  $LAB_DIR/kubeadm" | sha256sum -c --quiet -
  chmod +x "$LAB_DIR/kubeadm"
  "$LAB_DIR/kubeadm" config images list --kubernetes-version "$k8s" > "$LAB_DIR/kubeadm.txt"
  local sandbox; sandbox="$(python3 -c 'import sys, yaml; print(yaml.safe_load(open(sys.argv[1]))["kubernetes"]["sandboxImage"])' bundle.lock)"
  grep -qxF "$sandbox" "$LAB_DIR/kubeadm.txt" \
    || lab_die "bundle.lock kubernetes.sandboxImage ($sandbox) isn't kubeadm $k8s's pause image: $(grep /pause: "$LAB_DIR/kubeadm.txt")"
  python3 build/inventory.py --manifests "$crds" --extra "$LAB_DIR/cilium.yaml" --extra "$LAB_DIR/kubelet-csr-approver.yaml" \
    --kubeadm-images "$LAB_DIR/kubeadm.txt" --format yaml > "$LAB_DIR/images.yaml"
  python3 build/archive.py binaries --out "$PAYLOAD"
  python3 build/archive.py images --inventory "$LAB_DIR/images.yaml" --out "$PAYLOAD" --oras "$PAYLOAD/bin/oras"
  python3 build/archive.py charts --out "$PAYLOAD"
  python3 build/archive.py providers --out "$PAYLOAD" --manifests "$crds"
  python3 build/archive.py sums --out "$PAYLOAD"
  touch "$PAYLOAD/.complete"; du -sh "$PAYLOAD"
}

config() {
  local tpl_name="${1:?template name}" tpl
  export PVE_NODE; PVE_NODE="$(lab_get proxmox.node)"; pve_init
  tpl="$(pve_vmid_by_name "$tpl_name" "$PVE_NODE")" || lab_die "can't look up $tpl_name"
  [[ -n "$tpl" ]] || lab_die "no template called $tpl_name on $PVE_NODE"
  "$PAYLOAD/bin/age-keygen" -o "$LAB_DIR/age1.key" 2>/dev/null; "$PAYLOAD/bin/age-keygen" -o "$LAB_DIR/age2.key" 2>/dev/null
  ssh-keygen -q -t ed25519 -N '' -f "$LAB_DIR/admin-key" <<<y >/dev/null 2>&1 || true
  # The lab's site config (hack/lab/site_config.py, shared with template.sh): MGMT's size, the
  # bootstrap's age recipients and a site OIDC issuer on top of what every lab site has.
  lab_site_config mgmt "$tpl" "$LAB_DIR/admin-key.pub" \
    "$("$PAYLOAD/bin/age-keygen" -y "$LAB_DIR/age1.key")" "$("$PAYLOAD/bin/age-keygen" -y "$LAB_DIR/age2.key")" > "$CONFIG"
  DCIAB_PVE_TOKEN="$CAPMOX_TOKEN_SECRET" "$ROOT/dciab" validate "$CONFIG"
}

# MGMT's token, checked live as dciab validate --live does for a site: every privilege
# docs/PROXMOX.md lists and nothing that could change permissions or the hosts. Other live
# findings (NTP, DNS, address probes) are printed, but only the token's fail this step. Once
# nodeImages.published.disks.proxmox is pinned, so is a templateID warning that the template
# holds another node disk: expected, since the lab's template comes from a local build.
# Then the lab's stricter check (#253, lab CI only): the token's whole effective permission tree
# holds nothing beyond those privileges (hack/lab/token_exact.py). Both verdicts are printed.
token() {
  local out="$LAB_DIR/validate-live.json" perms="$LAB_DIR/token-permissions.json" rc=0
  rm -f "$out" "$perms"
  DCIAB_PVE_TOKEN="$CAPMOX_TOKEN_SECRET" "$ROOT/dciab" validate "$CONFIG" --live --output json > "$out" || true
  python3 "$ROOT/hack/lab/token_findings.py" "$out" "$CAPMOX_TOKEN_ID" || rc=1
  token_permissions "$perms" || lab_die "can't read token $CAPMOX_TOKEN_ID's own permissions (GET /access/permissions)"
  # The token is lab01's too (lab-cluster.yml), whose NICs are on the lab bridge, while MGMT's are
  # on the offline VNet (#421): both network grants are expected, and nothing else.
  python3 "$ROOT/hack/lab/token_exact.py" "$perms" "$CONFIG" "$CAPMOX_TOKEN_ID" \
    --also-network "localnetwork/$(lab_get proxmox.bridge)" || rc=1
  return "$rc"
}

# token_permissions FILE: the CAPMOX token's own effective permissions, the whole tree, read
# with that token into FILE (a subshell: pve_init's lab_die and the token stay in it). pve_init
# prints its ::add-mask:: line on stdout, so it runs outside the capture.
token_permissions() (
  # shellcheck disable=SC2034  # read by pve_init and pve (hack/lab/pve.sh)
  local PVE_TOKEN_ID="$CAPMOX_TOKEN_ID" PVE_TOKEN_SECRET="$CAPMOX_TOKEN_SECRET"
  pve_init
  lab_retry_once pve GET /access/permissions > "$1"
)

seed() {
  sudo mkdir -p "$STATE"
  rm -f "$LAB_DIR"/capmox-*.log   # denials scans every saved CAPMOX log: none from an earlier run
  # shellcheck disable=SC2024
  rootenv "$ROOT/dciab" seed "$CONFIG" --payload "$PAYLOAD" --state "$STATE" 2>&1 | tee "$LAB_DIR/seed1.log"
  echo "== second run: nothing may change"
  # shellcheck disable=SC2024
  rootenv "$ROOT/dciab" seed "$CONFIG" --payload "$PAYLOAD" --state "$STATE" 2>&1 | tee "$LAB_DIR/seed2.log"
  if ! { grep -q "pki: unchanged" "$LAB_DIR/seed2.log" && grep -q "0 loaded now" "$LAB_DIR/seed2.log"; }; then
    lab_die "the second seed changed something"
  fi
}

# Prefixes each line of a command's output with the seconds since it started.
timed() { local t0; t0="$(date +%s)"; "$@" 2>&1 | while IFS= read -r l; do printf '[%4ss] %s\n' "$(( $(date +%s) - t0 ))" "$l"; done; return "${PIPESTATUS[0]}"; }

mgmt_run() { rootenv "$ROOT/dciab" mgmt "$CONFIG" --state "$STATE" --payload "$PAYLOAD" "$@"; }

mgmt() {
  if [[ "${UNTAINT_CONTROL_PLANE:-}" == 1 ]]; then
    timed mgmt_run --until cilium
    sk mgmt taint nodes --all node-role.kubernetes.io/control-plane- || true
  fi
  timed mgmt_run | tee "$LAB_DIR/mgmt1.log"
}

checks() {
  sk mgmt -n cluster-mgmt wait cluster/mgmt --for=condition=Available --timeout=5m
  sk mgmt get clusterclasses -A
  [[ -z "$(sk bootstrap get clusters -A --no-headers)" ]] || lab_die "the bootstrap cluster still holds a Cluster: the move did not happen"
  sudo env "KUBECONFIG=$STATE/mgmt.kubeconfig" helm list -A | tee "$LAB_DIR/helm.txt"
  grep -q '^classes' "$LAB_DIR/helm.txt" && grep -q '^mgmt' "$LAB_DIR/helm.txt"
  no_volumes
  oidc
  local machine start
  machine="$(sk mgmt -n cluster-mgmt get machines --no-headers | awk 'NR==1 {print $1}')"
  [[ -n "$machine" ]] || lab_die "MGMT holds no Machines"
  # The drain can evict CAPMOX's pod, and its logs go with it: keep them for denials.
  local rc=0
  save_capmox_logs mgmt before-replacement || rc=$?
  case $rc in
    0) ;;
    2) lab_die "MGMT has no CAPMOX controller (capmox-system/capmox-controller-manager) after the move" ;;
    *) lab_die "can't read CAPMOX's controller or logs on mgmt" ;;
  esac
  start="$(date +%s)"; sk mgmt -n cluster-mgmt delete machine "$machine" --wait=false
  until [[ "$(sk mgmt -n cluster-mgmt get kcp -o jsonpath='{.items[0].status.readyReplicas}')" == 3 ]] \
     && ! sk mgmt -n cluster-mgmt get machine "$machine" >/dev/null 2>&1; do
    (( $(date +%s) - start < 1500 )) || lab_die "MGMT did not replace $machine in 25 minutes"; sleep 10
  done
  echo "MGMT replaced $machine in $(( $(date +%s) - start ))s"
  # The replaced machine's Node goes too: a Node Cluster API gave up deleting stays NotReady,
  # and the next dciab mgmt waits for a Cilium pod on it (lab run 46967235625). Cluster API
  # retries the delete for the chart's nodeDeletionTimeoutSeconds (300s).
  local nodes
  start="$(date +%s)"
  # Each request is bounded too: the loop's deadline can't stop one that hangs.
  until nodes="$(sk mgmt --request-timeout=20s get nodes --no-headers 2>/dev/null)" && [[ "$(grep -c . <<<"$nodes")" == 3 ]] \
     && ! grep -qv ' Ready ' <<<"$nodes"; do
    (( $(date +%s) - start < 360 )) || { sk mgmt --request-timeout=20s get nodes -o wide || true; lab_die "MGMT doesn't have exactly 3 Ready nodes after replacing $machine (above)"; }
    sleep 10
  done
  sk mgmt --request-timeout=20s get nodes -o wide
}

# MGMT keeps no volumes (ADR 0008, decision 4a): the config sets no overrides.mgmt, so the
# storage step installs no driver and MGMT has no StorageClass, PVC or PV.
no_volumes() {
  local log="$LAB_DIR/mgmt1.log" left
  grep -q "block storage: none" "$log" || lab_die "dciab mgmt's storage step didn't report 'block storage: none'"
  left="$(sk mgmt get storageclass,pvc,pv -A --no-headers 2>/dev/null || true)"
  [[ -z "$left" ]] || lab_die "MGMT has storage objects, but the config gives it none: $left"
  for ns in longhorn-system csi-proxmox vmware-system-csi; do
    ! sk mgmt get namespace "$ns" >/dev/null 2>&1 || lab_die "MGMT has namespace $ns: a storage driver was installed"
  done
  echo "MGMT keeps no volumes: no StorageClass, PVC, PV or storage driver"
}

# MGMT's API server reads the AuthenticationConfiguration with the site issuer, keeps serving
# though nothing answers at the issuer's URL, and dciab mgmt's identity step bound the platform
# roles to the issuer's prefixed groups (site:<group>).
oidc() {
  local auth=/etc/kubernetes/authentication/config.yaml issuer=https://sso.lab.invalid/realms/dciab admins
  admins="$(python3 -c 'import sys, yaml; print(yaml.safe_load(open(sys.argv[1]))["spec"]["identity"]["adminGroup"])' "$CONFIG")"
  grep -q "identity: MGMT's API trusts:" "$LAB_DIR/mgmt1.log" || lab_die "dciab mgmt's identity step didn't report MGMT's issuer"
  sk mgmt -n kube-system get pods -l component=kube-apiserver -o json \
    | jq -e --arg a "--authentication-config=$auth" '.items | length == 3 and all(.[]; .spec.containers[0].command | index($a))' >/dev/null \
    || lab_die "not every kube-apiserver on MGMT runs with --authentication-config=$auth"
  sk mgmt -n cluster-mgmt get kcp -o json \
    | jq -e --arg p "$auth" --arg i "$issuer" '.items[0].spec.kubeadmConfigSpec.files[] | select(.path == $p) | .content | contains($i) and contains("site:")' >/dev/null \
    || lab_die "MGMT's control plane has no AuthenticationConfiguration with $issuer and the site: prefix"
  sk mgmt get --raw /readyz >/dev/null || lab_die "MGMT's API isn't ready with the site issuer configured"
  sk mgmt get clusterrolebinding dciab-admin-site dciab-viewer-site -o wide
  [[ "$(sk mgmt auth can-i '*' '*' --as=site:ci --as-group="site:$admins" || true)" == yes ]] \
    || lab_die "site:$admins isn't cluster-admin on MGMT"
  [[ "$(sk mgmt auth can-i list pods -A --as=site:v --as-group=site:dciab-lab-viewers || true)" == yes ]] \
    || lab_die "site:dciab-lab-viewers can't view MGMT"
  [[ "$(sk mgmt auth can-i delete pods -A --as=site:v --as-group=site:dciab-lab-viewers || true)" == no ]] \
    || lab_die "site:dciab-lab-viewers can change MGMT"
  [[ "$(sk mgmt auth can-i list pods -A --as=dciab-lab-viewers --as-group=dciab-lab-viewers || true)" == no ]] \
    || lab_die "an unprefixed group got the viewer role"
  echo "MGMT trusts $issuer; the platform roles are bound to its site: groups"
}

# MGMT's nodes reach the VNet and nothing beyond it (#421). Probes from each node's own network
# namespace (its Cilium agent, a hostNetwork pod whose image the seed registry already holds, so
# nothing is pulled), with bash's /dev/tcp, IP literals only (no DNS):
#   - the proof that pve1 forwards nothing off the VNet: while each node connects to the runner's
#     lab address (port 22), a counter on the runner's uplink for packets from the VNet's subnet
#     must stay 0. The runner and pve1 share the lab network, so a packet pve1 forwarded would
#     arrive there whatever happened to its reply (SNAT is off on the VNet). Control: the same
#     probe to offline.runner must connect.
#   - pve1 on the VNet (offline.pveURL) must connect: the probe works.
#   - pve1's lab address (PVE_URL) must time out: pve1 answers it itself (no routing, so a reply
#     would come back), and only the VNet firewall keeps it away.
#   - the lab gateway (TCP 53) and a public address (1.1.1.1:443) must time out. With SNAT off,
#     no reply could come back even if pve1 forwarded them, so these only show nothing answers;
#     the counter above is what shows nothing leaves.
# The counter lives in the offline cut's table (inet dciab_offline, which must be loaded: the
# workflow cuts before this), so offline.sh restore and the runner loop's cleanup remove it with
# the table if this step can't; it removes its own chain and counter when it ends.
EGRESS_NODES=3
LEAK_CHAIN=vnet_leak
egress() {
  local pods pod node vnet_pve lab_pve gw public runner_lab runner_vnet subnet vnet_if target want got failed=0 n=0 leaked
  vnet_pve="$(url_hostport "$(lab_get offline.pveURL)")" || lab_die "egress probes take IP addresses only (above)"
  lab_pve="$(url_hostport "$PVE_URL")" || lab_die "egress probes take IP addresses only (above)"
  public="$(url_hostport "${OFFLINE_CANARY:-https://1.1.1.1}")" || lab_die "egress probes take IP addresses only (above)"
  gw="$(lab_get network.gateway):53"
  runner_lab="$(lab_route_to_gateway src)" || true
  [[ -n "$runner_lab" ]] || lab_die "can't find the runner's lab address"
  runner_lab+=":22"; runner_vnet="$(lab_get offline.runner):22"
  subnet="$(python3 -c 'import ipaddress, sys; print(ipaddress.ip_interface(sys.argv[1] + "/" + sys.argv[2]).network)' \
    "$(lab_get offline.gateway)" "$(lab_get offline.prefix)")"
  # Every interface but the VNet's: a leaked SYN to the runner's lab address arrives by whichever
  # NIC holds it, not necessarily the one with the default route.
  vnet_if="$(lab_offline_iface)" || lab_die "can't find the runner's interface on the offline VNet"
  # Agents being replaced (a deletionTimestamp, after the checks replaced a Machine) are left out.
  pods="$(sk mgmt --request-timeout=30s -n kube-system get pods -l k8s-app=cilium \
    -o jsonpath='{range .items[*]}{.metadata.name} {.spec.nodeName} {.metadata.deletionTimestamp}{"\n"}{end}')" \
    || lab_die "can't list MGMT's Cilium agents"
  pods="$(awk 'NF == 2' <<<"$pods")"
  (( $(grep -c . <<<"$pods") == EGRESS_NODES )) || lab_die "want $EGRESS_NODES Cilium agents on MGMT to probe from, found: $(paste -sd, <<<"$pods")"
  leak_counter_add "$vnet_if" "$subnet"
  trap leak_counter_remove EXIT
  while read -r pod node; do
    [[ -n "$pod" ]] || continue
    n=$((n + 1))
    for target in "$runner_vnet open" "$runner_lab timeout" "$vnet_pve open" "$lab_pve timeout" "$gw timeout" "$public timeout"; do
      want="${target#* }"; target="${target% *}"
      got="$(tcp_probe "$pod" "$target")" || lab_die "the probe in $pod on $node to $target couldn't run: $got"
      if [[ "$got" == "$want" ]]; then
        echo "$node: $target $got"
      else
        echo "lab: $node: TCP to $target: $got, want $want" >&2; failed=1
      fi
    done
  done <<<"$pods"
  (( n == EGRESS_NODES )) || lab_die "probed from $n node(s), want $EGRESS_NODES"
  leaked="$(leak_counter_read)" || lab_die "can't read the runner's $LEAK_CHAIN counter"
  if (( leaked > 0 )); then
    echo "lab: $leaked packet(s) from $subnet reached the runner by an interface other than $vnet_if: pve1 forwards the VNet's packets onto the lab network" >&2
    failed=1
  else
    echo "the runner saw 0 packets from $subnet outside $vnet_if: pve1 forwarded none of the probes to its lab address"
  fi
  (( ! failed )) || lab_die "MGMT's nodes reach beyond the offline VNet, or not the VNet itself (above): check pve1's firewall (hack/lab/README.md, \"The offline VNet\")"
  echo "MGMT's $n nodes reach the runner and pve1 on the VNet, and nothing outside it"
}

# leak_counter_add VNET_IF SUBNET: count, as early as the kernel sees them (prerouting, raw: before
# rp_filter could drop them), packets from SUBNET arriving by any interface but VNET_IF, in the
# offline cut's table. Fails when that table isn't loaded.
leak_counter_add() {
  sudo nft list table inet dciab_offline >/dev/null 2>&1 \
    || lab_die "the offline cut (table inet dciab_offline) isn't loaded: run hack/lab/offline.sh cut first"
  sudo nft -f - <<EOF || lab_die "can't add the $LEAK_CHAIN counter"
add counter inet dciab_offline $LEAK_CHAIN
add chain inet dciab_offline $LEAK_CHAIN { type filter hook prerouting priority raw; policy accept; }
add rule inet dciab_offline $LEAK_CHAIN iifname != "$1" ip saddr $2 counter name $LEAK_CHAIN
EOF
}

leak_counter_read() {
  sudo nft -j list counter inet dciab_offline "$LEAK_CHAIN" | jq -er '[.nftables[] | .counter? | select(.) | .packets][0]'
}

# The chain (it uses the counter) first, then the counter; gone already is fine.
leak_counter_remove() {
  sudo nft delete chain inet dciab_offline "$LEAK_CHAIN" 2>/dev/null || true
  sudo nft delete counter inet dciab_offline "$LEAK_CHAIN" 2>/dev/null || true
}

# url_hostport URL: IP:port of an https URL (port 443 when it has none); fails on a host that
# isn't an IP address, since a name would need DNS on the node, which isn't what is probed.
url_hostport() {
  python3 -c 'import ipaddress, sys; from urllib.parse import urlsplit
u = urlsplit(sys.argv[1])
try:
    ipaddress.ip_address(u.hostname or "")
except ValueError:
    sys.exit(f"lab: {sys.argv[1]}: not an IP address")
print(f"{u.hostname}:{u.port or 443}")' "$1"
}

# tcp_probe POD IP:PORT: a TCP connection from POD's cilium-agent container (the node's network
# namespace), 5 seconds at most: prints "open", "timeout" (nothing answered) or "refused"
# (something answered with a reset: reachable). Anything else (kubectl exec failing, a missing
# tool, another error) prints what happened and fails, so it is never read as "closed".
tcp_probe() {
  local out
  [[ "$2" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}:[0-9]+$ ]] || { echo "not an IPv4 address and port: $2"; return 1; }
  # The script runs in the pod; $0 and $1 are its arguments there.
  # shellcheck disable=SC2016
  out="$(sk mgmt --request-timeout=60s -n kube-system exec "$1" -c cilium-agent -- bash -c \
    'out="$(timeout 5 bash -c "exec 3<>/dev/tcp/$0/$1" 2>&1)"; rc=$?
     if (( rc == 0 )); then echo open; elif (( rc == 124 )); then echo timeout
     elif [[ "$out" == *"Connection refused"* ]]; then echo refused; else echo "error $rc: $out"; fi' \
    "${2%:*}" "${2##*:}" 2>&1)" || { echo "kubectl exec failed: $out"; return 1; }
  case "$out" in open|timeout|refused) echo "$out" ;; *) echo "$out"; return 1 ;; esac
}

rerun() {
  local before after
  before="$(sk mgmt -n cluster-mgmt get machines -o jsonpath='{range .items[*]}{.metadata.uid}{"\n"}{end}' | sort)"
  timed mgmt_run | tee "$LAB_DIR/mgmt2.log"
  after="$(sk mgmt -n cluster-mgmt get machines -o jsonpath='{range .items[*]}{.metadata.uid}{"\n"}{end}' | sort)"
  [[ "$before" == "$after" ]] || lab_die "a Machine rolled during the re-run"
  grep -q "already moved" "$LAB_DIR/mgmt2.log" || lab_die "the re-run did not report 'already moved'"
}

# Every Proxmox call CAPMOX made, on the bootstrap cluster before the move and on MGMT after
# it, succeeded (capmox_denials in hack/lab/pve.sh: Proxmox answers a missing privilege with
# HTTP 403 "Permission check failed (<path>, <privilege>)"). checks saves MGMT's logs before it
# deletes a Machine (the drain can evict CAPMOX's pod), and denials scans those too.
# Skipped when no cluster was built (an earlier step failed: token, payload or config), and when
# no CAPMOX ran and EARLIER_FAILED=1 (the workflow sets it when a step before this one failed).
# A lookup or a log read that fails fails the check, after every saved log has been scanned.

# guest_run VMID ARG...: a command inside VMID through the guest agent (the publisher token holds
# VM.GuestAgent.Unrestricted on /vms, as CAPMOX's does). The agent runs in its own SELinux domain,
# which allows cloud-init status (images/node-bootc's module) and little else: logs, ip and
# crictl come over SSH instead. Prints the output, or why there is none; never fails; about a
# minute at most.
guest_run() {
  local vmid="$1" args=() out pid st deadline a; shift
  for a in "$@"; do args+=(--data-urlencode "command=$a"); done
  out="$(PVE_MAX_TIME=15 pve POST "/nodes/$PVE_NODE/qemu/$vmid/agent/exec" "${args[@]}" 2>&1)" || true
  pid="$(jq -r '.pid // empty' <<<"$out" 2>/dev/null)" || pid=""
  [[ -n "$pid" ]] || { echo "guest agent on $vmid: ${out:0:300}"; return 0; }
  deadline=$(( SECONDS + 60 ))
  while (( SECONDS < deadline )); do
    st="$(PVE_MAX_TIME=15 pve GET "/nodes/$PVE_NODE/qemu/$vmid/agent/exec-status?pid=$pid" 2>/dev/null)" || st=""
    if [[ "$(jq -r '.exited // 0' <<<"$st" 2>/dev/null)" == 1 ]]; then
      jq -r '(."out-data" // "") + (."err-data" // "")' <<<"$st" 2>/dev/null || true
      return 0
    fi
    sleep 2
  done
  echo "guest agent on $vmid: the command didn't finish in 60s"
}

# What MGMT's machines say about themselves, over SSH as the site's initial admin (dciab, with
# $LAB_DIR/admin-key; the runner is on the offline VNet with them). Join tokens are masked: the
# job log is public.
NODE_SCRIPT='
echo "--- cloud-init"; cloud-init status --long 2>&1
echo "--- cloud-init-output.log (last 80)"; tail -n 80 /var/log/cloud-init-output.log 2>&1
echo "--- network"; ip -br addr; ip route; cat /etc/resolv.conf
echo "--- units"; systemctl is-active crio kubelet 2>&1; systemctl --failed --no-legend 2>&1
echo "--- kubelet (last 40)"; journalctl -u kubelet --no-pager -n 40 2>&1
echo "--- crio (last 30)"; journalctl -u crio --no-pager -n 30 2>&1
echo "--- containers"; crictl ps -a 2>&1 | head -20
echo "--- images"; crictl images 2>&1 | head -20
'
node_ssh() {
  timeout --kill-after=10 90 ssh -i "$LAB_DIR/admin-key" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
    -o LogLevel=ERROR -o ConnectTimeout=10 -o BatchMode=yes "dciab@$1" sudo bash -s 2>&1 <<<"$NODE_SCRIPT" \
    | sed -E -e 's/(--token|--discovery-token-ca-cert-hash|--certificate-key)[ =][^ ]+/\1 <masked>/g' \
        -e 's/(Using token:) *[^ ]+/\1 <masked>/g' || true
}

# The machines, as name, creation time, VM ID and address (tab-separated; a field may be empty),
# from whichever cluster holds them: the bootstrap cluster until the move, MGMT after it.
node_rows() {
  local where
  for where in bootstrap mgmt; do
    sudo test -s "$STATE/$where.kubeconfig" || continue
    sk "$where" --request-timeout=30s -n cluster-mgmt get proxmoxmachines -o json 2>/dev/null | python3 -c 'import json, sys
items = json.load(sys.stdin)["items"]
for o in items:
    ips = [a.get("address", "") for a in (o.get("status") or {}).get("addresses") or [] if a.get("type") == "InternalIP"]
    print("\t".join([o["metadata"]["name"], o["metadata"]["creationTimestamp"],
                     str((o.get("spec") or {}).get("virtualMachineID") or ""), (ips or [""])[0]]))
sys.exit(0 if items else 1)' 2>/dev/null && return 0
  done
  return 0
}

# KCP replaces a machine that has no Node after its startup timeout, so a failed run often ends
# with a fresh one: wait until the youngest is 8 minutes old (well past a good kubeadm init)
# before asking (lab run 49027852309: one 2 minutes old, nothing to read). KCP may still replace
# one during the wait; the list is read again after it.
node_diagnostics() {
  export PVE_NODE; PVE_NODE="$(lab_get proxmox.node)" || return 0
  (
    pve_init || exit 0   # a subshell: pve_init's lab_die stays in it
    local rows name created vmid ip t age youngest=999999
    rows="$(node_rows)"
    [[ -n "$rows" ]] || { echo "== MGMT's machines: none to ask"; exit 0; }
    while IFS=$'\t' read -r name created vmid ip; do
      t="$(date -d "$created" +%s 2>/dev/null)" || continue
      age=$(( $(date +%s) - t ))
      if (( age < youngest )); then youngest=$age; fi
    done <<<"$rows"
    if (( youngest < 480 )); then
      echo "== MGMT's machines: the youngest is ${youngest}s old; waiting $(( 480 - youngest ))s"
      sleep $(( 480 - youngest ))
      rows="$(node_rows)"
    fi
    local budget=$(( SECONDS + 540 ))   # with the wait, inside the step's 20 minutes
    while IFS=$'\t' read -r name created vmid ip; do
      [[ -n "$name" ]] || continue
      (( SECONDS < budget )) || { echo "== $name: skipped (out of time)"; continue; }
      echo "== $name (VM ${vmid:-none yet}, ${ip:-no address yet}, created $created)"
      [[ -n "$vmid" ]] && guest_run "$vmid" cloud-init status --long
      [[ -n "$ip" ]] && node_ssh "$ip"
    done <<<"$rows"
  ) || true
}

# After a failed step, before Clean up deletes the evidence: where the cluster stands, why, and
# the controllers' logs, on whichever cluster holds it (lab run 48952003959 timed out waiting for
# ControlPlaneInitialized with nothing to show why).
diagnostics() {
  local where tmp vip has_cluster
  for where in bootstrap mgmt; do
    sudo test -s "$STATE/$where.kubeconfig" || { echo "== $where: no kubeconfig"; continue; }
    echo "== $where: Cluster API objects"
    sk "$where" --request-timeout=30s get cluster,kcp,md,machines,proxmoxmachines,proxmoxclusters -A -o wide 2>&1 || true
    has_cluster=0
    [[ -n "$(sk "$where" --request-timeout=30s get clusters -A --no-headers 2>/dev/null)" ]] && has_cluster=1
    if (( has_cluster )); then
      echo "== $where: conditions that aren't True (some are normal when False: Paused, Deleting, RollingOut, Scaling*)"
      sk "$where" --request-timeout=30s get cluster,kcp,machines,proxmoxmachines,proxmoxclusters -A -o json 2>/dev/null \
        | python3 -c 'import json, sys
for o in json.load(sys.stdin)["items"]:
      name = o["kind"] + "/" + o["metadata"]["name"]
      for c in (o.get("status") or {}).get("conditions") or []:
          if c.get("status") != "True":
              print("%s: %s=%s %s: %s" % (name, c.get("type"), c.get("status"), c.get("reason", ""), c.get("message", "")))' 2>/dev/null || true
    fi
    echo "== $where: recent events"
    sk "$where" --request-timeout=30s get events -A --sort-by=.lastTimestamp 2>&1 | tail -40 || true
    local ns deploy ns_deploy
    for ns_deploy in capmox-system/capmox-controller-manager capi-system/capi-controller-manager \
        capi-kubeadm-control-plane-system/capi-kubeadm-control-plane-controller-manager \
        capi-kubeadm-bootstrap-system/capi-kubeadm-bootstrap-controller-manager; do
      ns=${ns_deploy%/*}; deploy=${ns_deploy#*/}
      echo "== $where: $deploy (last 80 lines)"
      sk "$where" --request-timeout=60s -n "$ns" logs "deploy/$deploy" --all-containers --tail=80 2>&1 || true
    done
    (( has_cluster )) || continue
    # The workload cluster, once kubeadm wrote its kubeconfig: is the API at the VIP up, and the nodes?
    vip="$(sk "$where" --request-timeout=30s -n cluster-mgmt get cluster mgmt -o jsonpath='{.spec.controlPlaneEndpoint.host}' 2>/dev/null || true)"
    if [[ -n "$vip" ]]; then
      echo "== the VIP $vip: /readyz from this host"
      curl -sk --connect-timeout 5 --max-time 10 -w ' (HTTP %{http_code})\n' "https://$vip:6443/readyz" 2>&1 || echo "no answer"
    fi
    tmp="$(mktemp -p "$LAB_DIR")"
    if sk "$where" --request-timeout=30s -n cluster-mgmt get secret mgmt-kubeconfig -o jsonpath='{.data.value}' 2>/dev/null | base64 -d > "$tmp" && [[ -s "$tmp" ]]; then
      echo "== MGMT: nodes and pods that aren't Running"
      kubectl --kubeconfig "$tmp" --request-timeout=20s get nodes -o wide 2>&1 || true
      kubectl --kubeconfig "$tmp" --request-timeout=20s get pods -A --field-selector=status.phase!=Running,status.phase!=Succeeded 2>&1 || true
    fi
    rm -f "$tmp"
  done
  node_diagnostics
}

# save_capmox_logs WHERE TAG: CAPMOX's current and previous container logs on WHERE, to
# $LAB_DIR/capmox-WHERE-TAG.log. Returns 2 when WHERE has no kubeconfig or no CAPMOX
# controller, 1 when the lookup or the log read fails. Each request is bounded.
save_capmox_logs() {
  local where=$1 log="$LAB_DIR/capmox-$1-$2.log" found
  sudo test -s "$STATE/$where.kubeconfig" || return 2
  found="$(sk "$where" --request-timeout=30s -n capmox-system get deploy/capmox-controller-manager --ignore-not-found -o name)" || return 1
  [[ -n "$found" ]] || return 2
  sk "$where" --request-timeout=120s -n capmox-system logs deploy/capmox-controller-manager --all-containers --tail=-1 > "$log" || return 1
  # Only the container before this one; absent when it never restarted.
  sk "$where" --request-timeout=120s -n capmox-system logs deploy/capmox-controller-manager --all-containers --previous >> "$log" 2>/dev/null || true
}

denials() {
  local where rc log built=0 checked=0 failed=() logs=()
  for where in bootstrap mgmt; do
    if sudo test -s "$STATE/$where.kubeconfig"; then built=1; fi
  done
  if (( ! built )); then
    echo "no cluster was built (an earlier step failed): no CAPMOX logs to check"
    return 0
  fi
  for where in bootstrap mgmt; do
    rc=0; save_capmox_logs "$where" final || rc=$?
    case $rc in
      0) checked=$((checked + 1)) ;;
      2) echo "$where: no CAPMOX controller to check" ;;
      *) echo "lab: can't read CAPMOX's controller or logs on $where; scanning the saved logs first" >&2; failed+=("$where") ;;
    esac
  done
  for log in "$LAB_DIR"/capmox-*.log; do
    if [[ -e "$log" ]]; then logs+=("$log"); fi
  done
  if (( ${#logs[@]} )) && ! capmox_denials "${logs[@]}"; then
    lab_die "CAPMOX hit Proxmox permission failures (above): a privilege is missing from docs/PROXMOX.md"
  fi
  if (( ${#failed[@]} )); then
    if (( ${#logs[@]} )); then
      lab_die "can't read CAPMOX's controller or logs on ${failed[*]} (the saved logs had no permission failure)"
    fi
    lab_die "can't read CAPMOX's controller or logs on ${failed[*]} (no saved logs)"
  fi
  if (( ${#logs[@]} == 0 )); then
    [[ "${EARLIER_FAILED:-}" != 1 ]] || { echo "no CAPMOX controller ran (an earlier step failed before one did): nothing to check"; return 0; }
    lab_die "no CAPMOX controller was found to check"
  fi
  echo "CAPMOX's Proxmox calls: no permission failures (${#logs[@]} log(s) scanned, $checked live controller(s))"
}

# Stops and removes the systemd units dciab seed installs (dciab-registry from its Quadlet
# .container, dciab-services from its .kube, dciab-services-addresses), whatever left them.
unseed() {
  local units=(dciab-registry.service dciab-services.service dciab-services-addresses.service) u
  for u in "${units[@]}"; do sudo systemctl stop "$u" 2>/dev/null || true; done
  # Every dciab-* file in Quadlet's folder: the .kube unit has its YAML beside it. Each step
  # checks itself: down calls this as "( unseed ) ||", where set -e doesn't stop on a failure.
  local left
  if sudo test -d /etc/containers/systemd; then
    sudo find /etc/containers/systemd -maxdepth 1 -name 'dciab-*' -delete || lab_die "can't delete seed's Quadlet files"
    left="$(sudo find /etc/containers/systemd -maxdepth 1 -name 'dciab-*')"
    [[ -z "$left" ]] || lab_die "seed's Quadlet files are still there: $left"
  fi
  sudo rm -f /etc/systemd/system/dciab-services-addresses.service || lab_die "can't delete dciab-services-addresses.service"
  sudo systemctl daemon-reload || lab_die "systemctl daemon-reload failed"
  for u in "${units[@]}"; do
    if systemctl is-active --quiet "$u"; then lab_die "$u still runs after unseed"; fi
  done
}

down() {
  local unseeded=1
  export PVE_NODE; PVE_NODE="$(lab_get proxmox.node)"
  if sk mgmt -n cluster-mgmt get cluster mgmt >/dev/null 2>&1; then sk mgmt -n cluster-mgmt delete cluster mgmt --wait=false
  elif sk bootstrap -n cluster-mgmt get cluster mgmt >/dev/null 2>&1; then sk bootstrap -n cluster-mgmt delete cluster mgmt --wait=false; fi
  # Wait for MGMT's VMs to go; leftovers (below) decides. A subshell: pve_init's lab_die must
  # not skip the rest of the cleanup.
  ( pve_init && pve_wait_vms_gone mgmt- "$PVE_NODE" 900 ) || true
  # A moved MGMT deletes itself: the controllers deleting its machines run on them, and stop
  # when the last control plane nodes go, so its last VMs stay. Destroy what is left as the
  # janitor (pve_sweep), as cluster.sh does for lab01; leftovers still checks afterwards.
  ( pve_sweep mgmt- ) || echo "down: couldn't destroy every MGMT VM (above); leftovers decides" >&2
  sudo env KIND_EXPERIMENTAL_PROVIDER=podman kind delete cluster --name dciab-bootstrap || true
  # seed's registry and DNS run as systemd units (Restart=always): podman rm alone lets systemd
  # start them again, and the runner then never passes its cleanup (no root containers left), so
  # no job is picked up. seed --remove stops and removes them; unseed is the fallback for what
  # it can't remove (no state, or a seed that stopped half-way).
  if [[ -f "$CONFIG" ]] && sudo test -d "$STATE"; then
    rootenv "$ROOT/dciab" seed "$CONFIG" --remove --state "$STATE" 2>&1 || true
  fi
  ( unseed ) || unseeded=0   # a subshell: its lab_die must not skip the rest of the cleanup
  for n in $(sudo podman ps -a --format '{{.Names}}' | grep -E '^dciab' || true); do sudo podman rm -f "$n"; done
  for p in $(sudo podman pod ps --format '{{.Name}}' | grep -E '^dciab' || true); do sudo podman pod rm -f "$p"; done
  # seed puts the DNS service addresses on the bootstrap interface, the one on the offline VNet:
  # removed from whichever interface holds them, so this works when that interface is gone too.
  local a dev
  for a in $(lab_get offline.dnsServiceIPs | jq -r '.[]'); do
    for dev in $(ip -j -4 addr show | jq -r --arg a "$a" '.[] | select(any(.addr_info[]?; .local == $a)) | .ifname'); do
      sudo ip addr del "$a/$(lab_get offline.prefix)" dev "$dev" 2>/dev/null || true
    done
  done
  sudo firewall-cmd --reload || true
  leftovers
  (( unseeded )) || lab_die "seed's systemd units are still there (above): the runner can't clean up until they go"
}

# After down: MGMT's VMs are gone and CAPMOX deleted every bootstrap ISO it uploaded
# (local:iso/user-data-<vmid>.iso) with its machine, so none is left for a VM that no longer exists.
# Both from the node's own lists (pve_vms): /cluster/resources lags, and a row without its name
# yet could pass the check while a VM remains. A list that can't be read is read once more
# (lab_retry_once, as pve_wait_vms_gone retries), then fails the check.
leftovers() {
  export PVE_NODE; PVE_NODE="$(lab_get proxmox.node)"; pve_init
  local left vms isos orphans start
  left="$(lab_retry_once pve_vms_named mgmt- "$PVE_NODE")" || lab_die "can't list the VMs on $PVE_NODE: can't tell whether MGMT VMs are left"
  [[ -z "$left" ]] || lab_die "MGMT VMs are still on Proxmox: $(paste -sd, <<<"$left" | sed 's/,/, /g')"
  # CAPMOX may delete a VM before its ISO: give the ISO deletes 3 minutes to settle.
  start="$(date +%s)"
  while :; do
    vms="$(lab_retry_once pve_vms "$PVE_NODE")" || lab_die "can't list the VMs on $PVE_NODE: can't tell which ISOs are orphaned"
    isos="$(lab_retry_once pve GET "/nodes/$PVE_NODE/storage/local/content?content=iso")" || lab_die "can't list the ISOs on $PVE_NODE's local storage"
    orphans="$(jq -r --argjson vms "$vms" '[$vms[].vmid | tostring] as $ids
      | .[] | .volid | select(test("^local:iso/user-data-[0-9]+\\.iso$"))
      | select((capture("user-data-(?<id>[0-9]+)").id) as $id | $ids | index($id) | not)' <<<"$isos")"
    [[ -n "$orphans" ]] || break
    (( $(date +%s) - start < 180 )) \
      || lab_die "bootstrap ISOs left on local for VMs that no longer exist: $(tr '\n' ' ' <<<"$orphans")"
    sleep 10
  done
  echo "no MGMT VMs and no orphaned user-data ISOs left"
}

case "${1:-}" in
  vnet) vnet ;; payload) payload ;; config) shift; config "$@" ;; token) token ;; seed) seed ;; mgmt) mgmt ;;
  checks) checks ;; diagnostics) diagnostics ;; egress) egress ;; rerun) rerun ;; denials) denials ;; down) down ;; leftovers) leftovers ;;
  *) sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2; exit 2 ;;
esac
