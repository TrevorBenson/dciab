# ADR 0009: Backup and disaster recovery

- Status: Accepted (2026-11-23)
- Date: 2026-11-22

## Context

When this ADR was written nothing was backed up: no Longhorn RecurringJobs, no etcd snapshots, no CAPI exports, and the bootstrap host's encrypted CA key, sealed passwords and kubeconfigs were copied nowhere. ADRs [0005](0005-secrets.md) and [0006](0006-iac-path.md) wanted OpenBao snapshots and Terrakube state off the site, but the config had no off-site target. Two constraints shape the design:

- **MGMT comes first.** MGMT needs a backup target long before INFRA's SeaweedFS exists. If MGMT backed up to SeaweedFS, restoring INFRA would need MGMT and restoring MGMT would need INFRA. So sites provide S3 or NFS for backups.
- **A copy on the same hardware isn't disaster recovery.** SeaweedFS on INFRA protects against a deleted volume or a bad upgrade, not against losing INFRA or the site.

Providers are [ADR 0008](0008-provider-pattern.md); placement across hosts and racks is [ADR 0010](0010-failure-domains.md). What is built, and how to use it, is in [BACKUP.md](../BACKUP.md).

## Decisions

### 1. Two kinds of target, and one rule

- **The site target** is the site's own S3 bucket or NFS export, outside DCiaB's clusters. It is required.
- **The off-site target** is S3 or NFS at another location, or removable media the site carries away. It holds the copy that survives losing the site.
- **The object provider** is the S3 endpoint chosen under ADR 0008 (`storage.object`): SeaweedFS on INFRA by default, or the site's S3.

The rule: every item in the critical set has a copy that isn't on DCiaB's own hardware, and a copy off the site. A site that can't have an off-site copy says so in the config, with a reason, and `dciab validate` warns on every run.

