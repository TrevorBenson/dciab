# ADR 0008: Providers — one pattern for identity, storage, DNS, IPAM and secrets

- Status: Accepted (2026-11-23), amended:
  - 2026-11-24: block storage has no default, and workload clusters opt in (decisions 1, 2 and 4).
  - Amendment 2, 2026-11-24: MGMT keeps no volumes (decision 4a); "required for MGMT and INFRA" now reads "required for INFRA".
  - Amendment 3, 2026-11-24: a site IdP may serve MGMT and INFRA, and `identity.kubernetes` adds to the provider's issuer (decisions 3, 8 and 9).
  - 2026-12-05: [ADR 0012](0012-day0-ipam-netbox.md) builds the `netbox` IPAM provider's first part, `netbox.mode: dciab`: DCiaB's NetBox runs on the bootstrap host at Day 0, filled from the config, and moves to INFRA at Day 1 (decision 7).
- Date: 2026-11-22

## Context

DCiaB was written as if it owns every core service, but many sites already have an identity provider, a storage array, DNS, an IPAM or a secret store, and the config couldn't say so. A site with vSphere CSI, Ceph or a SAN had to run Longhorn on top of it: Ceph 3× under Longhorn 2× keeps six copies, and every write pays for both.

One part of the config already did this well: `spec.pki.mode` is `generate-root` or `import-intermediate`. DCiaB builds the thing or takes the site's; the schema requires the fields each mode needs and forbids the others; `dciab validate` checks what the schema can't. This ADR copies that model to every core service. [ADR 0004](0004-identity-and-sso.md) and [ADR 0005](0005-secrets.md) describe the built-in providers (Authentik, OpenBao); backup and DR are ADR 0009, failure domains ADR 0010.

## Decisions

### 1. One shape for every core service

Each core service is a block under `spec` with a `provider` key and one sub-block per provider, named after it. The schema requires the chosen provider's sub-block and forbids the others, as `spec.pki` does (which keeps its `mode` key; renaming it buys nothing).

| Service | Built-in provider | Site-provided providers | Default |
| --- | --- | --- | --- |
| Identity (`spec.identity`) | `authentik` | `external` (OIDC, plus LDAP for hosts) | `authentik` |
| Block storage (`spec.storage.block`) | `longhorn` | `vsphere-csi`, `proxmox-csi`, `ceph-csi`, `vendor-csi`, `existing` | none (decision 4) |
| Object storage (`spec.storage.object`) | `seaweedfs` | `rook-ceph`, `external` | `seaweedfs` |
| DNS (`spec.dns`) | `powerdns` | `external` | `powerdns` |
| IPAM (`spec.ipam`) | `in-cluster` | `netbox` (DCiaB's or the site's) | `in-cluster` |
| Secrets (`spec.secrets`) | `openbao` | `external` | `openbao` |
| PKI (`spec.pki`, unchanged) | `generate-root` | `import-intermediate` | none; required |

The built-in provider is the default, so a config that names none gets today's behaviour; block storage alone has no default (decision 4).

**Providers can be pivoted.** A site that starts on a built-in provider can move to its own service later (identity, DNS, object storage, secrets) by changing `provider` and its sub-block. Each service's migration steps belong to its implementation.

### 2. Tiers can override, but only downwards

Each service block takes an `overrides` map keyed by tier (`mgmt`, `infra`, `workload`), merged over the block for that tier's clusters. Block storage's `mgmt` and `workload` overrides stand alone instead, because neither tier inherits INFRA's block storage (decisions 4 and 4a). Overrides for one workload cluster at a time come after `r1`; tier overrides cover the `r1` cases.

The tiers are created in order: site → bootstrap → MGMT → INFRA → workload. **A tier may use providers that run on itself, on the site, or on an earlier tier. Its creation and its recovery may depend only on the site and earlier tiers.** So:

