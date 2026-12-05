# ADR 0011: Tenant self-service — Crossplane on INFRA, beside Argo CD and the IaC path

- Status: proposed
- Date: 2026-12-04

## Context

Once DCiaB's own tiers are up, the next goal is tenants serving themselves: asking for a cluster, a virtual machine, a database or a bucket without opening a ticket. Today's plan answers each part with a different tool. Argo CD app-of-apps Helm templates create Cluster API tenant clusters ([ROADMAP.md](../ROADMAP.md), `dciab platform`); everything with an API outside Kubernetes goes through the IaC path ([ADR 0006](0006-iac-path.md)), where tenant Authentik applications also go ([ADR 0008](0008-provider-pattern.md), decision 3).

One tenant cluster needs all of these:

| Where | What |
| --- | --- |
| MGMT | A Cluster from a ClusterClass, its node IP pools and its infrastructure credentials Secret |
| INFRA | A DNSEndpoint, an External Secrets store, an Argo CD cluster Secret and AppProject |
| Authentik | An OIDC client, when the cluster trusts Authentik |
| OpenBao | A Kubernetes auth mount for the cluster, and a role on it ([ADR 0005](0005-secrets.md), decision 2) |
| Services, when asked for | A bucket, a CloudNativePG database, a Forgejo organization |

Split across Helm templates and Terramate stacks, that is two pipelines and one stack per tenant. Several steps also can't run until the cluster exists: the OpenBao mount and the Argo CD registration need the new cluster's endpoint and CA. An OpenTofu run started by a merge shouldn't block on that, so the steps would end up as `dciab` code or hook Jobs. The same pattern repeats for a tenant's virtual machines outside Kubernetes.

Crossplane is a Kubernetes controller for building a platform API:

- A **composite resource definition** (XRD) adds a new kind, such as `WorkloadCluster`; each object of that kind is a **composite resource**.
- A **composition** lists what Crossplane creates for a composite resource, rendered by a pipeline of **composition functions**.
- **Providers** are Crossplane's controllers for outside APIs, and each object they manage is a **managed resource**. Many are generated with **Upjet** from a Terraform provider's schema.

Crossplane v2 composes any Kubernetes resource, not only managed resources, and composite resources can be namespaced, so one tenant's requests live in that tenant's namespace. This ADR decides whether Crossplane takes on that composition, where it runs, and how it shares the work with Argo CD and the IaC path.

## Decisions

### 1. Crossplane is the tenant API, and only that

Crossplane is the layer tenants use to ask for things. It doesn't build DCiaB's own tiers:

- **Day 0:** not used. The bootstrap is an ordered, scripted run that starts before any Kubernetes API exists, and nothing there is for Crossplane to manage. It never runs on the bootstrap cluster.
- **From `r2`:** `dciab platform` installs it on INFRA as one of INFRA's Argo CD applications, after Argo CD, OpenBao and Authentik are running.
- **Day 2:** tenant onboarding and offboarding, class revision moves, drift correction and quotas.

### 2. It runs on INFRA, and MGMT never depends on it

Crossplane runs on INFRA, next to the services most compositions call (Authentik, OpenBao, Forgejo, NetBox). It creates tenant objects on MGMT through `provider-kubernetes`, Crossplane's provider for objects in another cluster, with a credential limited as decision 6 says.

This keeps the tier rule ([ADR 0008](0008-provider-pattern.md), decision 2): MGMT's creation and recovery depend on nothing on INFRA, and workload clusters may use anything. If INFRA is down, existing tenant clusters keep running, because their Cluster objects live on MGMT and Cluster API keeps reconciling them. Only changes stop.

### 3. The tenant API

DCiaB ships the API as XRDs in the group `platform.dciab.io`:

| Kind | Scope | Created by | What it gives |
| --- | --- | --- | --- |
| `Tenant` | Cluster | The platform team, from the platform repository | The tenant's namespaces and quotas, an Argo CD AppProject, Authentik groups, an OpenBao KV mount `t-<tenant>/`, a Forgejo organization |
| `WorkloadCluster` | Namespaced | The tenant | A cluster from a named class revision, registered with Argo CD, OpenBao and DNS, with its addons |
| `VirtualMachine` | Namespaced | The tenant | A VM outside Kubernetes on Proxmox VE or vSphere (decision 8) |
| `Database`, `Bucket` | Namespaced | The tenant | Later: a CloudNativePG cluster, a COSI bucket claim or a site S3 bucket |

A namespaced composite resource composes only into its own namespace. What `WorkloadCluster` needs elsewhere (its Cluster on MGMT, its Argo CD cluster Secret in Argo CD's namespace) goes through `provider-kubernetes` objects with their own limited credentials (decision 6).

Tenant names start each tenant object's name, `t-<tenant>-…`, so a tenant cluster `web` of tenant `shop` is `t-shop-web` in Cluster API, DNS and its OpenBao mount `kubernetes/t-shop-web`. A rule on `Tenant` (CEL, or an admission policy if CEL can't reach the name) forbids `-` in tenant names, so two tenants' names can never produce the same object name.

**Versioning follows the ClusterClasses.** Two things are versioned separately:

- **Compositions.** Each released composition is its own object, named `<kind>-<provider>-rN` and labelled with its revision, never edited once released; a CI check enforces that, as `hack/check_frozen_classes.sh` does for classes. Composite resources use Crossplane's manual update policy and move to a new composition only when the platform team changes their selector; an admission policy refuses tenant writes to those fields (`spec.crossplane`), so one change never reaches every tenant at once.
- **Class revisions.** `WorkloadCluster` names the ClusterClass revision it uses ([VERSIONING.md](../VERSIONING.md)), so moving a cluster from class `r1` to `r2` changes one field, and rolls its nodes.

XRDs start at `v1alpha1`; a breaking change ships as a new version or a new XRD.

**Validation happens on apply.** XRD schemas carry OpenAPI and CEL rules, for example that DNS names stay inside the tenant's subdomain, so a bad request is refused before anything is created. Tenants never set ClusterClass variables or write Authentik or OpenBao objects directly.

**Status rolls up.** Each composite resource is Ready only when everything it composed is, and its conditions say what is missing.

### 4. Site values come from `dciab.yaml`, nowhere else

An `EnvironmentConfig` is a Crossplane object that compositions read shared values from. `dciab platform` renders a DCiaB-owned one from `dciab.yaml` into the Crossplane chart's values, as `dciab cluster-values` does for clusters: the domain, each service's provider choice, tenant VM ranges (decision 8) and tenant defaults. Compositions hold no site values. New config fields join the schema and `dciab validate` when this is built; their names are settled then, as in ADR 0008, decision 8.

The IaC path writes a separate `EnvironmentConfig` holding only IDs it generated (pool names, mount paths, flow IDs).

### 5. Compositions follow the provider pattern

Each ADR 0008 choice for a service, built-in or site-provided, gets its own composition, selected from the `EnvironmentConfig`. For example, `Bucket` composes a COSI `BucketClaim` with `storage.object.provider: seaweedfs`, and a pre-created bucket and its credentials with `external`. Tenant clusters trust Authentik or the site's IdP the same way.

Every composition for a kind publishes the same connection details (endpoint, CA, credentials), so tenants and their applications don't change from site to site, and moving a site to its own service changes compositions, not tenant requests.

### 6. What Crossplane may write, and how that is enforced

Crossplane's credentials can't all be limited to tenant objects by the services themselves, so each has its own control:

| Target | Crossplane may | Enforced by |
| --- | --- | --- |
| MGMT | Create and delete `t-*` namespaces and the Cluster API, IPAM and ExternalSecret objects in them; read Clusters there | Its service account's RBAC, plus a ValidatingAdmissionPolicy limiting it to `t-*` names. It gets no read on Secrets |
| INFRA | Create tenant namespaces' objects, Argo CD cluster Secrets and AppProjects named `t-*` | A ValidatingAdmissionPolicy on the same names; tenants get no RBAC on managed resources, `provider-kubernetes` objects or provider configs |
| OpenBao | Create `kubernetes/t-*` auth mounts, roles on them, and `t-*/` KV mounts | An OpenBao policy limited to those paths: `t-*/` mounts may only be of type `kv`, and on roles `allowed_parameters` lists every key it accepts, with `token_policies` pinned to the exact name of the tenant policy the IaC path owns, no globs, and the older `policies` key denied. A role that could name any policy, or a credential that writes policies, is effectively root. Crossplane never writes policies. How one tenant policy serves a mount per cluster (identity templates need each mount's accessor) without one tenant's role binding another's, and how OpenBao matches list values in `allowed_parameters`, are part of spike 2 |
| Authentik | Create `t-*` applications, providers and groups | Nothing in Authentik limits an API token by name, and a group can be made superuser. The residual risk is accepted: the token is Crossplane's alone, compositions never set superuser, and Authentik's event log is audited |
| Forgejo | Create `t-*` organizations | Forgejo can't limit organization creation by name: the same residual risk and audit |

Tenant clusters' infrastructure credentials (the class's `<cluster>-proxmox-credentials` or `<cluster>-vsphere-credentials` Secret) reach MGMT through an ExternalSecret from OpenBao that the composition creates; Crossplane never handles their values. Compositions read only the new cluster's endpoint, from the Cluster's `spec.controlPlaneEndpoint`, and its CA certificate, which comes with the service account's token (spike 2); never the `<cluster>-ca` or `<cluster>-kubeconfig` Secrets, which hold keys. Argo CD and OpenBao reach the cluster with a dedicated service account that a ClusterResourceSet on MGMT installs, never Cluster API's admin kubeconfig; how its token reaches INFRA is settled in spike 2 (decision 11).

### 7. The IaC path and Crossplane stay separate, and each object has one owner

Neither sits in front of the other:

- **The IaC path doesn't write composite resources.** Argo CD already delivers them from Git, and an OpenTofu run would only be a slower copy of that.
- **Crossplane doesn't run OpenTofu modules by default.** An OpenTofu workspace reconciled continuously skips Terrakube's plan, OPA policy and approval, and keeps state in a second place. A composition may use one (`provider-opentofu` or `provider-terraform`) only for a resource no provider covers, named with its reason in that composition's README.

They meet at the provider level instead. Upjet providers are generated from the same Terraform providers the IaC path uses. Both read one `bundle.lock` entry per provider, and a test fails if they drift apart.

| Owner | What | Why |
| --- | --- | --- |
| The IaC path (Terrakube) | Shared, one-of-a-kind foundations: Authentik flows and core applications, OpenBao core mounts and the templated tenant policies, the platform DNS zone, NetBox prefixes and the CAPI pools written from them, hypervisor pools, SDN and storage, Proxmox Datacenter Manager and vCenter, the site's external systems | Rare changes that need review, a plan and approval |
| Crossplane | Everything one tenant owns, named `t-<tenant>-…`: its clusters, VMs, OIDC clients, auth mounts and roles, DNS records, buckets and databases | Many objects, created and deleted with the tenant, some only once a cluster exists |

OPA rejects any IaC plan that touches a `t-` name.

### 8. Base virtual machines outside Kubernetes

`VirtualMachine` gives tenants a VM on either platform from the same request, with one composition per platform:

- **Proxmox VE:** an Upjet provider built from the bpg Terraform provider (`bpg/proxmox`).
- **vSphere:** an Upjet provider built from the vSphere Terraform provider.

A VM uses:

- **An image:** a base VM variant built from the `images/node-bootc/` recipe without the Kubernetes packages, pinned in `bundle.lock`.
- **An address:** from a tenant VM range in the site config, checked by `validate` against the site's networks. With `ipam: in-cluster`, a `GlobalInClusterIPPool` on MGMT rendered from that range, whose claims spike 1 proves are carried by CAPI exports and `clusterctl move`. With `ipam: netbox`, NetBox allocates the address directly through its provider and keeps the record.
- **A name:** a `DNSEndpoint`.
- **A place:** a failure domain from `spec.failureDomains` ([ADR 0010](0010-failure-domains.md)).
- **Policy and access:** OpenVox enrollment through the ENC ([COMPONENTS.md](../COMPONENTS.md)).

Each platform's provider has its own Proxmox VE token or vCenter role, limited to tenant pools and folders. It never reuses CAPMOX's or CAPV's credentials. Pools, SDN, storage and templates stay on the IaC path (decision 7).

`r1beta` keeps its planned standalone VMs ("Workload clusters and standalone VMs from each class", [ROADMAP.md](../ROADMAP.md)). If this ADR is accepted, `VirtualMachine` takes them over in `r2`.

### 9. Request flow and deletion guards

1. **Pull request.** The tenant adds or changes a composite resource in its repository on Forgejo. Forgejo Actions runs the Crossplane CLI's validate and render steps with the site's `EnvironmentConfig`, a diff against live state with read-only credentials (such as `crossplane-diff`), and OPA (conftest) on the rendered result for sizes and names. The result is a preview, not a plan: providers' effects outside Kubernetes aren't known until they run.
2. **Merge.** Argo CD syncs the tenant's repository with one AppProject per tenant, limited to the tenant's namespaces and to the namespaced `platform.dciab.io` kinds, never `Tenant`. It syncs as the tenant's own service account (sync impersonation), so admission policies can tell a tenant's writes from the platform team's. Argo CD tracks resources by annotation, so it never prunes what Crossplane creates, and a health check reports each composite resource's Ready condition. Admission policies on INFRA repeat the OPA checks.
3. **Composition.** Crossplane runs the composition's functions in order, but it doesn't hold one composed resource until another is ready. So the composition itself creates what needs the new cluster (the OpenBao mount, the Argo CD registration) only once it observes the cluster as ready; spike 2 picks how.
4. **Tenant workloads.** Once the cluster is registered, an Argo CD ApplicationSet cluster generator deploys the baseline addons and the tenant's own applications onto it.

A new tenant adds composite resources, not OpenTofu stacks or Terrakube workspaces. Drift in what Crossplane owns is corrected continuously; drift in the IaC path's stacks still opens a Forgejo issue ([ADR 0006](0006-iac-path.md), decision 7).

**One delete must not destroy a cluster or VM by mistake.** A revert, a moved file or a prune would otherwise do it. `WorkloadCluster` and `VirtualMachine` carry Argo CD's `Prune=confirm` and `Delete=confirm` sync options, and a ValidatingAdmissionPolicy on INFRA refuses to delete either unless it carries the offboarding annotation the platform team sets. A Crossplane `Usage` inside the resource's own composition wouldn't do: deleting the composite resource deletes the `Usage` with it.

### 10. Packaging, backup and recovery

**Packaging for an air-gapped site:**

- **Core:** Crossplane's own Helm chart, pinned in `bundle.lock`.
- **Providers and functions:** OCI packages pinned by digest in `bundle.lock`, with their runtime images, carried in the archive with oras ([ADR 0003](0003-archive-images-with-oras.md)). An `ImageConfig` points every package pull at the site's registry, and automatic dependency resolution is off. Digest pinning is the control; Crossplane's signature checks are still alpha, behind a flag. The `Provider` and `Function` objects are templates in a DCiaB chart; Crossplane's package manager then installs their CRDs and controllers, the way an operator does.
- **Who builds what:** Upbound's public registry keeps its official package versions for 12 months, and backports need a subscription, which an archive that must stay rebuildable can't rely on. DCiaB builds and signs every provider it ships from source: Apache 2.0 sources where Upbound or `crossplane-contrib` publish them, and community Upjet ports (References) or its own Upjet builds for Authentik, Proxmox VE, vSphere, NetBox and Forgejo. OpenBao uses a Vault provider, since OpenBao keeps Vault's API. Where a provider embeds a Terraform binary, DCiaB uses OpenTofu. Every provider must offer namespaced managed resources (Crossplane v2), since namespaced composite resources compose them.
- **Credentials:** each provider's credential comes from OpenBao through External Secrets ([ADR 0005](0005-secrets.md)), limited as decision 6 says.

