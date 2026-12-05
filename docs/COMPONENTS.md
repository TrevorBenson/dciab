# Components

What a DCiaB site runs, grouped by capability, and where each piece runs. Versions live in `bundle.lock`; this page names the components and their roles.

**Status:**
- **Built:** in the repo, pinned in `bundle.lock`, and tested in CI.
- **Planned:** part of the design, not built yet.
- **Proposed:** under evaluation. It joins the plan once an ADR or a spike settles it.

**Where it runs:**
- **Bootstrap:** the bootstrap host, during the build only.
- **MGMT:** the self-managing cluster that owns every cluster's machines.
- **INFRA:** platform services.
- **Every cluster:** baseline add-ons, delivered by Argo CD.
- **Hosts:** machines outside Kubernetes.

## Platform foundation

| Capability | Components | Runs on | Status |
| --- | --- | --- | --- |
| Install media | Ventoy USB, DCiaB bootstrap appliance (Rocky Linux 10, bootc) | Bootstrap | Under evaluation: recipes in the repo, not tested in CI; the install spike is open ([ADR 0002](adr/0002-bootstrap-appliance-on-ventoy.md)) |
| Day 0 network services | CoreDNS, chrony, Caddy; Kea for DHCP where a site needs it; dnsmasq for proxy DHCP and PXE only | Bootstrap | Built (`dciab services`, DHCP included); proxy DHCP and PXE only if a site needs them (backlog, ADR 0001) |
| Day 0 IPAM | NetBox, with its PostgreSQL and Valkey, where a site has no IPAM; filled from the config | Bootstrap | Built (`dciab services`, [ADR 0012](adr/0012-day0-ipam-netbox.md)); moves to INFRA in `r1beta` |
| Bootstrap cluster and seed registry | kind, Zot (read-only, loaded from the archive payload) | Bootstrap | Built (`dciab seed`, [SEED.md](SEED.md)) |
| Cluster lifecycle | Cluster API with kubeadm; CAPV (vSphere), CAPMOX (Proxmox VE), CAPM3 (Metal3); in-cluster IPAM and Metal3 IPAM; DCiaB ClusterClasses | MGMT | Built |
| Cloud provider (vSphere) | vSphere CPI (cloud controller manager): the vSphere class runs kubelet with `cloud-provider: external`, so the CPI sets each node's provider ID | Every vSphere cluster | Installed on MGMT (`dciab mgmt`'s `cpi` step, [addons/vsphere-cpi](../addons/vsphere-cpi/README.md)); INFRA and workload clusters planned |
| Bare-metal provisioning | Metal3 Bare Metal Operator and Ironic, over Redfish virtual media | MGMT | Planned |
| Node operating system | Rocky Linux 10 in image mode (bootc, from the RESF SIG/Containers recipe), built with bootc-image-builder | Every node | Recipe built, not tested in CI; boots on Proxmox VE, no cluster has passed on it yet, vSphere and Metal3 disks untested |
| Container runtime | CRI-O | Every node | Comes with the node image; same status |
| Control plane endpoint | kube-vip | Every cluster | Built |
| Kubelet serving certificates | kubelet-csr-approver, for the classes' `serverTLSBootstrap` | Every cluster | Installer built for MGMT (`dciab mgmt`'s `cilium` step, [addons/kubelet-csr-approver](../addons/kubelet-csr-approver/README.md)); INFRA and workload clusters planned |

## Networking and network security

| Capability | Components | Runs on | Status |
| --- | --- | --- | --- |
| Container networking (CNI) | Cilium, replacing kube-proxy | Every cluster | Built |
| Load balancing and ingress | Cilium LB IPAM with BGP or L2 announcement; Cilium Gateway API | Every cluster | Planned |
| Network policy and segmentation | Cilium network policies | Every cluster | Planned |
| Runtime security (eBPF) | Tetragon: process, file and network observability and enforcement | Every cluster | Proposed ([ADR 0007](adr/0007-detection-to-response.md)) |
| Intrusion detection and prevention (IDS/IPS) | Suricata with AF_PACKET (eBPF load balancing and bypass) | IDS: every cluster; IPS: inline nodes | Proposed ([ADR 0007](adr/0007-detection-to-response.md)) |
| DNS, DHCP and IP address management | PowerDNS (authoritative and recursor), Kea DHCP; NetBox as the source of truth for addresses | MGMT (DNS, DHCP); INFRA (NetBox) | Planned |

