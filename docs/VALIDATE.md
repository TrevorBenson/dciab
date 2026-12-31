# `dciab validate`

Checks a site config before anything runs, and changes nothing. Run it on any machine while writing the config, and again on the bootstrap host with `--live` once the config is complete. `dciab services`, `seed` and `cluster-values` (which `mgmt` runs) also refuse a config these checks reject.

```console
$ ./dciab validate dciab.yaml                    # offline: schema and semantic checks
$ ./dciab validate dciab.yaml --live             # also asks the site's services (from the site network)
$ ./dciab validate dciab.yaml --output json      # a machine-readable report
$ ./dciab validate dciab.yaml --state DIR        # the state folder the steps use, when not the default
```

## Requirements and an example

Needs Python 3.12+ (Rocky Linux 10's `python3`) with `jsonschema` and `PyYAML` (on Rocky Linux: `dnf install python3-jsonschema python3-pyyaml`).

```console
$ cp examples/proxmox.yaml dciab.yaml   # edit every value for your site
$ ./dciab validate dciab.yaml
dciab validate: dciab.yaml

ERROR   spec.clusters.infra.nodeIPRange  (line 65)
        found: 10.20.110.30-10.20.110.59, which overlaps spec.network.dnsServiceIPs[0] (10.20.110.53)
        fix:   choose addresses in 10.20.110.0/24 that no other field uses

1 error, 0 warnings. The config is not valid.
```

## Exit codes and output

Exit codes: `0` valid (warnings allowed), `1` not valid, `2` could not run. `--output json` gives the same findings as a machine-readable report.

## The checks

- **Schema** (`schema/dciab.schema.json`): every required field, types, formats, and which blocks go together (for example `bgp` only with `mode: bgp`). Secrets must be `{file: <path>}` or `{env: <VAR>}`; an inline secret is rejected without being printed.
- **YAML traps**: duplicate keys are rejected, and values YAML silently turns into numbers or booleans (unquoted MACs, fingerprints) get a "put the value in quotes" hint.
- **Address plan**: every address and range sits inside its network, and no two overlap; node ranges fit every node plus one spare; pod, service, node, bare-metal and BMC networks don't overlap.
- **References**: workload cluster classes match the platform, bare-metal pools name real networks and images, host selectors match enough hosts, and boot MACs and BMCs are unique.
- **[Failure domains](GLOSSARY.md#placement-and-recovery)** (`spec.failureDomains`, [ADR 0010](adr/0010-failure-domains.md)):
  - Domains are unique and match the platform. A Proxmox domain is one PVE node, named after it, and no node is in two.
  - Clusters, pools and hosts name declared domains.
  - Each pool becomes one MachineDeployment per domain, `<pool>-<domain>`. Those names must be unique and short enough.
  - Fewer than three domains that MGMT and INFRA can use need `notHighlyAvailable.reason`. It is then a warning on every run, saying what losing a domain stops.
  - Warnings also cover a control plane with more nodes than domains, Longhorn `replicaCount` above MGMT's domains, a Proxmox control plane `r1` can't spread, too few bare-metal hosts in a domain, and vSphere cluster modules turned off.
- **Storage networks** (`network.storage`): each cluster's `storageIPRanges` fit their network, don't overlap, and hold every node plus one; vSphere networks name a port group.
- **Upstream DNS** (`network.upstreamResolvers`): an empty list is a warning unless `network.isolated: true` says the site has no DNS of its own; `isolated: true` with resolvers listed is a warning too.
- **Secrets**: referenced files exist, aren't empty, and aren't readable by others; referenced environment variables are set.
- **A bare site's Proxmox VE API** ([below](#before-the-hypervisors-are-installed)): `tlsFingerprint` is required unless `platform.proxmox.url` names a host `spec.hypervisors` installs; the CAPMOX token may be pending. `platform.proxmox.templateImport` (the token `dciab templates` uses) isn't CAPMOX's token.
- **Day 0** (`spec.hypervisors`, `spec.time`, `spec.dhcp`, `spec.ipam`):
  - The hypervisor type matches the platform, and host addresses fit the address plan.
  - MACs and BMCs are unique across all servers.
  - Proxmox hosts are in `platform.proxmox.nodes`. On a fresh install's local storage (`local`, `local-lvm`, `local-zfs`), only the template node may be listed. The hosts aren't clustered, and a clone can't leave that node.
  - The ESXi ISO matches `bundle.lock`.
  - With `time.servedBy: dciab`, `time.servers` (when given) is exactly the DNS service IPs. A site that serves its own clock gets a warning: it has one time source.
  - With `servedBy: site`, `time.servers` are the site's, and none is a DNS service IP.
  - `spec.dhcp` (refused without `spec.hypervisors` until #474), and its proxy mode isn't built yet. Ranges and reservations fit their scopes and clash with no address the config uses or with each other; no range holds a BMC given by IP or a scope's `dnsServers`; scopes overlap nothing ([SERVICES.md](SERVICES.md#dhcp)).
  - `spec.ipam` with `provider: netbox` (refused without `spec.hypervisors` until #474). NetBox's port isn't 22, 53, 80 or 443, and no hypervisor host or DHCP reservation is named `ipam` ([SERVICES.md](SERVICES.md#ipam)).
- **Providers** (`spec.storage`, `spec.identity`): [below](#providers).

## Providers

Each core service names a `provider`, DCiaB's own or the site's ([ADR 0008](adr/0008-provider-pattern.md)). The schema requires the chosen provider's settings block and forbids the others. Identity's checks are in [IDENTITY.md](IDENTITY.md#what-dciab-validate-checks). For block storage (`spec.storage.block`, [CONFIG.md](CONFIG.md#blockstorage)):

- **A provider for INFRA.** `block.provider` is required and has no default; when it's missing, the error names the platform's usual choice (`vsphere-csi` on vSphere, `proxmox-csi` on Proxmox, `longhorn` on bare metal). The old form, `spec.storage.longhorn`, is a warning that prints the new form.
- **Each tier's settings.** Each [tier](GLOSSARY.md#clusters) that gets block storage (INFRA; MGMT and workload clusters only through `overrides.mgmt` and `overrides.workload`) needs the settings block of its provider (optional for `vsphere-csi`), and an override can't carry another provider's settings. Without `overrides.mgmt`, a note says MGMT keeps no volumes.
- **`ceph-csi` and `vendor-csi`.** Accepted by the schema so the config can be written. `validate` errors for MGMT and warns for other tiers. See [ROADMAP.md](ROADMAP.md) for when they install.
- **Platform fit.** `vsphere-csi` only on `vsphere`-class clusters, `proxmox-csi` only on `proxmox`-class clusters. With node-local storage (`proxmoxCSI.shared: false`) on a site with several failure domains, the cluster needs worker nodes ([addons/csi](../addons/csi/README.md#proxmox-csi-plugin)).
- **Tokens.** The Proxmox CSI plugin's token must differ from CAPMOX's.
- **Longhorn.** One replica is a warning (a volume is lost with its node), and so are more replicas than nodes holding Longhorn data. More than one replica on a vSphere datastore, or on Proxmox storage other than `local*`, is a warning: if that storage replicates, every write is replicated twice, so use the array's driver instead. Longhorn on Proxmox VMs is a warning, because it shares the root disk with etcd. On vSphere, the nodes Longhorn runs on need `dataDiskGiB`.
- **Data disks.** `dataDiskGiB` is only for Longhorn: on Proxmox it is an error (CAPMOX can't give a machine a second disk yet), on a tier with another provider or none it is a warning, and it must differ from `diskGiB`, since the node finds the disk by its size.

## Before the hypervisors are installed

On a site that starts from bare servers, `platform.proxmox.url` names a host that `dciab hypervisors` installs and that is one of `platform.proxmox.nodes` (`post` sets up only those). Until it has, two values can't exist: the CAPMOX token, which its `post` creates and writes where `credentials.tokenSecret` points, and the API certificate, which `post` pins on first contact in the host's install record (`<state>/installs/<host>.json`, [HYPERVISORS.md](HYPERVISORS.md#post-install)). While that record doesn't say `post: done`:

- a missing or empty token file (or an unset `{env: …}`) is a **pending** note, not an error;
- `tlsFingerprint` may be left out (a pending note): once `post` has run, the API is trusted by the pin in the install record. A `tlsFingerprint` the config gives must match the certificate;
- `--live` reports the Proxmox API checks (the token, nodes, template, storage, bridge, and the Proxmox CSI token) as pending, and runs every other check.

Once `post` is done, the token file must exist (the error says how to reopen its sealed copy), and `--live` checks the API with it. The install records are read from the state folder the steps use by default ([STATE.md](STATE.md)); give `--state DIR` when the steps use another. The steps that validate the config before they run (`services`, `templates`, `seed`, `cluster-values` and so `mgmt`) pass their own `--state` on.

- **No install record** (validating on a laptop, or before `dciab hypervisors` has run): the values are pending.
- **An install record that can't be read** (not JSON, or the state folder can't be read, for example without root on the appliance): an error, not pending. Run as root, with `--state` naming the steps' state folder, or repair the record.
- **A host `dciab hypervisors` held on signs of an existing install** (SSH or port 8006 answering, a boot entry that may load an OS) gets no install record but a held marker, `<state>/installs/<host>.held`. `post` never sets it up, so the token and `tlsFingerprint` are required, not pending: give them yourself ([PROXMOX.md](PROXMOX.md)), as for any Proxmox VE that ran before DCiaB, or reinstall the host (`--reinstall`). `dciab services` and `dciab hypervisors` still run before then, with a note, since a reinstall needs them; `templates`, `seed` and `cluster-values` refuse, as `validate` does.
- **A host held because nothing shows either way** (no boot options and no `--first-install`, boot options that can't be read, or a legacy boot mode) gets no marker: it stays pending, like one not installed yet. If you set it up some other way, give the token and `tlsFingerprint` yourself, which ends the pending notes.

## Live checks

`./dciab validate dciab.yaml --live` also asks the site's services whether the config fits them. It is off by default so a config can be reviewed offline and in CI; run it from the bootstrap host (or another host on the site network) once the offline checks pass. Each request has a timeout (`--timeout SECONDS`, [CLI.md](CLI.md#dciab-validate)) and the checks run in parallel. Secrets are read from their references, sent only in request headers, and never printed.

- **Hypervisor API.** Proxmox: the API token is accepted (`/api2/json/version`), every node in `platform.proxmox.nodes` exists and is online, `templateID` is a template on `templateNode` (`dciab templates` publishes it), and `storage` and `bridge` exist on every node (with `sdnZone`, `bridge` is an SDN VNet the token holds `SDN.Use` on: [PROXMOX.md](PROXMOX.md#sdn-vnets); pending on a bare site before `dciab hypervisors`, [above](#before-the-hypervisors-are-installed)). A fresh install can report its node as `unknown` for a while; until `templateNode` is online, the template check is skipped, with a note. A template that `dciab templates` made from another node disk than this archive's (`nodeImages.published` in `bundle.lock`) is a warning ([replacing a template](TEMPLATES.md#replacing-a-template)). A template it didn't make gets a note: validate can't tell which disk that one holds. So does a template whose config couldn't be read. The `templateImport` token, when set, is accepted and has exactly the privileges [PROXMOX.md](PROXMOX.md#the-node-templates-token) lists. The Proxmox CSI plugin's token, when set, is checked the same way ([PROXMOX.md](PROXMOX.md#the-proxmox-csi-plugins-token)). vSphere: the user can log in (`/api/session`), and the datacenter, cluster, datastore, network, folder, resource pool and template exist (folder and resource pool are matched by their last path component; a missing template is a warning, since some vCenter versions leave templates out of the VM list).
- **BMCs** (`spec.hypervisors.hosts`, `spec.baremetal.hosts`): Redfish answers, the credentials are accepted, the system in the address exists, and it has virtual media that takes CD/DVD images.
- **NTP**: each `time.servers` entry answers an SNTP query, or each `time.upstream` entry when DCiaB serves NTP itself (`servedBy: dciab`). An offset of more than a second from this host's clock is a warning.
- **Upstream DNS**: each `network.upstreamResolvers` entry answers a recursive query for the config's host names outside `network.domain`; a refusal or silence is an error, a name it can't resolve is a warning. With the site's own DNS (`spec.dns.servedBy: site`), the same is asked of each `spec.dns.servers` entry.
- **The site's records** (`spec.dns.servedBy: site`): each `spec.dns.servers` entry holds every name DCiaB needs ([SERVICES.md](SERVICES.md)). A missing or wrong address is an error, a missing PTR a warning; either way a note lists all of them as zone-file lines for the site's DNS team.
- **Unused addresses**: the bootstrap address, the DNS service IPs, and every VM cluster's API VIP and node IP range must not answer on the node network. Addresses already on this host are skipped. Uses `arping -D` (iputils) when present, otherwise `ping` (weaker: a host that drops ICMP looks unused), and says which. Probed on `bootstrap.interface`, or with `bootstrap.managementVLAN: tagged` on the interface that holds `bootstrap.address` (before the address is there, `vlan<network.nodes.vlan>`, as the bootstrap appliance names it). Skipped, with a note, when `bootstrap.interface` isn't on this host. Load balancer pools are not probed. Run it before `dciab seed`: once clusters exist their addresses answer.

Every TLS connection is verified: against the pinned fingerprint (`tlsFingerprint`, `thumbprint`, or the Proxmox API certificate an install record pins) before any credential is sent, against `caBundle` for BMCs that use one, or against the system CAs.

`--live` sends the referenced credentials to the endpoints the config names, as the later steps do, so run it only on a config you trust.
