# ADR 0011: Tenant self-service — Crossplane composes what each tenant asks for

- Status: Proposed
- Date: 2026-12-04

## Context

Once DCiaB's own tiers are up, the next goal is tenants serving themselves: asking for a cluster, a virtual machine, a database or a bucket without opening a ticket. Today's plan answers each part of that with a different tool. Argo CD app-of-apps Helm templates create Cluster API tenant clusters ([ROADMAP.md](../ROADMAP.md), `dciab platform`); everything with an API outside Kubernetes goes through the IaC path ([ADR 0006](0006-iac-path.md)), where tenant Authentik applications also go ([ADR 0008](0008-provider-pattern.md), decision 3).

One tenant cluster needs all of these:

| Where | What |
| --- | --- |
| MGMT | A Cluster from a ClusterClass, and its IP address claims |
| INFRA | A DNSEndpoint, an External Secrets store, an Argo CD cluster Secret and AppProject |
| Authentik | An OIDC client, when the cluster trusts Authentik |
| OpenBao | A Kubernetes auth mount for the cluster, with its policy and role ([ADR 0005](0005-secrets.md), decision 2) |
| Optional | A bucket, a CloudNativePG database, a Forgejo organization |

Split across Helm templates and Terramate stacks, that is two pipelines and one stack per tenant. Several steps also can't run until the cluster exists: the OpenBao mount and the Argo CD registration need the new cluster's endpoint and CA. A Terraform run started by a merge can't wait for that, so the steps would end up as `dciab` code or hook Jobs. The same pattern repeats for a tenant's virtual machines outside Kubernetes.

Crossplane v2 composes any Kubernetes resource, not only its own managed resources, and its composite resources are namespaced, so one tenant's requests live in that tenant's namespace. This ADR decides whether Crossplane takes on that composition, where it runs, and how it shares the work with Argo CD and Terraform.

## Decisions

### 1. Crossplane is the tenant API, and only that

Crossplane is the layer tenants use to ask for things. It doesn't build DCiaB's own tiers:

- **Day 0:** not used. The bootstrap is an ordered, scripted run that works before any Kubernetes API exists, and there is nothing for Crossplane to manage yet.
- **Day 1:** installed by `dciab platform` as one of INFRA's Argo CD applications, after Argo CD, OpenBao and Authentik are running.
- **Day 2:** this is where it pays off: tenant onboarding and offboarding, cluster class revision moves, drift correction and quotas.

It never runs on the bootstrap cluster. During `clusterctl move` MGMT's Cluster object leaves the bootstrap cluster, and a composition there would see it vanish and create a second MGMT.

### 2. It runs on INFRA, and MGMT never depends on it

Crossplane runs on INFRA, next to the services most compositions call (Authentik, OpenBao, Forgejo, NetBox). It creates tenant Cluster objects and IP address claims on MGMT through `provider-kubernetes`, with a MGMT credential that can write only tenant namespaces.

This keeps the tier rule ([ADR 0008](0008-provider-pattern.md), decision 2): MGMT's creation and recovery depend on nothing on INFRA, and workload clusters may use anything. If INFRA is down, existing tenant clusters keep running, because their Cluster objects live on MGMT and CAPI keeps reconciling them. Only changes stop.

### 3. The tenant API

DCiaB ships the API as composite resource definitions (XRDs) in the group `platform.dciab.io`, all namespaced:

| Kind | What it gives the tenant |
| --- | --- |
| `Tenant` | Namespaces, quotas, an Argo CD AppProject, Authentik groups, an OpenBao mount and policy, a Forgejo organization |
| `WorkloadCluster` | A cluster from a named class revision, registered with Argo CD, OpenBao and DNS, with its addons |
| `VirtualMachine` | A VM outside Kubernetes on Proxmox VE or vSphere (decision 7) |
| `Database`, `Bucket` | Later: a CloudNativePG cluster, a COSI bucket claim or a site S3 bucket |

**Versioning follows the ClusterClasses.** Compositions carry revisions named like class revisions (`rN`, [VERSIONING.md](../VERSIONING.md)), and a released revision is never edited. Existing composite resources move to a new composition revision only when an operator says so, so one change never reaches every tenant at once. `WorkloadCluster` names its class revision, so moving a cluster from `r1` to `r2` changes one field.

**Validation happens on apply.** XRD schemas carry OpenAPI and CEL rules, so a bad request is refused before anything is created. Tenants never see ClusterClass variables, Authentik or OpenBao.

**Status rolls up.** Each composite resource is Ready only when everything it composed is, and its conditions say what is missing.

### 4. Compositions follow the provider pattern

Each service's built-in and site-provided providers ([ADR 0008](0008-provider-pattern.md)) get one composition each, chosen by the site's config. For example, `Bucket` composes a COSI `BucketClaim` with `storage.object.provider: seaweedfs`, and a pre-created bucket and its credentials with `external`. Tenant clusters trust Authentik or the site's IdP the same way.