## Identity, secrets and trust

| Capability | Components | Runs on | Status |
| --- | --- | --- | --- |
| Identity and single sign-on | Authentik: OIDC for Kubernetes and the platform UIs, plus an LDAP outpost; or the site's own OIDC issuer (`spec.identity.provider`, [IDENTITY.md](IDENTITY.md)) | INFRA (Authentik) | Config, Kubernetes issuers and role bindings built (`dciab mgmt` binds them on MGMT); Authentik blueprints rendered, Authentik itself planned ([ADR 0004](adr/0004-identity-and-sso.md), [ADR 0008](adr/0008-provider-pattern.md)) |
| Workload identity | SPIFFE/SPIRE: SPIRE server, plus the agent DaemonSet and CSI driver on every cluster | INFRA (server); every cluster (agents) | Proposed ([ADR 0004](adr/0004-identity-and-sso.md)) |
| Secrets management | OpenBao (secret store), External Secrets Operator (syncs secrets into each cluster) | INFRA (OpenBao); every cluster (ESO) | Planned ([ADR 0005](adr/0005-secrets.md)) |
| Certificates and PKI | cert-manager; a platform CA that DCiaB generates or imports (`spec.pki`) | Every cluster | Platform CA built (`dciab seed` generates it, key age-encrypted, or imports it; it reaches nodes); cert-manager installed with the providers, platform issuers planned ([ADR 0005](adr/0005-secrets.md)) |

## Delivery and automation

| Capability | Components | Runs on | Status |
| --- | --- | --- | --- |
| Source control and CI | Forgejo, Forgejo Actions runners | INFRA | Planned |
| GitOps delivery | Argo CD, with ApplicationSets keyed on cluster labels | INFRA | Planned |
| Artifact and image registry | Zot (seed), then Artifact Keeper | Bootstrap, then INFRA | Zot built (`dciab seed`); Artifact Keeper planned |
| Infrastructure as code: engine | OpenTofu | INFRA (runners) | Planned ([ADR 0006](adr/0006-iac-path.md)) |
| Infrastructure as code: authoring | Terramate: stacks, orchestration and change detection | Repos, CI | Proposed ([ADR 0006](adr/0006-iac-path.md)) |
| Infrastructure as code: pre-merge testing | Terratest | Forgejo Actions | Proposed ([ADR 0006](adr/0006-iac-path.md)) |
| Infrastructure as code: plan, policy, apply and state | Terrakube (runs, approvals, state), with OPA policies as the gate between plan and apply | INFRA | Proposed ([ADR 0006](adr/0006-iac-path.md)) |
| Tenant self-service API | Crossplane: tenants request clusters and VMs (Proxmox VE or vSphere) as namespaced objects, composed across MGMT, INFRA and the platform services; DCiaB builds and pins its providers | INFRA | Proposed ([ADR 0011](adr/0011-tenant-self-service-with-crossplane.md)) |
| Enterprise policy enforcement (bare metal and VMs) | OpenVox Server and OpenVoxDB, with an external node classifier (ENC): configuration compliance, and who may reach and own each system (SSH keys and SSO access) | INFRA | Planned |
| Ansible automation for tenants (a service offering) | AWX, installed and upgraded by the AWX Operator from its Helm chart (`awx-operator`), for tenants who provision their own systems and applications with Ansible; database on CloudNativePG; login through Authentik | INFRA | Planned |