**Backup and recovery** ([ADR 0009](0009-backup-and-dr.md)):

- **Restoring INFRA** restores its etcd snapshot, which holds every managed resource and its external ID, but with the policies it had, so providers would push the snapshot's older specs onto newer objects. The order is: the providers' `DeploymentRuntimeConfig`s are set to zero replicas before INFRA's workers are uncordoned, since Crossplane rebuilds provider deployments from them; DCiaB's `EnvironmentConfig` gets a restore flag, and composite resources reconcile with it set, so their compositions set every managed resource to Crossplane's read-only `Observe` management policy. The restore checks that every managed resource shows `Observe`, then starts the providers. Each managed resource's status then shows its external object, and the restore compares that with the spec. A composite resource whose managed resources don't match is paused (`crossplane.io/paused`) and handled by hand. The flag is then cleared, so the rest get their full policy back. A paused managed resource can't be compared, because it doesn't refresh its status. Nothing is deleted during a restore. A rebuild from Git alone works only for kinds whose external names are predictable (OpenBao paths, Forgejo organizations, Kubernetes objects); Authentik, Proxmox VE and vSphere objects are identified by IDs the services assign, so each composition's README says whether its kind can be rebuilt.
- **Restoring MGMT** from a CAPI export older than a tenant cluster would let `provider-kubernetes` recreate that Cluster while its old VMs still run. So `provider-kubernetes` is scaled to zero before a MGMT restore; it serves INFRA's objects too, so tenant changes stop until it is back. Verification pauses the `WorkloadCluster`s of clusters missing from the restored state (`crossplane.io/paused`), sets their `provider-kubernetes` objects to `Observe`, and deals with their old VMs before the provider scales back up and they resume. A CAPI export also runs once a new tenant cluster is provisioned or a deleted one is gone, within ADR 0009 decision 3's rule that exports wait while a cluster is changing.

### 11. When it lands

Crossplane is an `r2` candidate, alongside Terrakube and AWX; this ADR adds it to the roadmap's later releases. Until then, `r1beta` tenant clusters keep the planned Helm app-of-apps, with values shaped like the `WorkloadCluster` spec.

Three spikes come before this ADR is accepted:

1. **Offline install and restore:** Crossplane, its functions and providers installed from the archive with no network; an INFRA restore in decision 10's order that takes existing objects back without duplicates; tenant VM address claims carried by CAPI exports and `clusterctl move`.
2. **`WorkloadCluster` built three ways:** with compositions only; with a composition that wraps the existing `capi-cluster` chart; and with Helm, an ApplicationSet and a hook Job. Also: the service-account path for Argo CD and OpenBao (decision 6), and moving an `r1beta` tenant cluster to Crossplane without deleting it. Crossplane is kept only if it needs less code that waits on the new cluster, recovers from a failed step without manual cleanup, passes the restore drill, and offboards a tenant in fewer steps.
3. **Providers:** Upjet builds of the Authentik, bpg and vSphere Terraform providers with namespaced managed resources, pinned and signed, creating and adopting one object each in the lab.

## Alternatives considered

Rejected unless noted; reasons not given here are in the decision named.

