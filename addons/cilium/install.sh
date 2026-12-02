#!/usr/bin/env bash
# Install or upgrade Cilium on one DCiaB cluster.
#
#   addons/cilium/install.sh <capi-cluster values> <kubeconfig>              install, then wait for nodes Ready
#   addons/cilium/install.sh <capi-cluster values> --no-wait <kubeconfig>    install only
#   addons/cilium/install.sh <capi-cluster values> --wait <kubeconfig>       only wait for nodes Ready
#   addons/cilium/install.sh <capi-cluster values> --template                render the manifests; no cluster needed
#   addons/cilium/install.sh <capi-cluster values> --print-values            print the per-cluster values
#
# <capi-cluster values> is the values file the cluster was created with (charts/capi-cluster).
# The chart version and source come from bundle.lock; DCiaB's defaults from values.yaml here.
# With DCIAB_PAYLOAD set (an archive payload folder), the chart comes from its charts/.
# DCIAB_NODE_WAIT_MINUTES (default 20) is how long to wait for every node to register.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"

usage() {
  sed -n '3,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2
  exit 2
}
# --no-wait and --wait split install from the node wait, for clusters whose control plane only
# grows once kubelet-csr-approver runs (serverTLSBootstrap: the control plane controller reaches
# etcd through the kubelet, which serves nothing until its serving certificate is approved).
install=1 wait=1
if [[ $# -eq 3 && ( "$2" == --no-wait || "$2" == --wait ) ]]; then
  [[ "$2" == --no-wait ]] && wait=0 || install=0
  set -- "$1" "$3"
fi
[[ $# -eq 2 ]] || usage
cluster_values="$1"
mode="$2"
[[ -f "$cluster_values" ]] || { echo "install.sh: no such file: $cluster_values" >&2; exit 2; }

overrides="$(mktemp)"
trap 'rm -f "$overrides"' EXIT

# Per-cluster values, and the chart pin, from the cluster values and bundle.lock.
read -r version repo digest nodes < <(python3 - "$ROOT/bundle.lock" "$cluster_values" "$overrides" <<'PY'
import sys
import yaml

lock = yaml.safe_load(open(sys.argv[1]))
cluster = yaml.safe_load(open(sys.argv[2]))
for key in ("name", "apiVIP"):
    if not cluster.get(key):
        sys.exit(f"install.sh: {sys.argv[2]} has no {key}")
# The operator's replicas refuse to share a node, and while Cilium installs only control
# plane nodes may exist: one replica per control plane node, at most two. With --no-wait only
# the first may exist yet: install waits for one replica, and --wait for both (below).
cp = cluster.get("controlPlane", {}).get("replicas", 1)
values = {
    "k8sServiceHost": cluster["apiVIP"],
    "cluster": {"name": cluster["name"]},
    "operator": {"replicas": max(1, min(2, cp))},
}
yaml.safe_dump(values, open(sys.argv[3], "w"), sort_keys=False)
# Nodes the cluster should end up with: control plane plus every worker pool.
nodes = cluster.get("controlPlane", {}).get("replicas", 0) + sum(
    p.get("replicas", 0) for p in cluster.get("workerPools", []))
digest = lock.get("chartDigests", {}).get("cilium") or "-"
print(lock["charts"]["cilium"], lock["chartRepositories"]["cilium"], digest, nodes)
PY
)

# Fetch the pinned chart once and check its sha256 against bundle.lock (chartDigests).
workdir="$(mktemp -d)"
trap 'rm -f "$overrides"; rm -rf "$workdir"' EXIT
fetch_chart() {
  local tgz sum
  if [[ -n "${DCIAB_PAYLOAD:-}" ]]; then
    # Offline: the chart the archive vendored (build/archive.py charts).
    tgz="$DCIAB_PAYLOAD/charts/cilium-$version.tgz"
    [[ -f "$tgz" ]] || { echo "install.sh: $tgz: no such file in the payload" >&2; exit 1; }
  else
    helm pull cilium --repo "$repo" --version "$version" --destination "$workdir" >/dev/null
    tgz="$(ls "$workdir"/cilium-*.tgz)"
  fi
  sum="$(sha256sum "$tgz" | cut -d' ' -f1)"
  if [[ "$digest" == - ]]; then
    echo "install.sh: warning: bundle.lock has no chartDigests.cilium; this chart's sha256 is $sum" >&2
  elif [[ "$sum" != "$digest" ]]; then
    echo "install.sh: cilium $version chart sha256 is $sum, bundle.lock pins $digest; refusing" >&2
    exit 1
  fi
  echo "$tgz"
}
values=(--namespace kube-system --values "$HERE/values.yaml" --values "$overrides")

case "$mode" in
  --print-values)
    echo "# cilium $version from $repo"
    cat "$overrides"
    ;;
  --template)
    tgz="$(fetch_chart)"
    helm template cilium "$tgz" "${values[@]}"
    ;;
  -*)
    usage
    ;;
  *)
    kubeconfig="$mode"
    [[ -f "$kubeconfig" ]] || { echo "install.sh: no such kubeconfig: $kubeconfig" >&2; exit 2; }
    if (( install )); then
      echo "== cilium $version on $(KUBECONFIG="$kubeconfig" kubectl config current-context)"
      tgz="$(fetch_chart)"
      # Not helm's --wait: it wants every replica, and the operator's replicas each need a
      # node of their own, so on a control plane that is still growing (it grows only once
      # kubelet-csr-approver runs, after this) the second can't start. Wait instead for what
      # can be ready now: the agent on every node there is, and the operator Available (its
      # rollout lets half its replicas be missing). --wait waits for the rest, below.
      helm upgrade --install cilium "$tgz" "${values[@]}" --kubeconfig "$kubeconfig"
      kubectl --kubeconfig "$kubeconfig" -n kube-system rollout status ds/cilium --timeout=10m
      kubectl --kubeconfig "$kubeconfig" -n kube-system wait deploy/cilium-operator --for=condition=Available --timeout=10m
    fi
    (( wait )) || exit 0
    # Nodes still joining aren't listed yet, so wait for the expected count, then Ready.
    echo "== waiting for $nodes nodes to register and be Ready"
    registered=0
    wait_minutes="${DCIAB_NODE_WAIT_MINUTES:-20}"
    [[ "$wait_minutes" =~ ^[1-9][0-9]*$ ]] || { echo "install.sh: DCIAB_NODE_WAIT_MINUTES must be a whole number of minutes" >&2; exit 2; }
    for _ in $(seq 1 $(( wait_minutes * 6 ))); do
      registered="$(kubectl --kubeconfig "$kubeconfig" get nodes --no-headers 2>/dev/null | wc -l)"
      (( registered >= nodes )) && break
      sleep 10
    done
    if (( registered < nodes )); then
      echo "install.sh: only $registered of $nodes nodes registered after $wait_minutes minutes" >&2
      exit 1
    fi
    kubectl --kubeconfig "$kubeconfig" wait node --all --for=condition=Ready --timeout=10m
    # Every node is there now, so every agent and operator replica can be.
    kubectl --kubeconfig "$kubeconfig" -n kube-system rollout status ds/cilium --timeout=10m
    kubectl --kubeconfig "$kubeconfig" -n kube-system rollout status deploy/cilium-operator --timeout=10m
    kubectl --kubeconfig "$kubeconfig" get nodes -o wide
    ;;
esac