**OpenVox and AWX don't overlap.** OpenVox is the enterprise's policy enforcement for every bare-metal server and VM: configuration compliance, and system access and ownership (who gets SSH or SSO access), assigned through its ENC. AWX is a service offered to the datacenter's tenants, who run their own Ansible to provision their systems and applications. Tenant automation works within the policy OpenVox enforces and doesn't manage the settings OpenVox owns.

## Data and storage

| Capability | Components | Runs on | Status |
| --- | --- | --- | --- |
| Block storage (CSI) | `spec.storage.block`: Longhorn, the site's array (vSphere CSI, the Proxmox CSI driver, ceph-csi, a vendor driver) or a StorageClass the cluster already has ([ADR 0008](adr/0008-provider-pattern.md)). It is INFRA's, required, with no default. MGMT keeps no volumes: nothing DCiaB runs there asks for one, so it gets no block storage unless `overrides.mgmt` asks for it (ADR 0008, decision 4a). Workload clusters get it only through `overrides.workload` (tenants otherwise bring their own). Neither override inherits `block`. Each cluster DCiaB gives block storage gets the classes `replicated` (default), `replicated-retain`, `local` and `local-retain` | INFRA; MGMT and workload clusters that opt in | MGMT: `dciab mgmt`'s `storage` step installs nothing by default and says so. With `overrides.mgmt` it installs Longhorn ([addons/longhorn](../addons/longhorn/README.md), on its own disk on vSphere), the Proxmox CSI plugin or the vSphere CSI driver ([addons/csi](../addons/csi/README.md)), or copies an existing class, and applies the four classes; on Longhorn, recurring snapshots and backups to the site target ([BACKUP.md](BACKUP.md)). ceph-csi, vendor drivers, INFRA and workload clusters planned |
| Object storage (S3) | SeaweedFS: S3 API for platform services (backups, snapshots, IaC state, artifacts) | INFRA | Proposed |
| Bucket provisioning (COSI) | Container Object Storage Interface: the COSI controller and the SeaweedFS COSI driver, so workloads request buckets and credentials with BucketClaim and BucketAccess. Each requesting cluster runs both, and its driver calls INFRA's SeaweedFS over the network | INFRA (SeaweedFS); every cluster that requests buckets (controller and driver) | Proposed |
| Databases | CloudNativePG (Postgres for Forgejo, Authentik, NetBox, Artifact Keeper, OpenVoxDB, Terrakube, AWX) | INFRA | Planned |

## Observability and security operations

| Capability | Components | Runs on | Status |
| --- | --- | --- | --- |
| Metrics and alerting | Prometheus (central, plus agent mode on every cluster), Alertmanager, Grafana | INFRA; agents on every cluster | Planned |
| Log collection | Fluent Bit | Every cluster and host | Planned |
| Log analytics and SIEM | OpenSearch and OpenSearch Dashboards, with the Security Analytics plugin (Sigma-based detectors) | INFRA | Planned ([ADR 0007](adr/0007-detection-to-response.md)) |
| Security orchestration and response (SOAR) | Shuffle or Tracecat, one of the two; Tracecat runs its workflows on Temporal | INFRA | Proposed ([ADR 0007](adr/0007-detection-to-response.md)) |

## Integration matrix

What each consumer wires to, from [ADR 0008, decision 9](adr/0008-provider-pattern.md). The cells name what the consumer uses with the default providers; with a site provider (`spec.identity.provider: external`, a site S3 or DNS), the same wiring points at the site's service. Each cell says whether that wiring is *built* or *planned*. A consumer that isn't built yet has every cell planned.

