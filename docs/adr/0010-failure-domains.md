# ADR 0010: Failure domains — placement, topology labels, minimum hosts, network and time

- Status: Accepted (2026-11-23), amended:
  - 2026-11-23: MachineHealthCheck moves from `r2` to `r1` (decision 10).
  - Amendment 2, 2026-11-23, in the implementation (decisions 2 and 10): vSphere zones are per cluster, selected by label; Proxmox `allowedNodes` are the cluster's domains' nodes; the Metal3 label-sync annotation goes in the template's metadata.
- Date: 2026-11-23

## Context

Before this ADR nothing placed machines or replicas with the hardware in mind: no failure-domain model, CAPMOX got every node as `allowedNodes`, and all three etcd members of MGMT or INFRA, and every Longhorn replica, could land on one hypervisor. The bare-Proxmox path is one host: hosts `dciab hypervisors` installs aren't clustered, and a clone on local storage can't leave the template's node. Node traffic shared one flat network, and nothing replaced the bootstrap host's NTP after the handoff [ADR 0001](0001-day0-hypervisors-and-services.md) requires.

[ADR 0008](0008-provider-pattern.md) decides the storage providers (the site's storage first, Longhorn only on local disks, never two layers of replication) and the StorageClasses; [ADR 0009](0009-backup-and-dr.md) decides backups. This ADR decides where machines and replicas go so that losing one host, rack or zone doesn't take quorum or the only copy with it. What the `r1` classes must carry has to land before the first release freezes them ([VERSIONING.md](../VERSIONING.md)).

## Decisions

### 1. A failure domain is a named set of hardware, declared once per site

`spec.failureDomains` lists the site's failure domains, each with a name and, per platform, its hardware: one PVE node on Proxmox, a compute cluster or DRS host group on vSphere, any name on Metal3 (bare-metal hosts name their domain). The name is the node's `topology.kubernetes.io/zone` (decision 3). Fields: [CONFIG.md](../CONFIG.md#specfailuredomains).

- **Granularity is the site's choice**: a host, rack, power feed or room, as long as each fails independently. On Proxmox, `r1` has one PVE node per domain, named after the node, because the Proxmox CSI driver reads the node name from the same label. Domains of several PVE nodes wait for CAPMOX failure domains (decision 2).
- **One list for the whole site**, so `rack-a` means the same rack to every cluster, VM or bare metal.
- **Clusters use all domains by default**; a cluster or worker pool may narrow the list (how a workload cluster stays in one room).
- **Fewer than three domains must be acknowledged** with `notHighlyAvailable.reason`, as ADR 0009 does for `offsite: none`, or `validate` errors. A warning alone is too easy to miss on a long run. Single- and two-host sites are allowed, and the docs say plainly they aren't highly available.

`topology.kubernetes.io/region` is set only on Proxmox, where the Proxmox CSI driver requires it; its value is the site name (`metadata.name`). Elsewhere a site is one region and the label isn't set.

### 2. How each platform places machines

Cluster API's model: the infrastructure cluster reports failure domains, KubeadmControlPlane spreads the control plane across them, and each MachineDeployment names one. DCiaB expands a worker pool into one MachineDeployment per domain, `<pool>-<domain>`, splitting replicas as evenly as it can (4 over 3 is 2+1+1).

| | Control plane spread | Worker placement |
| --- | --- | --- |
| **Metal3** (CAPM3) | Yes: `Metal3Cluster` failure domains, BareMetalHosts labelled per domain | MachineDeployment `failureDomain` |
| **vSphere** (CAPV), with domains | Yes: a `VSphereFailureDomain` and `VSphereDeploymentZone` per domain | MachineDeployment `failureDomain` |
| **vSphere**, no domains | Host spread by CAPV cluster modules (DRS anti-affinity) | Same |
| **Proxmox** (CAPMOX `v0.9.2`) | **Not in `r1`**; reported by `validate` and `dciab status` | Per-MachineDeployment `allowedNodes` |

Mechanics: [the ClusterClasses](../../charts/capi-clusterclasses/README.md#what-every-class-sets-up) and [capi-cluster](../../charts/capi-cluster/README.md). The decisions behind them:

- **Metal3**: CAPM3 takes a host from another domain when none is free in the chosen one, so `validate` checks hosts per domain.
- **vSphere zones are per cluster** (`<cluster>-<domain>`, labelled `dciab.io/cluster` and selected by it): both kinds are cluster-scoped, so an empty selector would take every cluster's zones and two Helm releases can't own one object. The site creates the tag categories, tags and DRS groups first; CAPV no longer does.
- **vSphere cluster modules are on for every vSphere site** (`EXP_NODE_ANTI_AFFINITY` in `bundle.lock`): most sites have DRS, so the safe setting is the default. A site without DRS sets `platform.vsphere.clusterModules: false`, and `validate` warns.
- **Proxmox workers** are pinned per MachineDeployment: a cluster's `allowedNodes` are its domains' nodes (none declared: the template's node), narrowed to one by a pool's `failureDomain`.
- **The Proxmox control plane ships unspread in `r1`.** CAPMOX `v0.9.2` zones are IP pools, not Cluster API failure domains, so three control plane VMs may share a host (upstream issue #717, PR #720). DCiaB reports the gap rather than work around it, and spreads it in `r2` once a CAPMOX release with failure domains is pinned: the first release shouldn't depend on an unreleased provider.
- **Spreading on Proxmox needs shared storage**: on node-local storage a clone can't leave the template's node. Clustering with shared storage (Ceph RBD, LVM over iSCSI or FC) is an `r1beta` gate (decision 7).

### 3. One topology label, set from the start

Nodes carry `topology.kubernetes.io/zone=<failure domain name>`, set as the table shows, and nothing in DCiaB uses another key. The label must be there before anything schedules, because Longhorn and the scheduler place replicas from it.

| Platform | Control plane nodes | Worker nodes |
| --- | --- | --- |
| Metal3 | CAPM3 label sync | same |
| vSphere, zones | vSphere CPI | same |
| vSphere, one cluster | not set | not set |
| Proxmox, one domain | kubelet `--node-labels`, the one PVE node | same |
| Proxmox, several domains | not set in `r1` | kubelet `--node-labels`, from the pool's `failureDomain` |

Cluster API syncs no zone label to Nodes. For Proxmox control plane nodes DCiaB waits for CAPMOX or Cluster API and revisits with `r2`, rather than write a label controller upstream will likely duplicate.

On Proxmox the Proxmox CSI driver requires `topology.kubernetes.io/region` (the site name) and `topology.kubernetes.io/zone` set to the PVE node name (needed for local-storage volumes). One PVE node per domain, named after it, keeps both meanings the same; on a single-domain site every node gets that node's name. On a multi-domain site the unlabelled control plane nodes can't attach local-storage volumes ([PROXMOX.md](../PROXMOX.md#the-proxmox-csi-plugins-token)).

### 4. How stateful services use the label

Services keep their own replicas apart by zone, and by host inside a zone; on `local` and `local-retain` (ADR 0008) that spread is all that stands between one host failure and data loss.

- **Longhorn** (local disks only): never two replicas on one node; hard zone anti-affinity only when the cluster has at least `replicaCount` zones with Longhorn nodes, so a volume can still become healthy; `replicaAutoBalance: best-effort`.
- **CloudNativePG, OpenBao (Raft), SeaweedFS masters, OpenSearch**: required pod anti-affinity on hostname and a zone spread constraint (`maxSkew: 1`; `DoNotSchedule` with 3 or more zones, `ScheduleAnyway` below). OpenBao has no redundancy zones (a Vault Enterprise feature), so placement is its only protection; OpenSearch adds shard allocation awareness on the zone.
- **SeaweedFS volume servers** get `-dataCenter=<site>` and `-rack=<zone>`; replication is `010` with 2 or more domains, `001` with one ([ADR 0009](0009-backup-and-dr.md)).

When the site's storage provides redundancy (vSphere CSI, Proxmox CSI on shared storage, ceph-csi, a vendor SAN), it keeps the disk safe but not the VM, so services still spread; StorageClasses use `WaitForFirstConsumer`, and vSphere CSI with zones needs the same topology tags.

### 5. Minimum hosts per tier

To survive the loss of one domain:

| Tier | Members | Domains | Below that |
| --- | --- | --- | --- |
| MGMT control plane (and Longhorn when it has no workers) | 3 | 3 | error without `notHighlyAvailable`, then a warning |
| INFRA control plane | 3 | 3 | same |
| INFRA workers (Longhorn, CloudNativePG, OpenBao, SeaweedFS, OpenSearch) | 3 or more | 3 | same |
| Workload cluster, 3 control plane nodes | 3 | 3 | warning |
| Workload cluster, 1 control plane node | 1 | 1 | the existing warning |

- **Two domains are a trap**: three members over two domains put two in one, and losing it loses quorum. Two-host sites protect workers and Longhorn replicas, not etcd, and need the same acknowledgement as one host.
- **Capacity is N+1**: the failed domain's VMs must fit on the others.
- **A full HA site needs at least three hypervisor hosts** (or three bare-metal hosts per control plane), each its own domain, with shared storage on Proxmox.

### 6. What `dciab validate` checks

Errors, where the config can't be right:

- an undeclared or duplicate domain;
- a Proxmox domain not named after its node;
- MachineDeployment names that break the name rules;
- fewer than three domains without `notHighlyAvailable`;
- installed Proxmox hosts the clones can't reach.

Warnings, where one failure hurts more than it looks:

- more control plane nodes than domains;
- Longhorn replicas over too few zones;
- too few Metal3 hosts in a domain;
- an unspread Proxmox control plane;
- cluster modules turned off;
- `notHighlyAvailable`, on every run.

[VALIDATE.md](../VALIDATE.md#the-checks) lists what is built.

`--live` adds: a node the Proxmox API doesn't know (an unclustered host); node-local storage with more than one allowed node; the N+1 capacity check (decision 5); vSphere tags, tag categories or DRS groups missing for a declared domain; no DRS where cluster modules are used. After the build, `dciab status` shows each Proxmox control plane machine's node ([CLI.md](../CLI.md#dciab-status-config---state-dir---output-textjson)).

The old datastore hint ("unless the datastore already replicates") is gone: ADR 0008's double-replication rule covers it.

### 7. The single-host limitation in `r1alpha`

In `r1alpha`, a Proxmox site installed from bare servers by `dciab hypervisors` is one failure domain: the hosts aren't clustered, CAPMOX talks to one host's API, and local storage can't clone to another node. Every VM runs on one host; if it fails the platform stops, and its data survives only in ADR 0009's backups.

- The config must say so (`notHighlyAvailable.reason`), and `validate` then warns on every run that losing the host stops MGMT, INFRA and every workload cluster. `platform.proxmox.nodes` lists only the template node; listing another installed host on a fresh install's local storage is an error (decision 6).
- The docs say it where the operator chooses the path ([HYPERVISORS.md](../HYPERVISORS.md), [examples/proxmox-bare.yaml](../../examples/proxmox-bare.yaml)).
- It ends with Proxmox clustering and shared storage, an `r1beta` gate in [ROADMAP.md](../ROADMAP.md). `platform.proxmox.url` should then name an address more than one node answers.

### 8. Network: MTU, bonds and separate VLANs

- **`r1`**: an optional `mtu` on node networks (machine NICs; Cilium reads it from the interface), and optional storage networks (decision 8a). Both are class variables, so they must land before the freeze.
- **`r1`, outside the classes**: bare-metal bonds (`802.3ad` or `active-backup`) and tagged VLANs on trunk ports, rendered into `capi-cluster`'s `Metal3DataTemplate`.
- **With workload clusters (`r1beta`)**: separate node networks per VM cluster; the bridge and port group are already class variables.
- **Roadmap**: bonds and VLANs on hypervisors; Longhorn's storage network (it needs Multus).
- BMC traffic is already separate (`baremetal.bmcNetworks`).

The reference VLAN plan: out-of-band (BMCs), hypervisor management, platform nodes (MGMT and INFRA), tenant nodes, and storage. In `r1` the platform shares one node network; tenant separation comes with workload clusters. Fields: [CONFIG.md](../CONFIG.md#specnetwork).

#### 8a. Storage networks

Multipathing (iSCSI with dm-multipath, NVMe-oF native multipath) needs independent paths on separate subnets, usually two fabrics, not a bond. So `network.storage` is a list, optional, with no gateway, and every node of a cluster with `storageIPRanges` gets one extra NIC per entry, addressed like node addresses. The classes take one `storageNetworks` list variable, empty by default, so adding networks later needs no new revision; one second NIC couldn't carry two paths. On bare metal each host names its storage NIC per network by MAC. They matter for initiators inside the node (vendor SAN drivers, ceph-csi); vSphere CSI and Proxmox CSI attach through the hypervisor's own storage network. The node image carries the multipath tooling. Mechanics: [the ClusterClasses](../../charts/capi-clusterclasses/README.md#what-every-class-sets-up).

### 9. Time: `spec.time`, production NTP and the pivot

`spec.time` replaces `spec.bootstrap.ntp` and `network.ntpServers` (amending [ADR 0001](0001-day0-hypervisors-and-services.md), decision 6), now, while the schema is `v1alpha1`: upstreams, who serves time and the pivot belong together. `servedBy: site` means the site's servers and no DCiaB NTP; `servedBy: dciab` means the bootstrap host serves `servers` (the DNS service addresses) on Day 0 and the platform takes over with DNS. Fields: [CONFIG.md](../CONFIG.md#spectime); Day 0: [SERVICES.md](../SERVICES.md).

**Production NTP**: two chrony Deployments on MGMT, one replica each, in different failure domains, each answering on one `servers` address. Not a host-network DaemonSet: the node's own `chronyd` holds UDP 123.

- They peer with each other; with no upstream (`serveLocalClock: true`) both run `local stratum 10 orphan`, and `validate` warns of one time source. An isolated site should use at least two hardware or GPS-backed sources as upstreams instead. Until `finalize`, MGMT's chrony also syncs from the bootstrap host, so both sides agree when clients switch.
- **Shared addresses with DNS: a spike decides before `dciab mgmt` takes over DNS.** The candidate is a Cilium LoadBalancer Service per address sharing it with DNS, `externalTrafficPolicy: Local`. If it doesn't hold up, NTP gets its own two addresses in `time.servers`, served there by the bootstrap host on Day 0 too.
- **Pivot to the site's time service** in two stages: first DCiaB's chrony takes the site's servers as its only upstream (nothing rolls); later, if wanted, `servedBy: site`, which changes `ntpServers` and rolls nodes.
- NTP is not run on the hypervisors: they are clients of the same addresses, ESXi isn't meant to serve time, and they aren't DCiaB's to configure after the install.

### 10. What lands in `r1`, and what can wait

Anything a class must carry goes in before the first release, or waits for `r2` and rolls every cluster that moves to it.

- **In the `r1` classes**: Proxmox per-pool `failureDomain` and the zone and region labels, vSphere zone selection and `disableClusterModule`, Metal3 failure domains and the label-sync annotation (in the `Metal3ClusterTemplate`'s `spec.template.metadata`, which the topology controller copies to the `Metal3Cluster`), `mtu`, `storageNetworks`, and MachineHealthCheck.
- **Outside the classes, any time**: the schema and `validate`, `values.py` and `capi-cluster`, `bundle.lock`, the Longhorn and service spread settings, `spec.time` and production NTP, the docs and examples.
- **`r2` or later**: Proxmox control plane spread and zone labels, and domains of several PVE nodes, once a CAPMOX release with failure domains is pinned.

**Amended: MachineHealthCheck is in `r1`**, not `r2`: vSphere and Metal3 get failure domains in `r1`, so a replacement doesn't land beside the survivor. On Proxmox it may, until CAPMOX spreads the control plane; `validate` and `dciab status` report it. It replaces one machine at a time and retries a control plane machine at most three times, so a site-wide problem never becomes mass replacement.

## Alternatives considered

Rejected unless noted; reasons not given here are in the decision named.

- **Leave placement to the hypervisor** (DRS or Proxmox HA rules): Kubernetes, Longhorn and the operators never learn the topology. Kept only as CAPV's cluster modules.
- **Hostname anti-affinity only**: three VMs on one host are three hostnames.
- **Reject single- and two-domain sites**: removes the bare-Proxmox path small and edge sites need. **A warning only**: easy to miss (decision 1).
- **Wait for CAPMOX before spreading anything on Proxmox**: accepted for the control plane, rejected for workers, which can be placed today. **Pin a pre-release CAPMOX**, or **a DCiaB controller for Proxmox control plane labels or placement**: decisions 2 and 3.
- **Hard Longhorn zone anti-affinity always**: with fewer zones than replicas, volumes never become healthy.
- **Separate VLANs for every tier in `r1`**, or **one second NIC for storage**: decisions 8 and 8a.
- **Cluster modules only on request**, **NTP on the hypervisors**: decisions 2 and 9.

## Consequences

- The schema gains `spec.failureDomains` (required), domain references, `mtu`, `network.storage`, `storageIPRanges`, `platform.vsphere.clusterModules` and `spec.time`, and every example changed. A worker pool becomes one MachineDeployment per domain.
- vSphere sites need DRS (or turn cluster modules off), and with zones prepare tags and DRS groups before `dciab mgmt`.
- Proxmox control plane quorum stays unprotected until a new class revision pins CAPMOX failure domains; `dciab status` shows it.
- MGMT gains an NTP service that must be up before the DNS addresses move; the DNS handoff test covers it.

## References

- CAPMOX `v0.9.2` components (zones as IP pools, `allowedNodes` and `additionalDevices` on `ProxmoxMachine`, clone `target` needs shared storage): https://github.com/ionos-cloud/cluster-api-provider-proxmox/releases/download/v0.9.2/infrastructure-components.yaml
- CAPMOX issue #717, "implement CAPI failure domain contract for v1alpha2 zones" (status as of 2026-11-22, unverified): https://github.com/ionos-cloud/cluster-api-provider-proxmox/issues/717
- CAPMOX PR #720, linked to #717 (status as of 2026-11-22, unverified): https://github.com/ionos-cloud/cluster-api-provider-proxmox/pull/720
- Cluster API failure domains (introduced in v1alpha3): https://kubernetes.io/blog/2020/04/21/cluster-api-v1alpha3-delivers-new-features-and-an-improved-user-experience/
- Cluster API metadata propagation (labels synced from Machines to Nodes): https://main.cluster-api.sigs.k8s.io/reference/api/metadata-propagation
- CAPM3 failure domains: https://book.metal3.io/capm3/failure_domain
- CAPM3 label synchronization: https://book.metal3.io/capm3/label_sync
- CAPM3 `v1.14.2` components (`failureDomains`, `bondMode`, `bondLinks`, `vlanID`, `mtu`): https://github.com/metal3-io/cluster-api-provider-metal3/releases/download/v1.14.2/infrastructure-components.yaml
- CAPV `v1.17.0` components (`VSphereFailureDomain`, `VSphereDeploymentZone`, `failureDomainSelector`, `NodeAntiAffinity` gate): https://github.com/kubernetes-sigs/cluster-api-provider-vsphere/releases/download/v1.17.0/infrastructure-components.yaml
- vSphere multi-AZ with CAPV (zone types, tag categories, `autoConfigure` removed, CSI topology; docs.vmware.com is being retired, so the CAPV CRDs above are the lasting source): https://docs.vmware.com/en/VMware-Tanzu-Kubernetes-Grid/2.5/using-tkg/workload-clusters-multi-az-vsphere.html
- Node anti-affinity with vSphere cluster modules: https://apps-cloudmgmt.techzone.vmware.com/blog/tkg-node-anti-affinity
- vSphere CPI with zones (`labels` region and zone): https://cloud-provider-vsphere.sigs.k8s.io/tutorials/deploying_cpi_with_multi_dc_vc_aka_zones
- Labels the kubelet may set on its own Node (includes `topology.kubernetes.io/zone`): https://github.com/kubernetes/kubernetes/blob/master/staging/src/k8s.io/kubelet/pkg/apis/well_known_labels.go
- Pod topology spread constraints: https://kubernetes.io/docs/concepts/scheduling-eviction/topology-spread-constraints
- Longhorn replica scheduling (node, zone and disk anti-affinity; zone from `topology.kubernetes.io/zone`): https://longhorn.io/docs/1.13.0/nodes-and-volumes/nodes/scheduling
- CloudNativePG scheduling (anti-affinity defaults): https://cloudnative-pg.io/docs/1.28/scheduling
- OpenBao autopilot (no redundancy zones): https://openbao.org/docs/concepts/integrated-storage/autopilot/
- Vault redundancy zones (Enterprise only, for contrast): https://developer.hashicorp.com/vault/docs/v1.21.x/enterprise/redundancy-zones
- SeaweedFS replication (`xyz` placement, `-dataCenter` and `-rack`): https://github.com/seaweedfs/seaweedfs/wiki/Replication
- Proxmox CSI plugin (region and zone labels; zone is the PVE node; local versus shared storage): https://pkg.go.dev/github.com/sergelogvinov/proxmox-csi-plugin
