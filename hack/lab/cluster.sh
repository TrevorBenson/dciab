#!/usr/bin/env bash
# A real cluster on Proxmox from the dciab-proxmox class (task 0003's steps), one subcommand
# per step so a workflow shows each result and time:
#
#   hack/lab/cluster.sh kind                     a throwaway kind management cluster
#   hack/lab/cluster.sh values TEMPLATE_NAME     sweep; the cluster's values, secrets and CA
#   hack/lab/cluster.sh build                    helm install; wait for the first control plane node
#   hack/lab/cluster.sh cilium                   Cilium and kubelet-csr-approver; wait for every Machine
#   hack/lab/cluster.sh checks                   kube-proxy replacement, CIDRs, services, VIP, nodes
#   hack/lab/cluster.sh replace                  replace a worker, then a control plane node
#   hack/lab/cluster.sh down                     delete the Cluster, uninstall, wait for the VMs to go,
#                                                delete kind; fails if a lab01 VM had to be swept (or
#                                                the VM list can't be read)
#   hack/lab/cluster.sh sweep                    destroy any lab01-* VM left on Proxmox
#
# Environment: PVE_* (hack/lab/pve.sh: to look at VMs), JANITOR_TOKEN_ID and
# JANITOR_TOKEN_SECRET (for sweep, values and down), CAPMOX_TOKEN_ID and CAPMOX_TOKEN_SECRET (the
# credentials Secret CAPMOX uses), handoff/lab/network.yaml.
# State lives in $LAB_DIR (default ~/.dciab-ci); nothing is written to the repository.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck disable=SC1091
. "$ROOT/hack/lab/pve.sh"
LAB_DIR="${LAB_DIR:-$HOME/.dciab-ci}"; mkdir -p "$LAB_DIR"; chmod 700 "$LAB_DIR"
export KUBECONFIG="$LAB_DIR/kind.kubeconfig"
KIND=dciab-ci NS=cluster-lab01 NAME=lab01
WK="$LAB_DIR/$NAME.kubeconfig"
MGMT_LIMIT="${MILESTONE_LIMIT:-1800}"   # seconds any one wait may take
now() { date +%s; }
note() { echo "[$(( $(now) - ${T0:-$(now)} ))s] $*"; }
wk() { kubectl --kubeconfig "$WK" "$@"; }
vip() { lab_get clusters.lab01.apiVIP; }

kind_up() {
  sudo env KIND_EXPERIMENTAL_PROVIDER=podman kind create cluster --name "$KIND" --kubeconfig "$KUBECONFIG"
  sudo chown "$(id -u):$(id -g)" "$KUBECONFIG"
  DCIAB_E2E_MANAGEMENT_ONLY=1 "$ROOT/hack/e2e/run.sh"
}

# lab_values TEMPLATE_VMID SSH_PUBLIC_KEY CA_FILE: prints lab01's capi-cluster values. What
# dciab cluster-values derives (the Kubernetes version, mirrored registries, Pod Security
# exemptions) comes from the same place it does (bundle.lock, lib/dciab_cluster), so the lab
# values meet the chart's schema as it changes (#320).
lab_values() {
  TPL="${1:?template VMID}" PUB="${2:?ssh public key}" CA="${3:?CA file}" PYTHONPATH="$ROOT/lib" python3 - <<'PY'
import os, yaml
from dciab_cluster.values import POD_SECURITY_EXEMPT, load_lock
lock = load_lock()
n = yaml.safe_load(open(os.environ.get("LAB_NETWORK", "handoff/lab/network.yaml")))
c, net, px = n["clusters"]["lab01"], n["network"], n["proxmox"]
machine = {"cpu": 2, "memoryGiB": 4, "diskGiB": 25}
print(yaml.safe_dump({
    "name": "lab01", "class": "proxmox", "kubernetesVersion": lock["kubernetes"]["version"],
    "apiVIP": c["apiVIP"], "podCIDR": c["podCIDR"], "serviceCIDR": c["serviceCIDR"],
    "nodes": {"registryMirror": "mirror.invalid", "mirroredRegistries": list(lock["mirroredRegistries"]),
              "trustBundle": open(os.environ["CA"]).read(),
              "ntpServers": net["ntp"], "sshAuthorizedKeys": [os.environ["PUB"]], "dnsServers": net["dns"]},
    "podSecurity": {"exemptNamespaces": list(POD_SECURITY_EXEMPT)},
    "network": {"nodeIPRange": c["nodeIPRange"], "prefix": net["prefix"], "gateway": net["gateway"]},
    "controlPlane": {"replicas": 3, "machine": machine},
    "workerPools": [{"name": "general", "replicas": 1, "machine": machine}],
    "proxmox": {"allowedNodes": [px["node"]], "templateNode": px["node"], "templateID": int(os.environ["TPL"]),
                "storage": px["storage"], "bridge": px["bridge"]},
}, sort_keys=False))
PY
}

