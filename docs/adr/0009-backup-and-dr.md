# ADR 0009: Backup and disaster recovery

- Status: Accepted (2026-11-23), amended:
  - 2026-11-30: every cluster with block storage has all four classes, and one without has none (decision 6, following ADR 0008, amendment 2).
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
| MGMT (etcd, CAPI exports, and volumes with `overrides.mgmt`) | Always the site target, never INFRA's SeaweedFS: restoring INFRA needs MGMT. `validate` rejects anything else | Copied from the site target (decision 8) |
| OpenBao | Always the site target (decision 4) | Copied from the site target |
| INFRA | The object provider, or the site target | Required for the critical set. With no off-site copy, `validate` errors unless INFRA backs up to the site target |
| Workload clusters | The object provider, or the site target | Recommended; the tenant decides |
| Recovery bundle (decision 10) | The site target | Required, plus an offline copy the site keeps |

**The critical set** is what a rebuild can't recreate from the archive, the config and Git: etcd snapshots of MGMT and INFRA, CAPI exports, OpenBao snapshots, CloudNativePG base backups and WAL, Forgejo repositories, Terrakube state, and the recovery bundle. Everything else that is backed up stays on site, and goes off site where the site asks (decisions 6 and 7 say what that covers).

### 2. etcd snapshots on every cluster

Each cluster runs an **etcd snapshot CronJob** on a control plane node, a DCiaB add-on rather than part of the ClusterClass. KubeadmControlPlane has no backup of its own. A CronJob needs no new ClusterClass revision and no node roll, and it runs while the cluster's API works, which is when a snapshot is worth having.

