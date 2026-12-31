# Plan a site

What to decide and gather before the first step runs. The config (`dciab.yaml`) is the only input, and nothing site-specific has a default, so most of planning is answering a few questions in order and collecting the values they lead to. Every key is in [CONFIG.md](CONFIG.md); what is built today is in [ROADMAP.md](ROADMAP.md).

![Planning a site: do hypervisors exist? Yes: Proxmox VE or vSphere with its token or account and template, and the site's core services (DNS still a choice). No: the core services first (NTP, DNS, DHCP, IPAM, each the site's or DCiaB's), then the hypervisor to install. Then the bootstrap host, the network and addresses, the platform choices, recipients, secrets and ISOs, and validate --live, media and up](diagrams/plan-a-site.png)

## 1. Do hypervisors exist?

The first question decides almost everything after it. A site whose hypervisors already run has, as a rule, working NTP and DNS too, and needs no DHCP or IPAM from DCiaB. A site of bare servers may have none of them, so its core services are decided before the hypervisors that depend on them.

| The site has | Start from | Then | DCiaB's steps |
| --- | --- | --- | --- |
| Proxmox VE already installed | [examples/proxmox.yaml](../examples/proxmox.yaml) | [§2](#2-existing-hypervisors) | `validate`, `media`, `templates` (unless the node template is there), `seed`, `mgmt` |
| vSphere (vCenter) already installed | [examples/vsphere.yaml](../examples/vsphere.yaml) | [§2](#2-existing-hypervisors) | `validate`, `media`, `seed`, `mgmt` |
| vSphere for the platform, plus bare-metal workload clusters | [examples/metal3-cluster.yaml](../examples/metal3-cluster.yaml) | [§2](#2-existing-hypervisors) | as for vSphere; Metal3's status is in [ROADMAP.md](ROADMAP.md) |
| Bare servers | [examples/proxmox-bare.yaml](../examples/proxmox-bare.yaml) | [§3](#3-bare-servers-the-core-services), then [§4](#4-bare-servers-the-hypervisor-to-install) | `validate`, `media`, `services`, `hypervisors`, `templates`, `seed`, `mgmt` |

Each example's header says what it shows and its limits. Read the one you start from in full: every value in it is an example to replace. With either branch you run `validate --live` and `media` yourself, then `dciab up` runs the rest of the last column, in order ([QUICKSTART.md](QUICKSTART.md)).

## 2. Existing hypervisors

The site's core services are assumed to work. `spec.dhcp` and `spec.ipam` stay out: `dciab validate` refuses them without `spec.hypervisors`, since nothing here is installed.

- **NTP:** the site's (`spec.time.servedBy: site` and its `servers`). For now DCiaB serves time only on sites where it installs the hypervisors.
- **DNS, the one choice left:** the site's (`spec.dns.servedBy: site` and its `servers`), whose DNS team adds the few records DCiaB needs (`dciab up --print` lists them); or DCiaB's, a DNS-only service on the bootstrap host, on two free addresses (`network.dnsServiceIPs`) with the site's resolvers upstream (`network.upstreamResolvers`, or `[]` with `network.isolated: true` when there are none: nodes then resolve only `network.domain`).
- **Proxmox VE:** an API token with exactly the privileges in [PROXMOX.md](PROXMOX.md), and the node template (`templateID` on `templateNode`): `dciab templates` publishes it from the archive with a second token of its own (`platform.proxmox.templateImport`, [TEMPLATES.md](TEMPLATES.md)), or the site publishes it by hand.
- **vSphere:** a vCenter account, and the datacenter, cluster, datastore, network, folder, resource pool and template the config names.

Then [the bootstrap host](#5-the-bootstrap-host).

## 3. Bare servers: the core services

Each core service is the site's when it has one DCiaB's nodes can use, and DCiaB's on the bootstrap host otherwise. Decide them before the hypervisors: each host's install points it at the NTP and DNS chosen here. Until `dciab hypervisors` runs, changing one is a config change and a rerun; after that, a DNS change waits for the Day 1 move to production services ([ROADMAP.md](ROADMAP.md)).

| Service | Ask | The site's | DCiaB's |
| --- | --- | --- | --- |
| NTP | Can the node network reach the site's NTP servers? | `spec.time.servedBy: site`, `servers` | `servedBy: dciab` on the DNS service IPs, syncing from `time.upstream`, or from the bootstrap host's own clock (`serveLocalClock`) on an isolated site |
| DNS | Will the site's DNS team add DCiaB's records? | `spec.dns.servedBy: site`, `servers`; `dciab up --print` lists the records | `spec.dns` left out (the default): CoreDNS on `network.dnsServiceIPs`, forwarding to `network.upstreamResolvers`, or `network.isolated: true` with none |
| DHCP | Does anything on these networks need leases? The hypervisor installs don't: they boot over Redfish virtual media | Leave `spec.dhcp` out | `spec.dhcp`: Kea on the bootstrap host, for the scopes and reservations it lists |
| IPAM | Does the site keep its own IPAM? | Leave `spec.ipam` out, and record the config's addresses there | `spec.ipam: {provider: netbox, netbox: {mode: dciab}}`: NetBox on the bootstrap host, filled from the config as a record ([ADR 0012](adr/0012-day0-ipam-netbox.md)). Clusters take their addresses from the config's ranges either way |

`network.dnsServiceIPs`, two free addresses on the node network, are needed while DCiaB serves DNS or NTP. On an isolated site that serves its own clock, every certificate DCiaB issues carries the bootstrap host's time, so set that clock first. [SERVICES.md](SERVICES.md) says how DCiaB runs each one.

## 4. Bare servers: the hypervisor to install

**Proxmox VE** (`spec.hypervisors`, [HYPERVISORS.md](HYPERVISORS.md)):
- a route from the node network's gateway to the BMC networks and back, with HTTPS allowed from the bootstrap host to each BMC and HTTP from each BMC to the bootstrap host;
- BMCs with their addresses and credentials already set, and licensed for virtual media (iDRAC Enterprise, iLO Advanced and the like);
- each server's boot MAC and a way to pick its install disk (`rootDeviceHints`: a serial number or WWN is best);
- whether the hosts reach the node network on an access port or a trunk (`spec.hypervisors.managementVLAN`: `untagged` or `tagged`);
- the CAPMOX token and the API certificate's fingerprint, which don't exist until the hosts are installed. The config needs neither: `platform.proxmox.url` names a host `spec.hypervisors` installs, `tokenSecret` names the file `dciab hypervisors` writes the token to, and `tlsFingerprint` is left out ([VALIDATE.md](VALIDATE.md#before-the-hypervisors-are-installed)). `dciab templates` then publishes the node template on `templateNode` from the archive ([TEMPLATES.md](TEMPLATES.md)).

**ESXi** (its status is in [ROADMAP.md](ROADMAP.md)): it needs the installer ISO of the build in `bundle.lock` (DCiaB can't ship it), and for now an existing vCenter.

## 5. The bootstrap host

Everything from `dciab media` on runs on the bootstrap host: **Rocky Linux 10 (x86_64)** with a wired NIC on the node network. It runs DCiaB's Day 0 services, the seed registry and the bootstrap cluster, and stays up until Day 1 moves them off it ([MGMT.md](MGMT.md#what-mgmt-needs-from-infra-nothing)).

- **Server zero (the default):** one server in the rack, installed from the DCiaB USB with the bootstrap appliance. Set `spec.bootstrap.workDisk.disk` to the disk the appliance installs onto (it wipes that disk). The operator's laptop, on any OS, needs only SSH and a browser. See [ADR 0002](adr/0002-bootstrap-appliance-on-ventoy.md).
- **A Rocky Linux 10 machine you provide,** such as a Linux laptop. It needs podman, kind, helm and kubectl at the `bundle.lock` versions (the appliance has them built in), and `spec.bootstrap.workDisk.path` on a local filesystem.

Whether its NIC reaches the node network on an access port or a trunk is `spec.bootstrap.managementVLAN` (`untagged` or `tagged`). Other operating systems can write the config and run `dciab validate`, but can't be the bootstrap host. Size the work disk for the archive's payload plus container storage and the seed registry; `dciab media` checks the free space before copying ([MEDIA.md](MEDIA.md)).

## 6. The network and addresses

![A bare Proxmox VE site on Day 0: the node network with the bootstrap host, hypervisors and MGMT, the routed BMC networks, and the site's own services](diagrams/site-networks.png)

- switches configured: VLANs, trunks, MTU, gateways, and BGP peers when `loadBalancer.mode: bgp` (DCiaB never changes a switch);
- the node network (`network.nodes`) with free addresses for the bootstrap host (`spec.bootstrap.address`), the DNS service IPs when [§2](#2-existing-hypervisors) or [§3](#3-bare-servers-the-core-services) needs them, each cluster's API VIP and node IP range, and the load balancer pools. `dciab validate` checks that none overlap, and that none is one of the site's DNS servers; `validate --live` checks that the addresses other than the load balancer pools don't already answer.

## 7. Platform choices

- **Failure domains (`spec.failureDomains`):** the hosts, racks or rooms that fail independently, and which hypervisor nodes (or vSphere compute clusters or DRS host groups) each one is. With fewer than three, the site isn't highly available, and the config must say why (`notHighlyAvailable.reason`); `dciab validate` then warns on every run ([ADR 0010](adr/0010-failure-domains.md)).
- **Load balancing:** `network.loadBalancer.mode`: `bgp` (the clusters' `localASN`, and the site routers as `peers`) or `l2`.
- **PKI:** let DCiaB generate a root CA, or give it the site's intermediate CA (`spec.pki`).
- **Identity:** DCiaB's own Authentik, or the site's OIDC issuer with one client per consumer ([IDENTITY.md](IDENTITY.md)).
- **Backup:** a target outside DCiaB's clusters, an S3 bucket or an NFS export, plus an off-site copy or a stated reason for none ([BACKUP.md](BACKUP.md)).
- **Block storage for INFRA** (`spec.storage.block.provider`, no default): usually the hypervisor's own CSI (`proxmox-csi` with a token of its own, [PROXMOX.md](PROXMOX.md); `vsphere-csi`), or Longhorn, the site's array, or an existing StorageClass.

## 8. Recipients and their keys

![Trust and secrets: the release key proves the archive, the recipients open what DCiaB generates, the platform CA, and where each kind of secret lives](diagrams/trust-and-secrets.png)

The keys and passwords DCiaB generates (the platform CA key, hypervisor root passwords, API tokens, the backup key) and every backup are encrypted to the age public keys in `spec.bootstrap.recipients`. At least two are required, so recovery never depends on one person.

```console
$ age-keygen -o alice.agekey      # prints the public key: age1...
$ age-keygen -o bob.agekey
```

- Put the public keys (`age1...`) in `spec.bootstrap.recipients`.
- Keep each identity file with its owner, off the USB stick and off the bootstrap host. Steps that need to open a sealed file (`seed` reissuing the registry certificate, `hypervisors` post-install and `templates` with a generated root password) take one with `--age-identity FILE` for that run; delete the copy (`rm`) once the run is done.
- Losing every identity means losing access to everything sealed to them.

## 9. Secrets

Secrets never go in the config. Each is a reference: `{file: ./secrets/...}` (relative to the config) or `{env: VARIABLE}`. Files must exist, not be empty, and not be readable by others; `dciab validate` checks all three. On the DCiaB USB, keep every referenced file under `secrets/`, because the appliance copies only `dciab.yaml` and `secrets/`.

Steps that run under `sudo` drop environment variables, so `{env: VAR}` references need `sudo --preserve-env=VAR …`. On the appliance, use file references: its boot-time check can't see anyone's environment.

## 10. Installer ISOs

The archive doesn't carry installer ISOs. `bundle.lock` pins the one DCiaB tested for each hypervisor type (version, file name, sha256). Put it on the USB stick's `isos/` folder, or anywhere `dciab media --isos-from DIR` can read; for ESXi, point `spec.hypervisors.installerFile` at it. `dciab media` copies it to the work disk and checks its sha256 ([MEDIA.md](MEDIA.md)).

## 11. Check the plan

```console
$ ./dciab validate dciab.yaml           # on any machine, as you write it
$ ./dciab validate dciab.yaml --live    # on the bootstrap host, before the first step that changes anything
```

On a bare site, `--live` reports the Proxmox API checks as pending until the hypervisors are installed; the other live checks must pass at this point, the site's DNS records among them when it serves DNS ([QUICKSTART.md](QUICKSTART.md)).

[VALIDATE.md](VALIDATE.md) lists every check. Then follow the [quickstart](QUICKSTART.md).