Every composition for a kind publishes the same connection details (endpoint, CA, credentials), so tenants and their applications don't change from site to site, and moving a site to its own service changes compositions, not tenant requests.

### 5. Terraform and Crossplane stay separate, and each object has one owner

Neither sits in front of the other:

- **Terraform doesn't write composite resources.** That would be a slower Argo CD.
- **Crossplane doesn't run Terraform modules by default.** A Terraform workspace reconciled continuously skips Terrakube's plan, OPA policy and approval ([ADR 0006](0006-iac-path.md)), and keeps state in a second place. A composition may use a workspace (`provider-opentofu` or `provider-terraform`) only for a resource no provider covers, named with its reason in that composition's README.

They meet at the provider level instead. Crossplane providers built with Upjet wrap the same Terraform providers the IaC path uses, so DCiaB builds both from one pinned version per provider (decision 8), and their resource schemas match.

**Ownership:**

| Owner | What | Why |
| --- | --- | --- |
| Terraform (Terrakube) | Shared, one-of-a-kind foundations: Authentik flows and core applications, OpenBao core mounts and policies, the platform DNS zone, NetBox prefixes and the CAPI pools written from them, hypervisor pools, SDN and storage, Proxmox Datacenter Manager and vCenter, the site's external systems | Rare changes that need review, a plan and approval |
| Crossplane | Everything one tenant owns, named `tenant-<name>-…`: its clusters, VMs, OIDC clients, OpenBao mounts and roles, DNS records, buckets and databases | Many objects, created and deleted with the tenant, some only once a cluster exists |

OPA rejects any Terraform plan that touches a `tenant-` name, and Crossplane's provider credentials can only write tenant objects. Terraform hands Crossplane the IDs compositions need (pool names, mount paths, flow IDs) by writing an `EnvironmentConfig` on INFRA from its outputs.

### 6. How a request flows

1. **Pull request.** The tenant adds or changes a composite resource in its repository on Forgejo. Forgejo Actions validate it against the XRD schemas and post the rendered result (`crossplane render`) as a comment, which serves as the plan.
2. **Merge.** Argo CD syncs the tenant's repository with one AppProject per tenant, limited to the tenant's namespaces and to `platform.dciab.io` kinds. Argo CD tracks resources by annotation, so it never prunes what Crossplane creates, and a health check reports each composite resource's Ready condition.
3. **Composition.** Crossplane creates what the composition lists, in order: objects on INFRA directly, Cluster objects on MGMT through `provider-kubernetes`, and objects in Authentik, OpenBao, Forgejo and NetBox through their providers. Steps that need the new cluster wait for its kubeconfig Secret.
4. **Tenant workloads.** Once the cluster is registered, an Argo CD ApplicationSet cluster generator deploys the baseline addons and the tenant's own applications onto it.
5. **Shared foundations.** Terrakube runs on its own schedule for the platform's stacks, and policy decides which of its applies need approval.

A new tenant adds composite resources, not Terraform stacks or Terrakube workspaces. Drift in what Crossplane owns is corrected continuously; drift in Terraform's stacks still opens a Forgejo issue ([ADR 0006](0006-iac-path.md), decision 7).

### 7. Base virtual machines outside Kubernetes

`VirtualMachine` gives tenants a VM on either platform from the same request, with one composition per platform:

- **Proxmox VE:** an Upjet provider built from the bpg Terraform provider.
- **vSphere:** an Upjet provider built from the vSphere Terraform provider.

A VM reuses what clusters already have: the node images from `images/node-bootc/` as templates, an address from MGMT's in-cluster IPAM pools through an `IPAddressClaim`, a `DNSEndpoint` for its name, and OpenVox enrollment through the ENC for policy and access ([COMPONENTS.md](../COMPONENTS.md)). Deleting the composite resource deletes the VM.

Each platform's provider has its own Proxmox VE token or vCenter role, limited to tenant pools and folders. It never reuses CAPMOX's or CAPV's credentials. Pools, SDN, storage and templates stay with Terraform (decision 5). This replaces the separate design the roadmap's "standalone VMs from each class" item would otherwise need.

### 8. Packaging for an air-gapped site

- **Core:** Crossplane's own Helm chart, pinned in `bundle.lock`.
- **Providers and functions:** OCI packages pinned by digest in `bundle.lock`, carried in the archive with oras ([ADR 0003](0003-archive-images-with-oras.md)) and pulled from the site's registry. Automatic dependency resolution is off, so nothing is fetched that isn't pinned. The `Provider` and `Function` objects are templates in a DCiaB chart, so every component is still deployed through Helm.
- **Who builds what:** Upbound's official packages need a subscription for any version but the latest, so DCiaB doesn't use them. Where no maintained community provider exists (Authentik, Proxmox VE, vSphere, NetBox, Forgejo), DCiaB builds its own with Upjet from the pinned Terraform provider, and signs it like every other image. OpenBao uses a Vault provider built the same way, since OpenBao keeps Vault's API.
- **Credentials:** each provider's `ProviderConfig` reads its credential from OpenBao through External Secrets, with a role that can reach only tenant objects ([ADR 0005](0005-secrets.md)).