- A snapshot holds every Secret in the cluster, so it is **age-encrypted before it leaves the node, to `spec.bootstrap.recipients` and to the backup key** (decision 10). The cluster holds only public keys, so a compromised cluster can't read its old snapshots.
- It goes to the tier's primary target. Jobs prune by their own rules and never rely on bucket lifecycle rules, which a site's S3 may not allow and NFS doesn't have.
- The etcd image is the cluster's own etcd pin; every tool comes from `bundle.lock`, through the site registry.
- Every cluster takes snapshots by default, workload clusters included. A workload cluster's off-site copy is the tenant's choice. The default schedules and on-site retentions are in [BACKUP.md](../BACKUP.md#schedules-and-retention), and the off-site retention is in decision 8. `spec.backup` changes any of them (decision 9), because sites' compliance needs differ.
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
- **A restore** is `bao operator raft snapshot restore -force` onto a new OpenBao, with `-force` because its keys differ. It is then unsealed with the original unseal keys, or the original auto-unseal key, which the site backs up under its own procedures.

### 4a. Sites that provide only NFS: an S3 shim on MGMT

A site still provides S3 or NFS. Longhorn, the etcd snapshot job, the CAPI export and the copier can write to NFS; OpenBao's snapshot agent and CloudNativePG's Barman Cloud plugin need S3. So when the site target is NFS, DCiaB runs an **S3 shim on MGMT**: a single-instance SeaweedFS (`weed server` with its filer, already in the stack and pinned) with all its data and metadata on the site's NFS export, which OpenBao and CloudNativePG use as their site target. MGMT comes before INFRA, so ADR 0008's tier order holds and the primary copy stays off INFRA.

- Its credentials are applied like the site target's (decision 4) and kept in the recovery bundle.
- Everything is on the export, so a new shim (on a rebuilt MGMT, or a bootstrap host) serves the same objects during a restore.
- Throughput is limited by the export, and the shim relies on the NFS server's `fsync` and locking, so the release-gate drills include an NFS-only site.
- It runs only when the site target is NFS; `validate` says when it will.

### 5. CloudNativePG: the Barman Cloud plugin, WAL archiving and point-in-time recovery

CloudNativePG deprecated its in-tree Barman Cloud support in 1.26 and removes it in 1.32, so DCiaB starts on the **Barman Cloud plugin**: one `ObjectStore` per database cluster on the tier's primary target, continuous WAL archiving, and a daily base backup. Retention is 14 days on the `ObjectStore`, which is also the point-in-time recovery window; 30 days off site.

- Each Cluster lists the plugin in its `plugins` with `isWALArchiver: true`, and its `ObjectStore` has its own `serverName`.
- A `ScheduledBackup` with `method: plugin` takes the daily base backup.

**Restores go to a new Cluster**, bootstrapped from the `ObjectStore` with a target time for point-in-time recovery. It archives to a new `serverName`, so a restore never overwrites the cluster it came from or its WAL. This covers every CloudNativePG database (Authentik, Forgejo, NetBox, Artifact Keeper, OpenVoxDB, Terrakube, AWX, SeaweedFS's filer). Postgres volumes get no volume backups: those are only crash-consistent, with no point-in-time recovery.

### 6. Block storage: Longhorn jobs, and retain classes for platform data

On Longhorn, backups come only from RecurringJobs, to the tier's primary target. Each of ADR 0008's four StorageClasses puts its volumes in a group:

- `replicated` (the default, `reclaimPolicy: Delete`): Longhorn's `default` group, snapshotted and backed up on INFRA, and on MGMT when it has block storage. On workload clusters a tenant opts a volume in.
- `replicated-retain` (`Retain`), for platform services with no backup of their own (Forgejo repositories, AWX projects, the OpenVox CA and code): snapshots and backups.
- `local-retain` (one replica, `strict-local`, `Retain`), for platform data that keeps its own copies and backs itself up (CloudNativePG, OpenBao, OpenSearch, SeaweedFS volume servers): snapshots only, so nothing is backed up twice.
- `local` (one replica, `Delete`), for scratch data: the `scratch` group, with no jobs.

Every cluster DCiaB gives block storage has all four classes (ADR 0008, decision 5). MGMT without `overrides.mgmt`, and a workload cluster without `overrides.workload`, get no block storage from DCiaB (ADR 0008, decision 4a), so they have no classes and no Longhorn jobs.

Groups and schedules are in [BACKUP.md](../BACKUP.md#longhorn). Retain classes, and **Argo CD never pruning platform PVCs**, mean no platform data is lost with its PVC or its application.

The other block providers (vSphere CSI, the Proxmox CSI driver, ceph-csi, the vendor SAN drivers) have no Longhorn-style backup to a target. There the platform's services rely on their own backups (decisions 4, 5 and 7), and raw volumes are the array's job. Tenant volumes on those providers wait for the tenant backup service (Velero), after r1, because the platform's own backups come first.

### 7. The other stateful services

- **SeaweedFS** is a backup store, so its buckets aren't backed up as a whole: the critical ones are copied off site (decision 8), and its filer metadata is on CloudNativePG. Replication is `010` (another rack) with two or more failure domains, `001` (another server) otherwise; erasure coding (10+4) only for warm backup buckets and only with at least four volume servers, so losing one server costs at most four shards. Erasure coding converts full, quiet volumes, which are read-only after it.
- **OpenSearch**: a snapshot repository on the object provider and a Snapshot Management policy: daily snapshots, 14 kept. Audit and security indices also go off site.
- **Prometheus**: nothing; metrics rebuild. Local retention is sized for 15 days. Long-term storage is a later decision.
- **Forgejo**: its database, and its repository and LFS volume on `replicated-retain` (decision 6). A weekly `forgejo dump` to the object provider is a portable copy: 4 kept, and copied off site. Restores are checked with `git fsck`. With `gitMirror`, platform repositories are also push-mirrored to the site's Git service on every push: a copy that needs no restore, and the first step if the site takes Git over.
- **Terrakube**: its database, and its state bucket, versioned for 30 days ([ADR 0006](0006-iac-path.md)) and copied off site.
- **Zot and Artifact Keeper**: only what the site pushed; everything DCiaB ships is in the archive. Their storage is on the object provider, kept 30 days, and copied off site when the site asks.

**The archive is the cold-start source for images.** After a full site loss, a bootstrap host serves the archive's images as `dciab seed` does on Day 0, so nothing needs INFRA's registry. The site keeps the archive of its current bundle version (the USB stick and one copy).

### 8. Off-site copies are made by one copier per tier

Producers write once, to their primary target. A **copier** CronJob per tier copies the critical prefixes to the off-site target every hour with **rclone** (pinned in `bundle.lock`), because one tool covers S3 and NFS.

- It copies (`rclone copy`, never `sync`), so deletions don't reach the off-site target. Its off-site credentials can write but not delete. Retention is enforced by the off-site store, with object lock or versioning where it has them, which an NFS target can't give. One store keeps one retention, so `offsite.retentionDays` must be at least the largest off-site number in this ADR (90 days, OpenBao's).
- Its credentials come from the config, are applied directly and are in the recovery bundle. Its read credentials are for restores.
- The off-site copy lags by up to an hour; for CloudNativePG that is the off-site recovery point.
- `mode: site-replicated`: the site's S3 already replicates off site, and no copier runs.
- `mode: removable`: a site with no second location carries an encrypted export away (`dciab backup export`, every 7 days by default), because carried-away media is still a copy off the site. The off-site recovery point is then the last export.
  - `dciab backup export <path>` writes the newest copy of the critical set and the recovery bundle to the disk, as one archive age-encrypted to the recipients and the backup key.
  - The time of the last export is recorded on the site target, and `dciab status` warns when it is older than `everyDays`.

### 9. `spec.backup`: one place for targets, schedules and retention

Every backup setting is under `spec.backup`, following ADR 0008's provider pattern: targets are named (`site`, `offsite`), each tier names the target it uses, and the object provider is referred to, not configured again. MGMT's tier is fixed to `site`. Defaults cover every schedule and retention, and any can be changed. The fields are in [CONFIG.md](../CONFIG.md#specbackup); settings for services not built yet (OpenBao, CloudNativePG, OpenSearch, the copier, `gitMirror`) join the schema with their code. A config without `spec.backup` falls back to its Longhorn `backupTarget`, with a warning ([the old form](../BACKUP.md#the-old-form)). What `validate` checks is in [BACKUP.md](../BACKUP.md#what-dciab-validate-checks).

The services not built yet have planned defaults; they join `spec.backup.schedules` with their code. OpenBao's snapshot runs at 15 minutes past every hour, and the copier at 45 minutes past. CloudNativePG's base backup runs at 03:00, and OpenSearch's snapshot at 04:00. What each keeps is in decisions 4, 5 and 7.

### 10. The recovery bundle: bootstrap state, and who can open it

The bootstrap host isn't a backup location: its state can be lost, and it is retired after `finalize`. Everything a rebuild needs that isn't in the archive, the config or Git goes into a **recovery bundle** on the site target. The copier copies it off site, and the site keeps an offline copy with the archive. The bundle holds the encrypted platform CA key, the sealed hypervisor root passwords and break-glass kubeconfigs, OpenBao's unseal or recovery shares (each still encrypted to its holder), the target credentials (the shim's too), the backup key's private half, the newest CAPI export's location, the bundle version, a sha256 manifest and a canary per recipient. It holds only encrypted files, and no plaintext leaves the bootstrap host. `dciab` writes it after `seed`, after `move`, at `finalize`, and whenever its contents change.

**The backup key** is an age key pair that DCiaB generates unless the config gives its public half, and which must not be one of the recipients. Everything this ADR age-encrypts goes to it and to every recipient. Its private half is sealed to the recipients and kept in the bundle, and at the platform step also in OpenBao's platform KV mount, readable only by the platform admins and the restore roles. So on-call staff restore with OpenBao's help, and recipients are needed only when OpenBao itself is lost. Replacing it means a new pair; the old private half is kept until the last backup encrypted to it expires.

**Custody of the recipients' identities** is the one thing DCiaB can't back up, and it decides whether anything can be restored:

- An identity is never in the bundle, the config, Git or a cluster. Each recipient keeps theirs offline (a hardware token, or printed in a safe).
- At least two recipients keep theirs away from the site, in different places.
- The site keeps a custody record (who holds which, where) outside DCiaB.
- Once a year, and when a recipient changes, each recipient decrypts their canary. When one leaves, everything encrypted to the recipients is re-encrypted to the new list, OpenBao's shares are rekeyed, and the backup key is replaced.

### 11. Restores are drilled, not assumed

A backup counts only once a restore from it has passed.

**In CI (kind),** with SeaweedFS in the kind cluster as the S3 target:

| Drill | Passes when | When |
| --- | --- | --- |
| etcd snapshot job | The snapshot decrypts with a test recipient identity and with the test backup key, restores with `etcdutl` into a standalone etcd, and a marker key reads back | Every pull request that touches backup code |
| CAPI export and import | The e2e management cluster's objects export with `--to-directory`, import into a second kind cluster with `--from-directory`, and `hack/e2e/verify.py` passes there | Every pull request that touches backup code |
| CloudNativePG | A base backup and WAL go to the `ObjectStore`, a new Cluster recovers to a target time, and the rows written before it are there and those after aren't | Nightly |
| OpenBao | A raft snapshot from the snapshot agent restores into a new OpenBao, which unseals with the original keys and reads a known secret | Nightly |
| Recovery bundle | The bundle's manifest checks out and each canary decrypts with its test identity | Every pull request that touches backup code |

**As release-gate drills on the reference platforms** (vSphere and Proxmox), because they need real disks, hypervisors or quorum holders:

| Drill | When |
| --- | --- |
| Longhorn: back up a volume, restore it to a new PVC, compare checksums | With the first Longhorn RecurringJobs, then before each release |
| MGMT etcd restore on all members | Before each release; a person approves, as it stops MGMT |
| MGMT rebuilt from the archive, the config, the recovery bundle and the newest CAPI export | Before each release, and in the `r1` gate |
| OpenBao restore with a Shamir quorum | With the platform step, then before each release |
| An NFS-only site target: OpenBao and CloudNativePG back up through the S3 shim, and restore from a new shim on the same export | Before each release |
| Full-site cold start: every host powered off, then brought back in the documented order | The `r1` gate |

**At a site,** an in-cluster restore canary restores the newest CloudNativePG backup and one Longhorn backup to a scratch namespace every week, checks them and deletes them. A failed canary is an alert. People drill an OpenBao restore every quarter and a cold start every year.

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
