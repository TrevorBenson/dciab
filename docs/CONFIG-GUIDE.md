# Write the config, section by section

`dciab.yaml` is the only input, so writing it is most of the work. This page walks through it in the order the examples use, and says for each section what it decides, what to have ready, and where its keys are. Every key, with its allowed values, is in the [reference](CONFIG.md); [PLAN.md](PLAN.md) lists what to gather from the site first.

![The design choices, and the config key that holds each](diagrams/design-choices.png)

Start from the example that matches the site ([PLAN.md](PLAN.md#1-choose-a-starting-point-and-an-example)) and replace every value: none is a default. As you go, check it on any machine with `./dciab validate dciab.yaml`: it names the key and the line of each problem.

## The order to fill it in

| # | Section | It decides | Have ready | Keys |
| --- | --- | --- | --- | --- |
| 1 | `metadata`, `spec.bundleVersion`, `spec.kubernetes` | The site's name, and the archive and Kubernetes version this config is written for | The archive's `VERSION`; its `bundle.lock` Kubernetes version | [top level](CONFIG.md#top-level), [kubernetes](CONFIG.md#speckubernetes) |
| 2 | `spec.platform` | Where MGMT and INFRA run: Proxmox VE or vSphere, and how DCiaB reaches it | Proxmox VE: the API URL, the node template's ID and node; a token with [these privileges](PROXMOX.md) (on a bare site, not yet). vSphere: vCenter, its account, datacenter, cluster, datastore, network, folder, pool, template | [platform](CONFIG.md#specplatform) |
| 3 | `spec.bootstrap` | The bootstrap host: its address and NIC, its work disk, and the recipients | Server zero's NIC MAC and its disk's serial (the appliance), or your host's work folder; two or more age public keys ([PLAN.md](PLAN.md#4-recipients-and-their-keys)) | [bootstrap](CONFIG.md#specbootstrap) |
| 4 | `spec.network` | The domain, the node network, the two DNS service IPs, upstream DNS, load balancing, storage networks | The node network's CIDR, gateway and VLAN; free addresses; upstream resolvers (or `isolated: true`); BGP peers for `loadBalancer.mode: bgp` | [network](CONFIG.md#specnetwork) |
| 5 | `spec.time` | Who serves time: the site (`servedBy: site`) or DCiaB on the DNS service IPs (`servedBy: dciab`, bare sites for now) | The site's NTP servers, or the upstreams DCiaB syncs from | [time](CONFIG.md#spectime) |
| 6 | `spec.failureDomains` | What fails independently, and which hypervisor nodes (or vSphere zones) each is | Hosts, racks or rooms; with fewer than three, the reason (`notHighlyAvailable`) | [failure domains](CONFIG.md#specfailuredomains) |
| 7 | `spec.clusters` | MGMT and INFRA (and any workload cluster): API VIP, node IP range, load balancer pool, sizes | One VIP, one node IP range and one pool per cluster, all free on the node network | [clusters](CONFIG.md#specclusters) |
| 8 | `spec.storage` | INFRA's block storage: Longhorn, the site's array, or an existing StorageClass | The array's driver settings and credentials, if it's the site's | [storage](CONFIG.md#specstorage) |
| 9 | `spec.backup` | Where backups go: the site target, and the off-site copy (or why none) | An S3 bucket or NFS export outside DCiaB's clusters, and its credentials | [backup](CONFIG.md#specbackup), [BACKUP.md](BACKUP.md) |
| 10 | `spec.pki` | The platform CA: DCiaB's own root (`generate-root`) or the site's intermediate (`import-intermediate`) | The intermediate's certificate, key and chain, if it's the site's | [pki](CONFIG.md#specpki) |
| 11 | `spec.identity` | Who administers the platform, and its identity provider (Authentik or the site's OIDC) | The admin group, the first admins with their SSH keys; the site issuer for `external` | [identity](CONFIG.md#specidentity), [IDENTITY.md](IDENTITY.md) |
| 12 | `spec.baremetal` | Bare-metal servers for Metal3 (planned): `enabled: false` for now unless you plan them | BMC networks, hosts, images | [baremetal](CONFIG.md#specbaremetal) |
| 13 | `spec.hypervisors` | Bare sites only: the servers DCiaB installs Proxmox VE on through their BMCs | Each server's BMC address and credentials, boot MAC, install disk (`rootDeviceHints`: a serial or WWN); the pinned installer ISO ([PLAN.md](PLAN.md#6-installer-isos)) | [hypervisors](CONFIG.md#spechypervisors), [HYPERVISORS.md](HYPERVISORS.md) |
| 14 | `spec.dhcp` | Bare sites, optional: DCiaB's DHCP for the node network and relayed scopes | Scopes and reservations; DCiaB must be the only DHCP server on them | [dhcp](CONFIG.md#specdhcp) |
| 15 | `spec.ipam` | Optional: the config's ranges (`in-cluster`, the default) or NetBox | NetBox's URL and token, if the site has one | [ipam](CONFIG.md#specipam) |

## Addresses: one picture

Every address in sections 3, 4 and 7 sits on the node network, and none may overlap; `validate` checks that, and `validate --live` that none already answers (except the load balancer pools).

![A bare Proxmox VE site's networks and the addresses the config gives them](diagrams/site-networks.png)

## Secrets

Secrets never go in the config: each is `{file: ./secrets/...}` or `{env: VARIABLE}`, and on the DCiaB USB every file goes under `secrets/` ([PLAN.md](PLAN.md#5-secrets)). On a bare site, two values can't exist yet and are left out: the CAPMOX token's file (`dciab hypervisors` writes it) and `tlsFingerprint` (it pins the certificate it sees first). `validate` reports them as pending, not as errors.

## Changing it later

The config stays the input after Day 0. Moving a Day 0 service to the site's own (time, DHCP, IPAM) is a change here and a rerun of the step that owns it, never a new command; `validate` checks every change before a step uses it.