values() {
  local tpl_name="${1:?template name}" tpl pub
  export PVE_NODE; PVE_NODE="$(lab_get proxmox.node)"; pve_init
  tpl="$(pve_vmid_by_name "$tpl_name" "$PVE_NODE")" || lab_die "can't look up $tpl_name"
  [[ -n "$tpl" ]] || lab_die "no template called $tpl_name on $PVE_NODE"
  sweep   # lab01 VMs a run that died left behind would hold its addresses
  ssh-keygen -q -t ed25519 -N '' -f "$LAB_DIR/node-key" <<<y >/dev/null 2>&1 || true
  pub="$(cat "$LAB_DIR/node-key.pub")"
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 2 -subj "/CN=DCiaB lab CA" \
    -keyout "$LAB_DIR/ca.key" -out "$LAB_DIR/ca.crt" 2>/dev/null
  lab_values "$tpl" "$pub" "$LAB_DIR/ca.crt" > "$LAB_DIR/$NAME-values.yaml"
  helm lint "$ROOT/charts/capi-cluster" -f "$LAB_DIR/$NAME-values.yaml"
  kubectl create namespace "$NS"
  : "${CAPMOX_TOKEN_ID:?}" "${CAPMOX_TOKEN_SECRET:?}"
  kubectl -n "$NS" create secret generic "$NAME-proxmox-credentials" \
    --from-literal=url="${PVE_URL%/api2/json}" --from-literal=token="$CAPMOX_TOKEN_ID" --from-literal=secret="$CAPMOX_TOKEN_SECRET" >/dev/null
  echo "values for $NAME: template $tpl_name = VMID $tpl"
}

build() {
  T0="$(now)"
  helm upgrade --install "$NAME" "$ROOT/charts/capi-cluster" -n "$NS" -f "$LAB_DIR/$NAME-values.yaml"
  local seen=""
  have() { case "$seen" in *"|$1|"*) ;; *) seen="$seen|$1|"; note "milestone: $1" ;; esac; }
  # Like dciab mgmt: wait for the first control plane node and the API at the VIP, not for
  # every Machine. Nodes stay NotReady until the cilium step gives them a CNI, and the health
  # check replaces a node NotReady for 5 minutes, so waiting for them here never ends (#322).
  local conds
  while (( $(now) - T0 < MGMT_LIMIT )); do
    conds="$(kubectl -n "$NS" get cluster "$NAME" -o jsonpath='{range .status.conditions[*]}{.type}={.status}{"\n"}{end}' 2>/dev/null || true)"
    grep -q '^TopologyReconciled=True' <<<"$conds" && have topology
    [[ "$(kubectl -n "$NS" get proxmoxmachines --no-headers 2>/dev/null | wc -l)" -ge 1 ]] && have proxmoxmachine
    grep -q '^ControlPlaneInitialized=True' <<<"$conds" && have control-plane-initialized
    if [[ "$seen" == *"|control-plane-initialized|"* ]] && curl -fsk -m 3 "https://$(vip):6443/readyz" >/dev/null 2>&1; then
      have api-vip; break
    fi
    sleep 15
  done
  [[ "$seen" == *"|api-vip|"* ]] || { diagnostics; lab_die "no initialized control plane at the VIP after ${MGMT_LIMIT}s (milestones:$seen)"; }
  kubectl -n "$NS" get secret "$NAME-kubeconfig" -o jsonpath='{.data.value}' | base64 -d > "$WK"; chmod 600 "$WK"
}

# Waits until all 4 of lab01's Machines (3 control plane, 1 worker) are Running.
# Its own deadline: the add-on installs before it have their own.
all_running() {
  local total running start
  start="$(now)"
  while (( $(now) - start < MGMT_LIMIT )); do
    total="$(kubectl -n "$NS" get machines --no-headers 2>/dev/null | wc -l)"
    running="$(kubectl -n "$NS" get machines --no-headers 2>/dev/null | grep -c Running || true)"
    if (( total >= 4 && running == total )); then note "milestone: all-running"; return 0; fi
    sleep 15
  done
  diagnostics; lab_die "not all Machines Running after ${MGMT_LIMIT}s"
}