- MGMT depends on nothing on INFRA: not SeaweedFS, not Authentik ([ADR 0004](0004-identity-and-sso.md), decision 4), not NetBox. Its backups go to the site target (ADR 0009).
- INFRA may use its own block storage and SeaweedFS, including for the primary copy of its backups; but restoring INFRA can't need INFRA, so the critical set is also copied to the off-site or site target, and OpenBao's snapshots go straight to the site target (ADR 0009, decision 4). INFRA can use MGMT's DNS, but not its own Authentik for its Kubernetes API.
- Workload clusters can use anything.

`dciab validate` rejects a config that breaks this rule (decision 10).

### 3. Identity: Authentik, or the site's IdP directly

- **`provider: authentik`** (default) is ADR 0004 as written. An optional `authentik.upstream` (`ldap`, `oidc` or `saml`) connects Authentik to the site's directory, so people log in with site accounts and Authentik stays the one IdP DCiaB services trust. LDAP passes POSIX IDs through when the directory has them (ADR 0004, decision 2).
- **`provider: external`** skips Authentik: services trust the site's OIDC issuer directly. DCiaB can't create clients in an IdP it doesn't run, so the site pre-creates one client per consumer and the config names them. An optional LDAP endpoint serves SSSD on hosts; without it, hosts get only the break-glass user.

OIDC is the one protocol DCiaB services consume. LDAP is served only for hosts and vCenter. SAML is accepted only as an Authentik upstream, since no consumer needs it.