| Consumer | Identity | Secrets via ESO | TLS issuer | Storage class / COSI bucket | DB on CNPG | Backup target | DNS record | Metrics |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Kubernetes API | JWT issuers in an `AuthenticationConfiguration` (`spec.identity`, `identity.kubernetes`): Authentik on workload clusters only, a site IdP on every cluster; certificate kubeconfigs as break-glass on every cluster *(built)* | n/a (it hosts ESO) | kubeadm cluster CA *(built)* | n/a | n/a (etcd) | etcd snapshots to the site target: MGMT *(built)*, INFRA and workload clusters *(planned)* | API VIP, written by DCiaB *(planned)* | API server metrics *(planned)* |
| Argo CD | OIDC *(planned)* | OIDC client secret, repo credentials *(planned)* | platform issuer *(planned)* | none (state is Git) | none | none needed (Git) | external-dns *(planned)* | ServiceMonitor *(planned)* |
| Forgejo | OIDC auth source *(planned)* | OIDC secret, DB, S3 *(planned)* | platform issuer *(planned)* | `replicated-retain` for repos; bucket for LFS, packages, attachments *(planned)* | yes *(planned)* | CNPG archive and the repo volume *(planned)* | external-dns *(planned)* | ServiceMonitor *(planned)* |
| Grafana | Generic OAuth *(planned)* | OIDC secret, DB *(planned)* | platform issuer *(planned)* | none (dashboards from Git) | yes *(planned)* | CNPG archive *(planned)* | external-dns *(planned)* | ServiceMonitor *(planned)* |
| NetBox | OIDC *(planned)* | OIDC secret, DB, API tokens *(planned)* | platform issuer *(planned)* | bucket for media *(planned)* | yes *(planned)* | CNPG archive *(planned)* | external-dns *(planned)* | ServiceMonitor *(planned)* |
| OpenBao | OIDC auth method, for people *(planned)* | n/a (it is the store) | platform CA, issued at the platform step *(planned)* | `local-retain` (Raft) *(planned)* | none (Raft) | Raft snapshots to the site target *(planned)* | external-dns *(planned)* | telemetry endpoint *(planned)* |
| AWX | OIDC *(planned)* | OIDC secret, DB, tenant credentials *(planned)* | platform issuer *(planned)* | `replicated-retain` for projects *(planned)* | yes *(planned)* | CNPG archive *(planned)* | external-dns *(planned)* | ServiceMonitor *(planned)* |
| Terrakube | OIDC, through Dex *(planned)* | OIDC secret, DB, S3 *(planned)* | platform issuer *(planned)* | bucket for state and run outputs *(planned)* | yes *(planned)* | CNPG archive; versioned state bucket *(planned)* | external-dns *(planned)* | ServiceMonitor *(planned)* |
| OpenSearch | OIDC, Security plugin *(planned)* | OIDC secret, internal users *(planned)* | platform issuer, HTTP and transport *(planned)* | `local-retain` *(planned)* | none | snapshots to a bucket *(planned)* | external-dns *(planned)* | exporter *(planned)* |
| OpenVox | hosts: LDAP outpost to SSSD *(planned)* | ENC and Hiera keys *(planned)* | platform issuer for web endpoints, OpenVox CA for agents *(planned)* | `replicated-retain` for code and the OpenVox CA *(planned)* | OpenVoxDB *(planned)* | CNPG archive and the OpenVox CA *(planned)* | external-dns *(planned)* | exporter *(planned)* |
| Proxmox VE | OIDC realm, opt-in (`proxmox` in `identity.consumers`) *(planned)* | CAPMOX token from OpenBao *(planned; from the config today)* | the site's, or the platform CA by opt-in *(planned)* | provides VM disks; volumes through `proxmox-csi` *(built)* | n/a | the site's, outside DCiaB | static record: Day 0 DNS for hosts DCiaB installs *(built)* | exporter *(planned)* |
| vCenter | LDAP identity source, or federation to the site IdP; opt-in (`vcenter` in `identity.consumers`) *(planned)* | CAPV and CSI credentials from OpenBao *(planned; from the config today)* | the site's (VMCA) | provides volumes through `vsphere-csi` *(built)* | n/a | the site's, outside DCiaB | site DNS | exporter, optional *(planned)* |