diagnostics() {
  kubectl -n "$NS" get cluster,kcp,md,machines,proxmoxmachines -o wide || true
  # Why the control plane doesn't grow: its conditions (etcd, components) and the kubelet CSRs.
  kubectl -n "$NS" get kcp -o jsonpath='{range .items[*].status.conditions[*]}{.type}={.status} {.reason}: {.message}{"\n"}{end}' || true
  [[ -s "$WK" ]] && { wk get csr || true; }
  kubectl -n capi-kubeadm-control-plane-system logs deploy/capi-kubeadm-control-plane-controller-manager --tail=60 || true
  kubectl -n capmox-system logs deploy/capmox-controller-manager --tail=100 || true
  kubectl -n capi-system logs deploy/capi-controller-manager --tail=100 || true
}

# Like dciab mgmt's cilium step: the CNI, then kubelet-csr-approver, then the wait for every node.
# The class turns on serverTLSBootstrap, and the control plane controller reaches etcd through
# the kubelet, so without approved serving certificates lab01 stays at one control plane node
# (lab run 46224098839: 2 of 4 nodes after 20 minutes).
cilium() {
  T0="$(now)"
  local v="$LAB_DIR/$NAME-values.yaml"
  "$ROOT/addons/cilium/install.sh" "$v" --no-wait "$WK"
  "$ROOT/addons/kubelet-csr-approver/install.sh" "$v" "$WK"
  "$ROOT/addons/cilium/install.sh" "$v" --wait "$WK" || { diagnostics; lab_die "lab01's nodes didn't all join (above)"; }
  all_running
  wk wait node --all --for=condition=Ready --timeout=10m
}

# Each check says what it checks and why it failed: under pipefail a pipeline takes the exit code
# of a kubectl that fails on purpose (NotFound), and set -e then ends the job without a word.
checks() {
  local out
  echo "check: no kube-proxy (the class skips it; Cilium replaces it)"
  if out="$(wk -n kube-system get ds kube-proxy 2>&1)"; then
    lab_die "kube-proxy is running: $out"
  fi
  grep -q NotFound <<<"$out" || lab_die "can't tell whether kube-proxy runs: $out"
  echo "check: Cilium's kube-proxy replacement"
  out="$(wk -n kube-system exec ds/cilium -c cilium-agent -- cilium-dbg status)" || lab_die "cilium-dbg status failed: $out"
  grep -E 'KubeProxyReplacement: +True' <<<"$out" || lab_die "KubeProxyReplacement isn't True: $(grep KubeProxyReplacement <<<"$out")"
  echo "check: node pod CIDRs inside the cluster's pod CIDR"
  python3 - "$(wk get nodes -o json)" "$(lab_get clusters.lab01.podCIDR)" <<'PY'
import ipaddress, json, sys
nodes, pod = json.loads(sys.argv[1]), ipaddress.ip_network(sys.argv[2])
for n in nodes["items"]:
    assert all(ipaddress.ip_network(c).subnet_of(pod) for c in n["spec"]["podCIDRs"]), n["metadata"]["name"]
PY
  echo "check: a Service reaches its pods"
  wk create deploy web --image=registry.k8s.io/e2e-test-images/agnhost:2.53 --replicas=2 -- /agnhost netexec --http-port=8080
  wk expose deploy web --port=80 --target-port=8080
  wk rollout status deploy/web --timeout=5m
  wk run cl --restart=Never --image=registry.k8s.io/e2e-test-images/agnhost:2.53 --command -- /agnhost connect web.default.svc.cluster.local:80 --timeout=15s
  wk wait --for=jsonpath='{.status.phase}'=Succeeded pod/cl --timeout=3m
  wk delete deploy/web svc/web pod/cl --wait=false
  echo "check: one kube-vip leader holds the VIP"
  out="$(wk -n kube-system get lease plndr-cp-lock -o jsonpath='{.spec.holderIdentity}')" || lab_die "can't read kube-vip's lease"
  [[ "$out" == *lab01* ]] || lab_die "kube-vip's lease holder is '$out', not a lab01 node"
  echo "checks ok"
}

# replace KIND: delete a Machine and wait until the cluster is whole again.
replace_one() {
  local sel="$1" machine start
  machine="$(kubectl -n "$NS" get machines --no-headers | awk -v s="$sel" '$1 ~ s {print $1; exit}')"
  [[ -n "$machine" ]] || lab_die "no Machine matching $sel"
  start="$(now)"; kubectl -n "$NS" delete machine "$machine" --wait=false
  until ! kubectl -n "$NS" get machine "$machine" >/dev/null 2>&1 \
     && [[ "$(kubectl -n "$NS" get machines --no-headers | grep -c Running)" == 4 ]]; do
    (( $(now) - start < MGMT_LIMIT )) || { diagnostics; lab_die "replacing $machine took over ${MGMT_LIMIT}s"; }
    sleep 10
  done
  echo "replaced $machine in $(( $(now) - start ))s"
}