- **No Crossplane: Helm app-of-apps for clusters, Terramate stacks for everything else.** Works, but needs a stack per tenant, and steps that wait for a new cluster become `dciab` code or hook Jobs. Kept for `r1beta` (decision 11).
- **Compose an Argo CD Application of the existing `capi-cluster` chart**, instead of rebuilding the chart's defaults and pools in a composition. Not rejected: weighed in spike 2.
- **kro.** Lighter, but it composes only Kubernetes resources. Authentik, OpenBao, Forgejo and the hypervisors would stay on the IaC path, and the split this ADR removes would come back.
- **OpenTofu workspaces as Crossplane's default backend**: decision 7.
- **Crossplane on MGMT.** Its compositions call services on INFRA, so MGMT would run controllers that depend on INFRA, against the tier rule.
- **Crossplane from Day 0, on the bootstrap cluster.** Redfish installs are long runs with waits and reboots that providers model badly, and the first steps run before any Kubernetes API exists (decision 1).
- **Crossplane building INFRA itself, from a `Site` composite resource on MGMT.** A clean-sheet design could do this, with MGMT rebuilding a lost INFRA from the objects it holds. Rejected for now: it puts INFRA's services in MGMT's dependencies, and the Day 1 path is already designed without it.

## Consequences

- One tenant contract, validated on apply; per-cluster wiring that would otherwise be `dciab` code, hook Jobs or a stack per tenant; offboarding as an explicit, guarded step; one tenant API at every site, whichever providers the site uses; tenant access as namespace RBAC and an AppProject, with no Terrakube team per tenant.
- Another controller to run and upgrade; DCiaB builds, signs and maintains several Upjet providers; compositions and their functions are code that needs CI.
- Tenant requests get a preview and policy checks, not the reviewed plan and approval the IaC path gives: a provider's effects outside Kubernetes are known only once it runs.
- Crossplane's Authentik and Forgejo credentials can't be limited by those services; the residual risk is accepted and audited (decision 6).
- **Other documents change if this is accepted:** [ADR 0005](0005-secrets.md) decision 2 (Crossplane as a caller that writes mounts and roles); [ADR 0006](0006-iac-path.md), which narrows to the shared foundations and owns the templated tenant policies; [ADR 0008](0008-provider-pattern.md) decision 3 (tenant Authentik applications move to Crossplane) and decision 7 (tenant VM addresses); [ADR 0009](0009-backup-and-dr.md) decision 3 and the INFRA and MGMT restores (decision 10); [ADR 0010](0010-failure-domains.md) (VM placement); VERSIONING.md (frozen composition revisions); COMPONENTS.md's integration matrix; and the roadmap's standalone VMs, which move to `r2`.

## References

- Crossplane v2, what's new (namespaced composite and managed resources, composing any Kubernetes resource): https://docs.crossplane.io/v2.0/whats-new/
- Crossplane composite resource definitions (scope: namespaced, cluster, legacy cluster): https://docs.crossplane.io/latest/composition/composite-resource-definitions/
- Crossplane composition revisions (generated revisions, manual update policy, selectors): https://docs.crossplane.io/latest/composition/composition-revisions/
- Upbound package policies (12-month availability of official package versions, backports by subscription): https://docs.upbound.io/providers/policies/
- Upjet, generating Crossplane providers from Terraform providers: https://github.com/crossplane/upjet
- An Upjet port of the Authentik Terraform provider (community): https://github.com/hops-ops/provider-authentik
- `provider-proxmox-bpg`, an Upjet provider for Proxmox VE (community): https://github.com/valkiriaaquatica/provider-proxmox-bpg
- The bpg Terraform provider for Proxmox VE: https://github.com/bpg/terraform-provider-proxmox
- `provider-vspherevm`, an Upjet provider built from the vSphere Terraform provider (community): https://github.com/stuttgart-things/provider-vspherevm
- `crossplane-contrib/provider-terraform-vsphere` (archived): https://github.com/crossplane-contrib/provider-terraform-vsphere
- kro, the Kube Resource Orchestrator: https://github.com/kubernetes-sigs/kro