### 9. Backup and recovery

Crossplane keeps no state of its own beyond its objects in INFRA's etcd, and every composite resource is in Git. Composed external objects get predictable names (`crossplane.io/external-name`), so a rebuilt INFRA can adopt them instead of creating duplicates.

Restoring INFRA ([ADR 0009](0009-backup-and-dr.md)) installs Crossplane with every composite resource paused. Once each provider has adopted its existing objects and the result matches what is running, the resources are resumed. Nothing is deleted during a restore. The runbook for this is part of the spike in decision 10.

### 10. When it lands

Crossplane is an `r2` candidate, alongside Terrakube and AWX, where tenant self-service already sits ([ROADMAP.md](../ROADMAP.md)). Until then, `r1beta` tenant clusters keep the planned Helm app-of-apps, with values shaped like the `WorkloadCluster` spec so the move is mechanical.

Three spikes come before this ADR is accepted:

1. **Offline install:** Crossplane, its functions and providers installed from the archive with no network, and an INFRA restore that adopts existing objects (decision 9).
2. **`WorkloadCluster` built twice:** once with Crossplane, once with Helm, an ApplicationSet and a hook Job. If the Crossplane version isn't clearly simpler and more robust, keep Helm.
3. **Providers:** Upjet builds of the Authentik, bpg and vSphere Terraform providers, pinned and signed, creating one object each in the lab.

## Alternatives considered

- **No Crossplane: Helm app-of-apps for clusters, Terramate stacks for everything else.** Works, but needs a stack per tenant, and steps that wait for a new cluster become `dciab` code or hook Jobs. Kept for `r1beta` (decision 10).
- **kro.** Lighter, but it composes only Kubernetes resources. Authentik, OpenBao, Forgejo and the hypervisors would stay in Terraform, and the split this ADR removes would come back.
- **Terraform workspaces as Crossplane's default backend.** Reuses modules, but skips the plan, policy and approval gate, and keeps state in two places (decision 5).
- **Crossplane on MGMT.** Its compositions call services on INFRA, so MGMT would run controllers that depend on INFRA, against the tier rule.
- **Crossplane from Day 0, on the bootstrap cluster.** Redfish installs are long runs with waits and reboots that providers model badly, the first steps run before any Kubernetes API exists, and `clusterctl move` would make a composition create a second MGMT (decision 1).
- **Crossplane building INFRA itself, from a `Site` composite resource on MGMT.** A clean-sheet design could do this, with MGMT rebuilding a lost INFRA from the objects it holds. Rejected for now: it puts INFRA's services in MGMT's dependencies, and the Day 1 path is already designed without it. Revisit if the spikes show Crossplane is clearly simpler.

## Consequences

- **What gets simpler:** one tenant contract, validated on apply; per-cluster wiring that would otherwise be `dciab` code, hook Jobs or a stack per cluster; offboarding as one delete; one tenant API at every site, whichever providers the site uses; tenant access as namespace RBAC and an AppProject, with no Terrakube team per tenant.
- **What it costs:** another controller to run and upgrade; DCiaB builds, signs and maintains several Upjet providers; compositions and their functions are code that needs CI; Crossplane has no approval gate of its own, so review happens on the pull request (decision 6).
- **Other ADRs change if this is accepted:** [ADR 0006](0006-iac-path.md) narrows to the platform's shared foundations (decision 5), and tenant Authentik applications move from the IaC path to Crossplane ([ADR 0008](0008-provider-pattern.md), decision 3). Those amendments are written when this ADR is accepted.

## References

- Crossplane v2, what's new (namespaced composite and managed resources, composing any Kubernetes resource): https://docs.crossplane.io/v2.0/whats-new/
- Upgrading to Crossplane v2 (cluster-scoped and namespaced composite resources, claims removed): https://docs.crossplane.io/v2.1/guides/upgrade-to-crossplane-v2/
- Upbound's `provider-opentofu` and the official-provider access policy (subscription for versions published after 2025-03-25): https://marketplace.upbound.io/providers/upbound/provider-opentofu/v0.2.3/docs
- An Upjet port of the Authentik Terraform provider (community): https://github.com/hops-ops/provider-authentik
- `provider-proxmox-bpg`, an Upjet provider for Proxmox VE (community): https://github.com/valkiriaaquatica/provider-proxmox-bpg
- The bpg Terraform provider for Proxmox VE: https://github.com/bpg/terraform-provider-proxmox
- `provider-vspherevm`, an Upjet provider built from the vSphere Terraform provider (community): https://github.com/stuttgart-things/provider-vspherevm
- `crossplane-contrib/provider-terraform-vsphere` (archived 2021-10-13): https://github.com/crossplane-contrib/provider-terraform-vsphere
- kro, the Kube Resource Orchestrator: https://github.com/kubernetes-sigs/kro