replace() {
  local fails=0 pid
  ( while :; do wk get --raw /readyz --request-timeout=4s >/dev/null 2>&1 || echo F >> "$LAB_DIR/readyz.fail"; sleep 5; done ) &
  pid=$!
  : > "$LAB_DIR/readyz.fail"
  replace_one "-general-"
  replace_one "^$NAME-[a-z0-9]{5}-[a-z0-9]{5}$"
  kill "$pid" 2>/dev/null || true
  fails="$(wc -l < "$LAB_DIR/readyz.fail")"
  echo "/readyz failures through the VIP while replacing: $fails"
  wk get nodes
}

# sweep: destroys every VM named lab01-* on the Proxmox node, and the bootstrap ISOs CAPMOX
# made for them. Only for what CAPI didn't delete: before a build (a run that died left them)
# and after down's wait. Only lab01's own names: no other job uses them (the dciab-lab group).
# As the lab's janitor token (handoff/LAB.md), the identity for removing leftover CI VMs.
sweep() {
  : "${JANITOR_TOKEN_ID:?the janitor token (lab-write)}" "${JANITOR_TOKEN_SECRET:?the janitor token (lab-write)}"
  local PVE_TOKEN_ID="$JANITOR_TOKEN_ID" PVE_TOKEN_SECRET="$JANITOR_TOKEN_SECRET"
  export PVE_NODE; PVE_NODE="$(lab_get proxmox.node)"; pve_init
  local ids id isos left Q="/nodes/$PVE_NODE/qemu"
  ids="$(pve_vms_named "$NAME-" "$PVE_NODE")" || lab_die "can't list the VMs on $PVE_NODE"
  for id in $ids; do
    echo "sweep: destroying VM $id ($NAME-*) on $PVE_NODE"
    # A stopped VM refuses stop: that's fine, the delete below is what has to work.
    ( pve_wait "$(pve POST "$Q/$id/status/stop" | tr -d '"')" 120 ) >/dev/null 2>&1 || true
    pve_wait "$(pve DELETE "$Q/$id?purge=1&destroy-unreferenced-disks=1" | tr -d '"')" 300
    # CAPMOX may have deleted it already: the check below is what decides.
    pve DELETE "/nodes/$PVE_NODE/storage/local/content/local:iso/user-data-$id.iso" >/dev/null 2>&1 || true
  done
  pve_wait_vms_gone "$NAME-" "$PVE_NODE" 60
  [[ -n "$ids" ]] || return 0
  # Once the VM is gone nothing ties its ISO to lab01 any more, so a failed delete is reported now.
  isos="$(pve GET "/nodes/$PVE_NODE/storage/local/content?content=iso")" || lab_die "can't list the ISOs on $PVE_NODE's local storage"
  left="$(jq -r --arg ids "$ids" '($ids | split("\n") | map("local:iso/user-data-" + . + ".iso")) as $want
    | .[] | .volid | select(. as $v | $want | index($v))' <<<"$isos")"
  [[ -z "$left" ]] || lab_die "sweep: delete these by hand, their VMs are gone: $(tr '\n' ' ' <<<"$left")"
}

# Deletes the Cluster (the chart keeps it on uninstall, so uninstalling alone leaves the VMs),
# uninstalls, and deletes kind. Fails if lab01's VMs had to be swept, or if that can't be told
# (from the node's own VM list: /cluster/resources lags and can list a VM without its name).
down() {
  local gone=0
  kubectl -n "$NS" delete cluster "$NAME" --wait --timeout 15m 2>&1 || true
  helm -n "$NS" uninstall "$NAME" --wait --timeout 10m 2>&1 || true
  export PVE_NODE; PVE_NODE="$(lab_get proxmox.node)"
  # A subshell: pve_init's lab_die must not skip deleting the kind cluster.
  ( pve_init && pve_wait_vms_gone "$NAME-" "$PVE_NODE" 600 ) && gone=1
  (( gone )) || ( sweep ) || true
  sudo env KIND_EXPERIMENTAL_PROVIDER=podman kind delete cluster --name "$KIND" || true
  (( gone )) || lab_die "CAPI didn't delete $NAME's VMs from $PVE_NODE (above; swept)"
  echo "no $NAME VMs left on $PVE_NODE"
}

case "${1:-}" in
  kind) kind_up ;; values) shift; values "$@" ;; build) build ;; cilium) cilium ;; checks) checks ;; sweep) sweep ;;
  replace) replace ;; down) down ;;
  *) sed -n '2,15p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2; exit 2 ;;
esac