**Kubernetes issuers come from config, through structured authentication.** The `r1` ClusterClasses write an `AuthenticationConfiguration` file instead of `--oidc-*` flags (changed while `r1` is a draft, so no new revision). It is stable since Kubernetes 1.34 and accepts several JWT issuers, so a cluster can trust Authentik and a site IdP together during a pivot, and adding an issuer changes a file, not a flag set. Each cluster's list starts with the provider's issuer when `kubernetes` is in `consumers`; `identity.kubernetes.issuers` adds more. Details: [IDENTITY.md](../IDENTITY.md#the-kubernetes-api).

> **Amendment 3, 2026-11-24.** As accepted, this decision said "MGMT and INFRA still get no issuer". Now MGMT and INFRA trust the site's IdP when one is configured (`provider: external`, or a site issuer in `identity.kubernetes.issuers`): DCiaB doesn't run it and the site comes before every tier, so there is no dependency loop (decision 2). DCiaB's Authentik never serves MGMT or INFRA, and certificate kubeconfigs stay on every cluster as break-glass (ADR 0004, decision 5). `identity.kubernetes` adds to the provider's issuer instead of replacing it, so it is never typed twice; leaving `kubernetes` out of `consumers` drops it. No issuer may be named `system`, and no prefix may start with `system:` or be the start of it, so no IdP group reaches Kubernetes' own `system:` users and groups.

**Clients: Authentik blueprints first, then OpenTofu.** With `authentik`, the platform's applications, providers and groups are blueprints rendered from the config. They need nothing that isn't running yet (not Terrakube, not Forgejo, which need their own clients to start). Client secrets are generated into OpenBao and reach Authentik and the consumer through ESO. The blueprints stay the source of truth for platform clients; tenant applications go through the IaC path with the Authentik Terraform provider ([ADR 0006](0006-iac-path.md)), where OPA protects "Authentik core". See [IDENTITY.md](../IDENTITY.md#authentik-blueprints).

**Three platform roles**, so every consumer's mapping is rendered from one table. `admin` is always `adminGroup`; `operator` and `viewer` are optional groups (`identity.roles`). Tenant groups are added per tenant through Git.

| Consumer | `admin` | `operator` | `viewer` |
| --- | --- | --- | --- |
| Kubernetes (every cluster with an issuer) | `cluster-admin` | `edit`, cluster-wide | `view` |
| Argo CD | `role:admin` | a project role with sync | `role:readonly` |
| Forgejo | site admin | organization owner of platform orgs | read on platform orgs |
| Grafana | Admin | Editor | Viewer |
| NetBox | superuser | a write group | a read group |
| OpenBao | admin policy | operator policy (platform KV write) | read policy |
| AWX | system administrator | organization admin | system auditor |
| Terrakube | admin team | a team with plan and apply | a read team |
| OpenSearch | `all_access` | a security-analyst role | `readall` |
| Proxmox VE | `Administrator` on `/` | `PVEVMAdmin` on DCiaB pools | `PVEAuditor` |
| vCenter | Administrator | a DCiaB operator role | Read-only |

**The hypervisors are opt-in** (`proxmox` or `vcenter` in `identity.consumers`), because they usually belong to the site; otherwise DCiaB documents the settings and leaves them alone. vCenter federates only to AD FS, Okta, Entra ID and PingFederate, not Authentik or generic OIDC: if the site's IdP is one of those, vCenter federates to it directly (documented, not configured by DCiaB); otherwise it uses an LDAP identity source (Authentik's LDAP outpost, or `external.ldap`). CAPV and the vSphere CSI driver keep their own service accounts. Proxmox VE has OpenID Connect realms; where its version can't sync groups from a claim, roles go to users.

### 4. Block storage: use the site's array when there is one

**The rule:** when the site provides replicated block storage (vSAN or any vSphere datastore, Ceph, a SAN), use it through its CSI driver. Run Longhorn only on local disks. Never replicate twice.

**`block.provider` is required, and it is INFRA's.** There is no default; `validate` names the usual choice when it's missing. MGMT doesn't inherit it (decision 4a). **For workload clusters it's optional and not enforced:** without `overrides.workload` each tenant brings its own; with it, every workload cluster gets that provider, written in full, nothing merged from `block`.

| Platform and datastore | Usual `block.provider` |
| --- | --- |
| vSphere (any datastore) | `vsphere-csi` |
| Proxmox VE with shared storage (Ceph RBD, LVM on an iSCSI or FC LUN, NFS) | `proxmox-csi` |
| Proxmox VE with local storage only (`local-lvm`, ZFS) | `longhorn`, on the worker data disk |
| Metal3 (bare metal) | `longhorn`, on the node's data disks |

> **Amended 2026-11-24.** As accepted, block storage had a default by platform for every cluster. It has none because every site-specific field is required, and a default that silently differs by platform breaks that; because offline DCiaB can't tell Proxmox shared storage from local, and the right provider differs; and because tenants own their clusters' storage.

**Providers** (drivers, settings and limits: [addons/csi](../../addons/csi/README.md), [addons/longhorn](../../addons/longhorn/README.md)):

- **`longhorn`**: data on a data disk (`dataDiskGiB`), never the root disk etcd uses. On Proxmox, CAPMOX can't add that disk yet, so Longhorn shares the root disk there and `validate` warns. Spread across hosts follows failure domains (ADR 0010).
- **`vsphere-csi`**: pinned with the vSphere CPI that CAPV clusters need anyway; `vsphere`-class clusters only.
- **`proxmox-csi`**: volumes as VM disks through the Proxmox API, on any Proxmox storage. It needs only a privilege-separated API token of its own ([PROXMOX.md](../PROXMOX.md#the-proxmox-csi-plugins-token)): no Ceph key, no storage network. `proxmox`-class clusters only.
- **`ceph-csi`**: RBD (and CephFS) against a site Ceph cluster when the site supplies a client key, for Ceph features the Proxmox API doesn't expose or Metal3 next to Ceph. DCiaB runs only the driver. Not the usual choice on Proxmox with Ceph: it needs a key from the hypervisors and works only with Ceph.
- **`vendor-csi`**: a SAN or NAS through its vendor's driver. iSCSI has no standard API to create LUNs, so a generic iSCSI driver can't provision, snapshot or resize. `r1` pins a small, tested set in `bundle.lock`; a signed site-built overlay archive for other drivers comes later, as it needs its own signing and verification.
- **`existing`**: the cluster already has a CSI driver; DCiaB uses the named StorageClass and installs nothing.

Each provider produces a **`replicated`** StorageClass, the cluster default, and **`replicated-retain`** (`reclaimPolicy: Retain`) for platform data, so deleting a PVC by mistake doesn't delete the data. Decision 5 adds `local` and `local-retain`. ADRs 0009 and 0010 use these four names.

### 4a. MGMT keeps no volumes (amendment 2, accepted 2026-11-24)

**MGMT gets no block storage by default**: no Longhorn, no CSI driver, no StorageClass. `spec.storage.block` is INFRA's. A site that runs something of its own on MGMT that needs volumes sets `overrides.mgmt` in full and gets the four classes; nothing DCiaB runs there asks for one ([MGMT.md](../MGMT.md#mgmt-keeps-no-volumes)).

**Why nothing on MGMT needs a volume.** Its state is the Cluster API objects in etcd, copied on three control plane nodes spread across failure domains (ADR 0010); losing more is a restore from the etcd snapshots and CAPI exports on the site target (ADR 0009). The rest keeps no state of its own: Metal3's BareMetalHosts are in etcd, and Ironic's database and image cache are rebuilt from them and the archive on restart; DNS records are Kubernetes objects (from the config and external-dns `DNSEndpoint`s) and the DNS pods are stateless; Kea's reservations come from the config and its dynamic leases sit in memfiles on scratch space, kept in step by a hot-standby pair, one per failure domain; NTP keeps only a drift file; the S3 shim for NFS-only sites (ADR 0009, decision 4a) mounts the site's NFS export directly.

**Why:** fewer moving parts on the cluster whose failure stops every rebuild; on Proxmox, where CAPMOX can't add a second disk, Longhorn would share etcd's disk; and a new MGMT needs only etcd restored and the CAPI export imported. **The cost:** if both Kea peers restart at once, dynamic leases are lost (DCiaB's own hosts, BMCs and nodes use reservations or static addresses); Ironic restarts take longer; and DNS must keep its records in etcd, not its own database.

**INFRA is where the classes matter.** Services that keep their own copies run on `local-retain`, spread by ADR 0010: OpenBao (Raft), the CloudNativePG clusters, OpenSearch, SeaweedFS volume servers, Prometheus. Single-copy data uses `replicated-retain`: Forgejo's repositories, any single-replica service that keeps files on disk, registry storage not on S3. Scratch uses `local`.

**Not chosen for MGMT:** keeping block storage required there (a storage system for services that don't need one); a node-local class only on MGMT (ties data to one node, and every service has a home without it); Kea leases and DNS data in CloudNativePG on MGMT (a database and its backups for two small services).

**Open questions:** (1) the DNS engine (spike): CoreDNS with zone files rendered from Kubernetes objects, or PowerDNS with a bind or LMDB backend rebuilt from them, and how external-dns records get in; either way no volume. (2) Whether memfile Kea leases with an HA pair are enough, or leases need a durable home (the S3 shim's NFS export, or an `overrides.mgmt` volume). (3) Whether rebuilding Ironic's image cache on restart is fast enough for large images.

### 5. A local class for services that replicate themselves

CloudNativePG, OpenSearch, OpenBao (Raft) and SeaweedFS volume servers keep their own copies, so on a replicated class they double-replicate. Every cluster DCiaB gives block storage also has **`local-retain`** (`reclaimPolicy: Retain`) for such platform data and **`local`** (`Delete`) for scratch. One answer per provider in `r1`:

| Block provider | `local` and `local-retain` |
| --- | --- |
| `longhorn` | A Longhorn class with one replica and `dataLocality: strict-local` |
| An array (`vsphere-csi`, `proxmox-csi` on shared storage, `ceph-csi`, `vendor-csi`) | The array's own class, the same backend as `replicated` |
| `proxmox-csi` on local storage, `existing` | The provider's class, the same backend as `replicated` |

On an array, the array's copy is the one extra copy decision 4 allows, and that is simpler than a second, node-local provider beside it. Services always ask for `local-retain` or `local`, so their charts don't change from site to site. Spreading their replicas is ADR 0010's job: with Longhorn strict-local, a missing spread puts every copy on one host.

### 6. Object storage: SeaweedFS by default, the site's S3 when it has one

- **`seaweedfs`** (default), on INFRA: Apache 2.0, small, rack-aware replication and erasure coding, a COSI driver. Volume servers use `local-retain`, never a multi-replica Longhorn class; replication and EC follow failure domains (ADR 0010).
- **`rook-ceph`**, for a site that runs Rook-Ceph or wants one system for block and object. Much heavier, so DCiaB never runs it just for object storage.
- **`external`**, the site's S3. No generic COSI driver exists for it, so the site pre-creates one bucket per consumer, the config maps each consumer to its bucket and credentials, and COSI is off.

**COSI** only with `seaweedfs` and `rook-ceph`. Every COSI driver is still `v1alpha1`, so controller and driver are pinned together and bucket requests are treated as alpha. Platform buckets on INFRA and workload clusters are `BucketClaim`s against a platform `BucketClass`; OpenBao snapshots and everything of MGMT's go to the site target with credentials from the config (ADR 0009). When `storage.object.external` is the same S3 service as ADR 0009's site target, the off-site copy is what protects the critical set.

### 7. DNS, IPAM and secrets

**DNS.** `powerdns` (default): DCiaB's DNS on MGMT is authoritative for `network.domain`, which the site delegates, usually a subzone like `dciab.<site domain>`. `external` keeps the site authoritative: in `mode: delegated` (the default) it still delegates a subzone for the platform names, so DCiaB automates its records without write access to the site's zone; in `mode: records`, for a DNS team that won't delegate, DCiaB writes into the site's zone by RFC 2136 with a TSIG key or an external-dns webhook provider. Every cluster runs **external-dns** with `txtOwnerId` set to the cluster name, so clusters never fight over records; webhook providers aren't reviewed upstream, so they're opt-in and pinned. Records external-dns can't create (each API VIP, the registry name before any cluster exists) are written by DCiaB at the step that creates them.

**IPAM.** `in-cluster` (default, built): the config's ranges become CAPI in-cluster IPAM pools on MGMT. `netbox` (DCiaB's on INFRA, or the site's): NetBox is the source of truth, but CAPI still allocates from in-cluster pools on MGMT, written from NetBox's prefixes through the IaC path ([ADR 0006](0006-iac-path.md)) with allocations recorded back. A live NetBox CAPI IPAM provider would make MGMT depend on INFRA (decision 2), and is only an early alpha. Day 0 always uses the config's ranges, which must sit inside NetBox's prefixes once it takes over.

**Secrets.** `openbao` (default) is ADR 0005. `external` is a site **Vault-API-compatible** store (Vault or OpenBao), and only that in `r1`, because ADR 0005 needs per-cluster Kubernetes and JWT auth mounts, the PKI engine for the cert-manager and SPIRE intermediates, and dynamic database credentials. The site gives the address, a CA bundle, a mount prefix DCiaB may own, and a token or auth role; bootstrap secrets move there (ADR 0005, decision 5); unseal and recovery stay the site's. Other ESO providers can be extra, read-only `SecretStore`s for tenants, not the platform store. A hybrid mode (any ESO provider for secrets, OpenBao kept for PKI and SPIRE) comes next.

### 8. The config shape

Each service is one block with `provider`, the chosen provider's sub-block and tier `overrides` (decisions 1 and 2). Field names are settled when each service is built; the built ones are in CONFIG.md: [spec.storage](../CONFIG.md#specstorage) with [blockStorage](../CONFIG.md#blockstorage), and [spec.identity](../CONFIG.md#specidentity), whose `identity.kubernetes.issuers` are rendered into each cluster's `AuthenticationConfiguration` (amendment 3). `spec.storage.longhorn` is accepted for one minor release as shorthand for `storage.block: {provider: longhorn, longhorn: {...}}`; `validate` warns and prints the new form.

### 9. What each consumer wires to

Each consumer wires to identity, secrets through ESO, a TLS issuer, a storage class or COSI bucket, a database, a backup target, a DNS record and metrics; with a site provider the same wiring points at the site's service. The matrix, with what is built, is in [COMPONENTS.md](../COMPONENTS.md#integration-matrix); its consumers are the ones `identity.consumers` can name. The Kubernetes API's row follows amendment 3: Authentik on workload clusters only, a site IdP on every cluster, certificates as break-glass everywhere. UIs without OIDC go behind an OIDC-aware proxy, which needs its own decision.

### 10. What `dciab validate` checks

The schema enforces one `provider` per block with only its sub-block. `validate` adds what the schema can't:

- **Tier order** (decision 2), including ADR 0009's backup targets. DCiaB's Authentik never serves MGMT's or INFRA's API.
- **No double replication.** Longhorn with several replicas on replicated storage is a warning, since `validate` can't know the storage type offline.
- **Platform fit.** `vsphere-csi` and `proxmox-csi` only on their own platform, and Longhorn on a data disk.
- **Block storage fields.** `block.provider` for INFRA, with an error that names the usual choice, and each provider's fields.
- **Identity's** clients, issuers and roles.
- **Overrides** keyed by tier only: a cluster name is an error in `r1`.
- **Secret references** follow the existing rules.

For services not built yet:

- **Tier order.** An error when an override gives MGMT `seaweedfs`, or `netbox` with `mode: platform`.
- **Block storage.** `vendor-csi` names a driver pinned in `bundle.lock`. Every cluster with block storage has the four classes. Each cluster has exactly one default StorageClass. With `--live`, Longhorn with several replicas on replicated storage (Proxmox `rbd` or `cephfs`, vSphere `vsan`) is an error.
- **Object storage.** COSI only with `seaweedfs` or `rook-ceph`, and a bucket per consumer with `external`.
- **DNS.** With `external.mode: delegated`, `network.domain` is the delegated zone or inside it, and `--live` checks that the parent zone's NS records point at DCiaB's DNS. With `records`, the zone is `network.domain` or a parent of it; `rfc2136` needs a TSIG key, and `webhook` a provider pinned in `bundle.lock`.
- **IPAM.** A site NetBox's URL, token and CA, with the config's ranges still required.
- **Secrets.** `secrets: external` is an `https` Vault API, with a CA bundle unless the platform CA covers its address. `--live` checks that `/v1/sys/health` answers.

Built checks: [VALIDATE.md](../VALIDATE.md#providers), [IDENTITY.md](../IDENTITY.md#what-dciab-validate-checks).

## Alternatives considered

- **DCiaB as the only provider of everything.** Simplest, but it rules out sites that won't replace their IdP, array and DNS, and forces double replication on vSphere and Ceph.
- **A free-form `external` per service** (just a StorageClass name or issuer URL). `validate` can't check it, and consumers still need to know what's behind it. Kept only as `block.provider: existing`.
- **One `providers:` map at the top of `spec`.** It separates each choice from its settings; the `spec.pki` shape is already understood.
- **Authentik always, federating any site IdP.** The default, but some sites won't run a second IdP in front of their own, and Authentik would be a login dependency for nothing.
- **Rook-Ceph as the one storage system.** Ceph's weight on every site, small ones included. It stays an option.
- **OpenEBS in `r1`.** Mayastor needs reserved cores and huge pages (a node image and class change); Local PV LVM adds a provider where `r1` already has a `local` answer (decision 5). Future work, Local PV LVM first.
- **ceph-csi as the default on Proxmox with Ceph**, **a generic iSCSI driver**, **a site-built driver overlay in `r1`**: see decision 4.
- **Garage or MinIO instead of SeaweedFS.** Garage (AGPLv3) has no erasure coding and no COSI driver. MinIO's community repository was archived on 2026-04-25 with no new binaries, and its COSI driver is deprecated; a site running MinIO uses it as `external`.
- **A live NetBox CAPI IPAM provider.** Alpha, and MGMT would depend on INFRA (decision 7).

## Consequences

- The schema change is breaking in shape; the one-release `storage.longhorn` alias softens it.
- `bundle.lock` and the archive grow with each provider's components, each pinned.
- CI renders and validates every provider; the lab tests the usual choice per platform and each pinned vendor driver. Other site providers are "supported by configuration, not lab-tested".
- Order of work: schema and `validate`; `identity.kubernetes` and the `AuthenticationConfiguration`; `vsphere-csi` and `proxmox-csi`; the Longhorn data disk and four classes; COSI with SeaweedFS; `ceph-csi` and vendor drivers; then `external` DNS and `netbox` IPAM.
- Spikes: how OpenBao secrets reach Authentik blueprints, and whether rerunning the platform step changes nothing; SeaweedFS bucket versioning before Terrakube's state depends on it ([ADR 0006](0006-iac-path.md)).
- With `identity: external`, the site's IdP team is on the install path, so the docs list the clients to create from `consumers`.
- With `secrets: external`, the site's Vault holds recovery-critical material, so its backup and unseal procedures join DCiaB's DR plan (ADR 0009).

## References

Primary sources unless marked otherwise.

- vCenter Server identity federation, supported providers and versions (VMware docs; Broadcom is moving these to techdocs.broadcom.com, and no equivalent URL was found there): https://docs.vmware.com/en/VMware-vSphere/8.0/vsphere-authentication/GUID-0A3A19E6-150A-493B-8B57-37E19AB420F2.html
- Broadcom KB 435677, external federation with Okta, Entra ID or PingFederate: https://knowledge.broadcom.com/external/article/435677/external-federation-okta-microsoft-entra.html
- vSphere Container Storage Plug-in requirements (VMware docs; same caveat as above): https://docs.vmware.com/en/VMware-vSphere/8.0/vsphere-storage/GUID-BA795112-AFC4-4FCB-B5A6-1ACDCAB79ED3.html
- vSphere CSI driver releases (Kubernetes 1.34 to 1.36 for v3.8.0): https://github.com/kubernetes-sigs/vsphere-csi-driver/releases
- OpenEBS releases (Replicated PV Mayastor, Local PV LVM, ZFS, Hostpath; Alternatives considered): https://github.com/openebs/openebs/releases
- OpenEBS prerequisites (Mayastor huge pages, cores, `nvme-tcp`, three nodes; LVM `dm-snapshot`). Secondary: openebs.io couldn't be read, so this is a Netlify build of the OpenEBS docs; check against openebs.io: https://gallant-pasteur-5e438c.netlify.app/docs/quickstart-guide/prerequisites
- Proxmox CSI plugin (storage types, Apache 2.0): https://pkg.go.dev/github.com/sergelogvinov/proxmox-csi-plugin
- Kubernetes structured authentication (KEP-3331, stable in 1.34, several JWT issuers): https://www.kubernetes.dev/resources/keps/3331/
- Longhorn 1.11 release post (V2 data engine in technical preview): https://longhorn.io/blog/longhorn-v1.11.0/
- democratic-csi drivers (`freenas-*`, `zfs-generic-*`, `synology-iscsi`, `node-manual` for pre-created iSCSI volumes): https://github.com/democratic-csi/democratic-csi (the README was read through its ecosyste.ms index) and https://github.com/democratic-csi/charts
- COSI drivers and API versions: https://container-object-storage-interface.sigs.k8s.io/drivers
- Rook's CephCOSIDriver controller (source): https://pkg.go.dev/github.com/rook/rook@v1.14.3/pkg/operator/ceph/object/cosi, and the Rook COSI guide: https://rook.io/docs/rook/v1.18/Storage-Configuration/Object-Storage-RGW/cosi/
- SeaweedFS README (replication, 10+4 EC, license): https://raw.githubusercontent.com/chrislusf/seaweedfs/master/README.md
- Garage README (AGPLv3, small-to-medium scale): https://github.com/deuxfleurs-org/garage
- Garage site (three-zone replication): https://garagehq.deuxfleurs.fr/
- MinIO community repository (archived 2026-04-25; README on maintenance and source-only distribution): https://github.com/minio/minio
- ExternalDNS providers (in-tree and webhook): https://kubernetes-sigs.github.io/external-dns/latest
- NetBox CAPI IPAM provider (v0.1.0-alpha.1): https://beta.pkg.go.dev/github.com/erwin-kok/cluster-api-ipam-provider-netbox/internal/ipam
- Authentik blueprints: https://docs.goauthentik.io/customize/blueprints/
- Proxmox VE OpenID groups patch (pve-devel, March 2025): https://lists.proxmox.com/pipermail/pve-devel/2025-March/069397.html