| Tier | Primary copy | Off-site copy |
| --- | --- | --- |
| MGMT (etcd, CAPI exports, MGMT's volumes) | Always the site target, never INFRA's SeaweedFS: restoring INFRA needs MGMT. `validate` rejects anything else | Copied from the site target (decision 8) |
| OpenBao | Always the site target (decision 4) | Copied from the site target |
| INFRA | The object provider, or the site target | Required for the critical set. With no off-site copy, `validate` errors unless INFRA backs up to the site target |
| Workload clusters | The object provider, or the site target | Recommended; the tenant decides |
| Recovery bundle (decision 10) | The site target | Required, plus an offline copy the site keeps |

**The critical set** is what a rebuild can't recreate from the archive, the config and Git: etcd snapshots of MGMT and INFRA, CAPI exports, OpenBao snapshots, CloudNativePG base backups and WAL, Forgejo repositories, Terrakube state, and the recovery bundle. Everything else (logs, metrics, workload data) is backed up on site, and off site where the site asks.

### 2. etcd snapshots on every cluster

Each cluster runs an **etcd snapshot CronJob** on a control plane node, a DCiaB add-on rather than part of the ClusterClass. KubeadmControlPlane has no backup of its own. A CronJob needs no new ClusterClass revision and no node roll, and it runs while the cluster's API works, which is when a snapshot is worth having.

- A snapshot holds every Secret in the cluster, so it is **age-encrypted before it leaves the node, to `spec.bootstrap.recipients` and to the backup key** (decision 10). The cluster holds only public keys, so a compromised cluster can't read its old snapshots.
- It goes to the tier's primary target. Jobs prune by their own rules and never rely on bucket lifecycle rules, which a site's S3 may not allow and NFS doesn't have.
- The etcd image is the cluster's own etcd pin; every tool comes from `bundle.lock`, through the site registry.
- Defaults: MGMT and INFRA every hour (24 hourly and 14 daily kept on the primary, 30 daily off site); workload clusters every 6 hours, on by default (7 days kept; off site is the tenant's choice). Every schedule and retention can be changed in `spec.backup` (decision 9), because sites' compliance needs differ.
- **Before any change to a control plane** (a Kubernetes upgrade, a ClusterClass revision change, a provider upgrade on MGMT), the step making the change takes a snapshot first and stops if the upload fails.
- For MGMT, an etcd restore is the first choice while MGMT's VMs still exist. It follows the Kubernetes procedure: every member restored from the same snapshot ([BACKUP.md](../BACKUP.md#mgmts-etcd-from-a-snapshot)).

### 3. CAPI state is exported, before the pivot and every day after

MGMT's etcd snapshot covers CAPI's objects only while MGMT's VMs can come back. To rebuild MGMT from nothing, DCiaB also exports them with `clusterctl move --to-directory`:

- **Before the pivot**, the `move` step exports the bootstrap cluster and puts it on the site target before moving anything, so if the bootstrap host dies during the move, MGMT's VMs aren't orphaned.
- **After the pivot**, the `adopt` step exports MGMT once.
- **Every day**, a CronJob on MGMT exports again: 14 kept on the site target, 30 off site.
- **Before any upgrade** of CAPI, its providers or MGMT's Kubernetes, the upgrade step exports first.

An export holds the clusters' CA and kubeconfig Secrets, so it is encrypted like an etcd snapshot. Cluster API says `move` wasn't designed as a backup tool: it expects stable clusters and never restores `status`. So exports are taken only when no Cluster is upgrading, scaling or remediating, the job checks that nothing was left paused, and an export is the fallback, used when MGMT's etcd can't be restored ([BACKUP.md](../BACKUP.md#cluster-api-state-from-an-export)).

### 4. OpenBao: raft snapshots to the site target, with credentials outside OpenBao

DCiaB uses OpenBao's documented snapshot CronJob (`openbao-snapshot-agent`, Kubernetes auth, a policy that only reads `sys/storage/raft/snapshot`):

- **Every hour**, kept 14 days on the site target and 90 days off site. OpenBao's barrier already encrypts a snapshot, so it isn't age-encrypted again; it is useless without the unseal or recovery keys ([ADR 0005](0005-secrets.md), decision 6).
- **The target is the site target, not SeaweedFS.** Restoring OpenBao is the first step in recovering INFRA, before SeaweedFS can be trusted. This amends ADR 0005 ([below](#amendment-to-adr-0005-2026-11-23)).
- **The target's credentials never live only in OpenBao.** They come from the config's `{file: ...}` or `{env: ...}` reference and DCiaB applies them as a Kubernetes Secret directly, not through External Secrets Operator (same amendment), with a copy in the recovery bundle. A restore therefore needs only the archive, the config, the recovery bundle and the key holders.

### 4a. Sites that provide only NFS: an S3 shim on MGMT

A site still provides S3 or NFS. Longhorn, the etcd snapshot job, the CAPI export and the copier can write to NFS; OpenBao's snapshot agent and CloudNativePG's Barman Cloud plugin need S3. So when the site target is NFS, DCiaB runs an **S3 shim on MGMT**: a single-instance SeaweedFS (already in the stack and pinned) with all its data and metadata on the site's NFS export, which OpenBao and CloudNativePG use as their site target. MGMT comes before INFRA, so ADR 0008's tier order holds and the primary copy stays off INFRA.

- Its credentials are applied like the site target's (decision 4) and kept in the recovery bundle.
- Everything is on the export, so a new shim (on a rebuilt MGMT, or a bootstrap host) serves the same objects during a restore.
- Throughput is limited by the export, and the shim relies on the NFS server's `fsync` and locking, so the release-gate drills include an NFS-only site.
- It runs only when the site target is NFS; `validate` says when it will.

### 5. CloudNativePG: the Barman Cloud plugin, WAL archiving and point-in-time recovery

CloudNativePG deprecated its in-tree Barman Cloud support in 1.26 and removes it in 1.32, so DCiaB starts on the **Barman Cloud plugin**: one `ObjectStore` per database cluster on the tier's primary target, continuous WAL archiving, and a daily base backup. Retention is 14 days on the `ObjectStore`, which is also the point-in-time recovery window; 30 days off site.

**Restores go to a new Cluster**, which archives to a new `serverName`, so a restore never overwrites the cluster it came from or its WAL. This covers every CloudNativePG database (Authentik, Forgejo, NetBox, Artifact Keeper, OpenVoxDB, Terrakube, AWX, SeaweedFS's filer). Postgres volumes get no volume backups: those are only crash-consistent, with no point-in-time recovery.

### 6. Block storage: Longhorn jobs, and retain classes for platform data

On Longhorn, backups come only from RecurringJobs, to the tier's primary target. Each of ADR 0008's four StorageClasses puts its volumes in a group:

- `replicated` (the default, `reclaimPolicy: Delete`): Longhorn's `default` group, snapshotted and backed up on MGMT and INFRA. On workload clusters a tenant opts a volume in.
- `replicated-retain` (`Retain`), for platform services with no backup of their own (Forgejo repositories, AWX projects, the OpenVox CA and code): snapshots and backups.
- `local-retain` (one replica, `strict-local`, `Retain`), for platform data that keeps its own copies and backs itself up (CloudNativePG, OpenBao, OpenSearch, SeaweedFS volume servers): snapshots only, so nothing is backed up twice. Where there is no local class these services use `replicated-retain` with the same snapshot-only jobs.
- `local` (one replica, `Delete`), for scratch data: a group with no jobs.

Groups and schedules are in [BACKUP.md](../BACKUP.md#longhorn). Retain classes, and **Argo CD never pruning platform PVCs**, mean no platform data is lost with its PVC or its application.

The other block providers (vSphere CSI, the Proxmox CSI driver, ceph-csi, the vendor SAN drivers) have no Longhorn-style backup to a target. There the platform's services rely on their own backups (decisions 4, 5 and 7), and raw volumes are the array's job. Tenant volumes on those providers wait for the tenant backup service (Velero), after r1, because the platform's own backups come first.

### 7. The other stateful services

- **SeaweedFS** is a backup store, so its buckets aren't backed up as a whole: the critical ones are copied off site (decision 8), and its filer metadata is on CloudNativePG. Replication is `010` (another rack) with two or more failure domains, `001` (another server) otherwise; erasure coding (10+4) only for warm backup buckets and only with at least four volume servers, so losing one server costs at most four shards.
- **OpenSearch**: daily snapshots to the object provider, 14 kept; audit and security indices also off site.
- **Prometheus**: nothing; metrics rebuild. Long-term storage is a later decision.
- **Forgejo**: its database, its repository volume on `replicated-retain`, and a weekly portable dump off site. With `gitMirror`, platform repositories are also push-mirrored to the site's Git service: a copy that needs no restore, and the first step if the site takes Git over.
- **Terrakube**: its database, and its state bucket, versioned for 30 days ([ADR 0006](0006-iac-path.md)) and copied off site.
- **Zot and Artifact Keeper**: only what the site pushed; everything DCiaB ships is in the archive.

How each is set up is in [BACKUP.md](../BACKUP.md#how-the-planned-pieces-will-work).

**The archive is the cold-start source for images.** After a full site loss, a bootstrap host serves the archive's images as `dciab seed` does on Day 0, so nothing needs INFRA's registry. The site keeps the archive of its current bundle version (the USB stick and one copy).

### 8. Off-site copies are made by one copier per tier

Producers write once, to their primary target. A **copier** CronJob per tier copies the critical prefixes to the off-site target every hour with **rclone** (pinned in `bundle.lock`), because one tool covers S3 and NFS.

- It copies and never syncs deletions; its off-site credentials can write but not delete. Retention is enforced by the off-site store, with object lock or versioning where it has them, which an NFS target can't give. One store keeps one retention, so `offsite.retentionDays` must be at least the largest off-site number in this ADR (90 days, OpenBao's).
- Its credentials, read credentials included, come from the config, are applied directly and are in the recovery bundle.
- The off-site copy lags by up to an hour; for CloudNativePG that is the off-site recovery point.
- `mode: site-replicated`: the site's S3 already replicates off site, and no copier runs.
- `mode: removable`: a site with no second location carries an encrypted export away (`dciab backup export`, every 7 days by default), because carried-away media is still a copy off the site. `dciab status` warns when the last one is too old. The off-site recovery point is then the last export.

### 9. `spec.backup`: one place for targets, schedules and retention

Every backup setting is under `spec.backup`, following ADR 0008's provider pattern: targets are named (`site`, `offsite`), each tier names the target it uses, and the object provider is referred to, not configured again. MGMT's tier is fixed to `site`. Defaults cover every schedule and retention, and any can be changed. The fields are in [CONFIG.md](../CONFIG.md#specbackup); settings for services not built yet (OpenBao, CloudNativePG, OpenSearch, the copier, `gitMirror`) join the schema with their code. A config without `spec.backup` falls back to its Longhorn `backupTarget`, with a warning ([the old form](../BACKUP.md#the-old-form)). What `validate` checks is in [BACKUP.md](../BACKUP.md#what-dciab-validate-checks).

### 10. The recovery bundle: bootstrap state, and who can open it

The bootstrap host isn't a backup location: its state can be lost, and it is retired after `finalize`. Everything a rebuild needs that isn't in the archive, the config or Git goes into a **recovery bundle** on the site target, copied off site, with an offline copy the site keeps: the encrypted platform CA key, the sealed hypervisor root passwords and break-glass kubeconfigs, OpenBao's unseal or recovery shares (each still encrypted to its holder), the target credentials (the shim's too), the backup key's private half, the newest CAPI export's location, the bundle version, a sha256 manifest and a canary per recipient. It holds only encrypted files.

**The backup key** is an age key pair that DCiaB generates unless the config gives its public half, and which must not be one of the recipients. Everything this ADR age-encrypts goes to it and to every recipient. Its private half is sealed to the recipients and kept in the bundle, and at the platform step also in OpenBao's platform KV mount, readable only by the platform admins and the restore roles. So on-call staff restore with OpenBao's help, and recipients are needed only when OpenBao itself is lost. Replacing it means a new pair; the old private half is kept until the last backup encrypted to it expires.

**Custody of the recipients' identities** is the one thing DCiaB can't back up, and it decides whether anything can be restored:

- An identity is never in the bundle, the config, Git or a cluster. Each recipient keeps theirs offline (a hardware token, or printed in a safe).
- At least two recipients keep theirs away from the site, in different places.
- The site keeps a custody record (who holds which, where) outside DCiaB.
- Once a year, and when a recipient changes, each recipient decrypts their canary. When one leaves, everything encrypted to the recipients is re-encrypted to the new list, OpenBao's shares are rekeyed, and the backup key is replaced.

### 11. Restores are drilled, not assumed

A backup counts only once a restore from it has passed. Restores are drilled in CI (kind) on every pull request that touches backup code and nightly, as release-gate drills on the reference platforms for what needs real disks, hypervisors or quorum holders (including MGMT rebuilt from nothing, an NFS-only site, and a full cold start in the `r1` gate), and at the site by a weekly restore canary and people's quarterly and yearly drills. The list is in [BACKUP.md](../BACKUP.md#restore-drills).

Every backup job and the copier export the time of their last success. Alertmanager alerts when that is older than twice the schedule ([ADR 0007](0007-detection-to-response.md), decision 4), and `dciab status` shows the age of the newest backup of each kind.

## Alternatives considered

- **MGMT backs up to INFRA's SeaweedFS.** Restoring either cluster would need the other.
- **Velero for everything.** Database volume backups are crash-consistent with no point-in-time recovery, CAPI restores lose `status`, and every cluster gains a stateful component. Velero comes later, for tenant workloads only.
- **etcd snapshots from a systemd timer set by the ClusterClass.** Runs without the API, but needs a class revision and a node roll on every cluster.
- **Only etcd snapshots for MGMT, or only CAPI exports.** An etcd restore needs MGMT's VMs; an export alone loses `status`. Both are kept, for different failures.
- **CloudNativePG's in-tree `barmanObjectStore`.** Deprecated since 1.26, removed in 1.32.
- **Longhorn volume backups for databases and OpenBao.** Crash-consistent, no point-in-time recovery.
- **OpenBao's automated raft snapshots.** A Vault Enterprise feature; OpenBao documents the CronJob.
- **Each producer writes to both targets.** Some tools (Longhorn's jobs, CloudNativePG's WAL archiver) take only one target.
- **Require S3 for OpenBao and CloudNativePG,** or **write to INFRA's SeaweedFS and copy to NFS.** The first takes back "S3 or NFS"; the second puts the primary copy back on INFRA. Both rejected for the shim.
- **Encrypt backups to the recipients only.** Every routine restore would need a recipient.
- **Off-site copies optional.** The default would be no disaster recovery.

## Consequences

- A site needs S3 or NFS for the site target and, unless it records otherwise, an off-site target with write-only credentials or a removable-media routine.
- Every cluster gets backup jobs, every tier a copier, and every step that changes a control plane a snapshot first; every tool is pinned in `bundle.lock` and in the archive. NFS-only sites run the S3 shim on MGMT.
- Restores need the backup key from OpenBao, or a recipient when OpenBao is lost; the recovery bundle always needs a recipient. Custody of identities becomes part of operating a site.
- Tenants get etcd snapshots by default; their volumes only when they opt in, until Velero after r1.
- Retain classes leave volumes behind: removing platform data is deliberate, and capacity must allow for released volumes.
- Off-site recovery points lag by up to the copier's interval.

## Amendment to ADR 0005 (2026-11-23)

[ADR 0005](0005-secrets.md) kept OpenBao's Raft snapshots on SeaweedFS, which runs on INFRA with credentials from OpenBao through ESO, so restoring OpenBao would have needed a service that depends on OpenBao.

- **ADR 0005, decision 1:** "kept off the cluster (S3 on SeaweedFS, plus a copy that leaves the site)" now reads: kept off the cluster on the **site target** (the site's S3, or the S3 shim of decision 4a), plus the off-site copy (decision 8), never on INFRA's SeaweedFS. Schedule and retention are in decision 4.
- **An exception to ADR 0005, decision 3 and its Consequences:** the credentials of the site and off-site targets (and the shim) don't come from OpenBao through ESO. DCiaB applies them from the config's `{file: ...}` or `{env: ...}` references as Kubernetes Secrets directly, with a copy in the recovery bundle. Every other secret still follows ADR 0005.

So restoring OpenBao needs only the site target, the recovery bundle and the key holders. The backup-target credentials are the one set of platform secrets not rotated through OpenBao; the site rotates them in its own storage and updates the config.

## References

- CloudNativePG, Barman Cloud plugin: [migrating from the in-tree support](https://cloudnative-pg.io/plugin-barman-cloud/docs/migration/) (deprecated in 1.26, removed in 1.32) and [introduction](https://cloudnative-pg.io/plugin-barman-cloud/docs/intro/).
- Longhorn: [setting a backup target](https://longhorn.io/docs/snapshots-and-backups/backup-and-restore/set-backup-target/); [multiple backup stores test plan, v1.8.0](https://longhorn.github.io/longhorn-tests/manual/release-specific/v1.8.0/test-multiple-backup-stores) (`backupTargetName` on StorageClasses and volumes); [recurring snapshots and backups](https://longhorn.io/docs/snapshots-and-backups/scheduling-backups-and-snapshots/).
- OpenBao: [snapshot CronJob](https://openbao.org/docs/platform/k8s/helm/examples/snapshot-cronjob/); [raft storage](https://openbao.org/docs/configuration/storage/raft/).
- Vault: [automated raft snapshots API](https://developer.hashicorp.com/vault/api-docs/system/storage/raftautosnapshots) (Vault Enterprise).
- Cluster API: [`clusterctl move`](https://cluster-api.sigs.k8s.io/clusterctl/commands/move) (`--to-directory` and `--from-directory` replace `clusterctl backup` and `restore`; not designed as a backup tool; `status` isn't restored).
- Kubernetes: [operating etcd clusters](https://kubernetes.io/docs/tasks/administer-cluster/configure-upgrade-etcd/).
- SeaweedFS: [replication](https://github.com/seaweedfs/seaweedfs/wiki/Replication); [erasure coding](https://deepwiki.com/seaweedfs/seaweedfs/4.4-erasure-coding) (Reed-Solomon 10+4, up to four lost shards, volumes read-only after encoding).