"Platform issuer" is the cert-manager `ClusterIssuer` backed by OpenBao's PKI ([ADR 0005](adr/0005-secrets.md), decision 4); until OpenBao is up, it's a CA issuer from the platform CA. "CNPG archive" means WAL archiving and base backups to an object store bucket. UIs without OIDC (Longhorn, Hubble, Alertmanager, Prometheus, the SeaweedFS UI) aren't in the matrix: they go behind an OIDC-aware proxy on the Gateway, which needs its own decision.

## Decisions to make

These need a decision (an ADR or a spike) before the proposed components join the plan.

- **SOAR: Shuffle or Tracecat.** Both are AGPL-3.0 and self-hosted. Tracecat brings Temporal, and so a second stateful service to run and back up. Pick one. The criteria are in [ADR 0007](adr/0007-detection-to-response.md).
- **Logs: OpenSearch alone (decided).** OpenSearch covers both the SIEM role and operational logs; Grafana Loki is left out, so there is one log pipeline and one store. Revisit only if OpenSearch's resource use for operational logs becomes the problem ([ADR 0007](adr/0007-detection-to-response.md)).
- **Suricata placement.** Suricata's AF_PACKET IPS mode needs two dedicated interfaces per sensor. So a per-node DaemonSet is passive detection (IDS), and prevention (IPS) needs inline sensors where traffic converges: dedicated nodes or appliances with two NICs. Decide where those sit.
- **IaC run platform.** Terrakube takes on plan, apply, state and the OPA gate. It must work with Forgejo (webhooks and status checks), Authentik (login), CloudNativePG (its database) and S3 (state), and OpenBao (provider credentials). [ADR 0006](adr/0006-iac-path.md) describes the path; a spike on the Forgejo integration settles it.
- **Object storage and COSI.** SeaweedFS gives the site an S3 endpoint. Decide which services use it (Longhorn and CloudNativePG backups, OpenSearch snapshots, Terrakube state, registry storage), and which backups must also leave the site, since a copy on the same hardware is not a disaster-recovery copy. COSI's API is still `v1alpha1`, so pin the controller and driver together and treat bucket requests as alpha.
- **Tenant self-service.** Crossplane composes each tenant's clusters, VMs and service objects, and the IaC path keeps the shared foundations, each object with one owner. [ADR 0011](adr/0011-tenant-self-service-with-crossplane.md) proposes it for `r2`; three spikes settle it: an offline install and restore, a tenant cluster built with Crossplane and with Helm, and DCiaB-built providers.
- **Workload identity.** Decide where SPIFFE/SPIRE IDs are consumed and how the trust domain relates to the platform CA. [ADR 0004](adr/0004-identity-and-sso.md) proposes one trust domain per site, nested SPIRE with its root on INFRA under an OpenBao intermediate of the platform CA, and OpenBao workload login as the first consumer.

## How the components work together

- [ADR 0004](adr/0004-identity-and-sso.md): identity and SSO. Authentik for people, SPIFFE/SPIRE for workloads, break-glass access, and how SSO access on hosts relates to OpenVox.
- [ADR 0005](adr/0005-secrets.md): secrets. OpenBao, External Secrets Operator, the PKI under the platform CA, and how bootstrap secrets move into OpenBao.
- [ADR 0006](adr/0006-iac-path.md): the IaC path. OpenTofu and Terramate, Terratest in Forgejo Actions, Terrakube with OPA for plan, policy, apply and state.
- [ADR 0007](adr/0007-detection-to-response.md): detection to response. Sensors, OpenSearch Security Analytics, the SOAR and the guardrails on its actions.
- [ADR 0011](adr/0011-tenant-self-service-with-crossplane.md): tenant self-service. Crossplane on INFRA, Argo CD delivery of tenant requests, and which objects Crossplane and the IaC path each own.
- [ADR 0012](adr/0012-day0-ipam-netbox.md): Day 0 IPAM. NetBox on the bootstrap host, filled from the config, moved to INFRA at Day 1 and merged into a site's NetBox in `r2`.
