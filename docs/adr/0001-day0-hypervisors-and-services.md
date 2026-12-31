# ADR 0001: Day 0 for bare servers — hypervisors over Redfish, and pivot services on the bootstrap host

- Status: accepted
- Date: 2026-11-20
- Amended by: [ADR 0010](0010-failure-domains.md) (decision 6: time settings move from `spec.bootstrap.ntp` and `network.ntpServers` to `spec.time`; production NTP runs on MGMT); amendment 3 below (Day 0 DHCP); amendment 4 below (the site's own DNS); amendment 5 below (Day 0 services on every site)

## Context

`seed` and `mgmt` assume a working hypervisor platform: a Proxmox VE API for CAPMOX, or vCenter for CAPV. Bare metal exists in DCiaB only as Metal3 workload clusters, and Ironic runs in MGMT. So a site that has servers, power and network, but no hypervisor, has no way to start.

Installing the first hypervisors needs services that such a site may not have either:

- **DNS**, forward and reverse. vCenter's installer expects its name to resolve both ways, hosts are added to vCenter by name, and certificates carry names.
- **NTP**. ESXi, vCenter, certificates, kubeadm and etcd all fail with skewed clocks.
- **HTTP**, to serve installer ISOs and per-host answer files.

These are needed only until the platform's own services (PowerDNS and the rest, deployed by Helm on MGMT and INFRA) exist.

## Decisions

### 1. Two optional steps before `seed`

| Step | Command | Result |
| --- | --- | --- |
| 0 | `dciab validate` | Config, files and checksums valid |
| 1 | `dciab services` | DNS, NTP and HTTP on the bootstrap host |
| 2 | `dciab hypervisors` | Hypervisors installed on the servers and configured for CAPMOX or CAPV |
| 3+ | `seed`, `mgmt`, ... | As before |

Steps 1 and 2 run only when the config has `spec.hypervisors` (so `spec.bootstrap.ntp` requires it too). A site whose hypervisors already exist leaves it out and starts at `seed`.

### 2. Hypervisors are installed over Redfish virtual media

`dciab hypervisors` attaches the installer ISO to each server through its BMC, sets a one-time boot from it, and powers the server on. The installer fetches a per-host answer file (Proxmox VE) or kickstart (ESXi) from the bootstrap host.

- It needs no DHCP or TFTP, can't collide with a site's DHCP, and doesn't need the bootstrap host on the servers' network segment.
- It is the vendor-supported automated install for Proxmox VE (an ISO prepared with `proxmox-auto-install-assistant`); PXE for Proxmox VE is a community workaround.
- The schema already describes BMCs this way for Metal3 hosts, so `spec.hypervisors.hosts` reuses the same `bmc`, `bootMACAddress` and `rootDeviceHints` definitions.

`spec.hypervisors.method` has a single value, `virtualmedia`. PXE is a roadmap item, added only if a site needs it.

### 3. BMCs are reached by routing through `bootstrap.interface`

The bootstrap host keeps one interface. It reaches the BMC networks through that interface's default gateway. Site prerequisites:

- the node network's gateway routes to the BMC networks, and back
- firewalls allow HTTPS from the bootstrap host to each BMC (Redfish), and HTTP from each BMC to the bootstrap host (virtual media fetching the ISO)
- BMCs already have their addresses and credentials

A direct out-of-band interface on the bootstrap host (which would also allow handing BMCs their addresses over DHCP) is a roadmap item, added only if a site needs it.

### 4. Installers are pinned in `bundle.lock`, whether or not the archive ships them

`bundle.lock` defines the versions DCiaB was tested with; it doesn't imply the archive carries the file. Each installer entry says which:

- **Proxmox VE**: pinned by version, URL and sha256; shipped in the archive.
- **ESXi**: pinned by build and sha256, but not shipped, because it can't be redistributed. The site supplies the ISO (`spec.hypervisors.installerFile`) and `validate` checks its sha256 against the pin. A different build is a `bundle.lock` change, tested like any other.

### 5. Day 0 services are small containers, not the production stack

They exist only until the platform's services take over, so they're chosen for simplicity, not to match the Helm-deployed production services:

| Need | Image | Notes |
| --- | --- | --- |
| DNS | CoreDNS (official image) | Forward and reverse zone files (`file` plugin, with SOA and NS) are rendered from one record list, so they can't disagree. (Amended at implementation: first planned as the `hosts` plugin.) `forward` covers `network.upstreamResolvers`; an empty list means no forwarding |
| NTP | chrony, in a DCiaB image (`images/day0-chrony/`) on Rocky Linux 10 minimal | Runs with `-x`: it serves time without setting the host clock, so it needs no `SYS_TIME` capability. One chronyd per DNS service IP, because chrony binds to one IPv4 address only |
| HTTP | Caddy (official image) | Static file server with correct ranged reads, which BMCs use for virtual media; its access log shows each BMC fetching its ISO |

Images are pinned by digest in `bundle.lock` (`day0.images`) and shipped in the archive. `dciab services` renders their configuration from `dciab.yaml` and runs them as one pod with host networking, from a generated Kubernetes-style manifest (`podman kube play --replace`); teardown is `dciab services --down`, which undoes what the step recorded adding (amended at implementation: first planned as `podman kube down`). They run rootful, because they bind ports 53 and 123 on the site network.

### 6. The pivot services answer on the production service addresses

`spec.network.dnsServiceIPs` already reserves two node-network addresses for the DNS service, and those addresses move from the bootstrap host to MGMT when MGMT's DNS takes over.

- `dciab services` adds both addresses to `bootstrap.interface`, and CoreDNS answers only on them.
- Hypervisors, and later vCenter, are configured with those addresses from their first boot, so nothing installed on Day 0 needs reconfiguring after the handoff.
- When the site has no NTP of its own, `spec.bootstrap.ntp` makes the bootstrap host serve NTP on the same addresses, and `network.ntpServers` must list exactly them. With no upstream, `serveLocalClock: true` must be set explicitly, because the whole site then takes its time from the bootstrap host's clock.
- The production platform must therefore also serve NTP on the DNS service addresses after the handoff, whenever `spec.bootstrap.ntp` was used.

HTTP listens on `bootstrap.address`: only installers and BMCs use it, and it goes away with the bootstrap host.

## Consequences

- New optional config: `spec.hypervisors` and `spec.bootstrap.ntp`. `validate` checks them: the hypervisor type matches `platform.type`; host addresses sit in the node network without overlapping anything; MACs and BMCs are unique across hypervisor and Metal3 hosts; Proxmox hosts appear in `platform.proxmox.nodes`; the ESXi ISO matches its pin; NTP servers match the DNS service addresses when the bootstrap host serves NTP.
- `bundle.lock` gains `hypervisors` and `day0` sections; the image digest check covers `day0.images`.
- `dciab services` must handle a bootstrap host that already runs services: ports already in use (Rocky's own `chronyd` holds UDP 123, so the pod binds only to the service addresses), firewalld rules opened for the step and closed at teardown (permanent since amendment 2), and a readiness check that queries DNS (both directions), NTP and ranged HTTP from the network.
- Before a server is installed, the hypervisor step checks or sets over Redfish: UEFI boot mode, Secure Boot per `spec.hypervisors.bootMode`, virtualization extensions, and that a disk matches `rootDeviceHints`.

## Amendment 1 (2026-11-22): answer files inside per-host ISOs; root passwords sealed with age

**Context.** The Proxmox VE automated installer reads its answer file from the ISO, from a labelled partition, or over HTTP. HTTP mode POSTs system information to a URL and relies on DHCP while the installer runs, and Day 0 has no DHCP; Caddy's file server also answers only GET. A partition needs a second virtual medium, which not every BMC can attach alongside a CD.

**Decisions.**
- `dciab hypervisors` builds one ISO per host, `proxmox-auto-install-assistant prepare-iso --fetch-from iso` with that host's answer file inside. It runs the assistant from a pinned container image (`images/pve-assistant`, a Debian package), with no network. Caddy serves `/host-isos/<host>.iso` only to that host's BMC address; the answer files themselves are no longer served.
- Each installed hypervisor's root has a password, because joining a host to a cluster or manager (a Proxmox VE cluster, vCenter, Proxmox Datacenter Manager) and the post-install API setup need it. It is `spec.hypervisors.rootPassword` when the site sets one; otherwise DCiaB generates one per host and encrypts it at once to `spec.bootstrap.recipients`, as `dciab seed` does for the CA key, keeping only its hash in plain form. People log in with the `identity.initialAdmins` SSH keys. This applies only to hosts DCiaB installs: on existing hypervisors DCiaB uses only the API token or vCenter account in the config.
- The keyboard, country and time zone the installer requires are config keys (`spec.hypervisors.installer`), not built-in values.
- DCiaB and CAPMOX use the Proxmox VE API with a dedicated API token with exactly the privileges [PROXMOX.md](../PROXMOX.md) lists; nothing DCiaB runs needs SSH to a hypervisor.

**Consequences.** One base-ISO-sized file per host on the work disk, rebuilt only when that host's answer file or the base ISO changes. A host's ISO (with its root password hash) is readable from its BMC's address over plain HTTP, as ISOs already were; a generated password is 256 bits, so its hash can't be cracked. Post-install (the API token, bridge, storage, cluster join) logs in with the root password: the site's, or the generated one opened with a recipient's age identity.

## Amendment 2 (2026-11-25): the services survive a reboot

**Context.** The four-role review (issue #81) found that nothing on the bootstrap host survived a reboot: the DNS service IPs, the firewalld ports, the services pod and the seed registry, while MGMT still depends on the host for DNS, NTP and images until the handoff (`r1beta`). The decision above opened the ports at runtime only, so that a reboot cleared them.

**Decisions.**
- `dciab services` runs the pod as a Quadlet unit (`dciab-services.kube`), after a systemd unit that adds the DNS service IPs at boot (`dciab-services-addresses.service`). `dciab seed` runs Zot as a Quadlet unit (`dciab-registry.container`).
- Firewalld ports are opened at runtime and permanently; seed opens port 443 too.
- Every unit file and port is recorded before it is created, and `dciab services --down` (or `dciab seed --remove`) stops and removes the units and closes the ports. Each port scope (runtime, permanent) is recorded only when DCiaB opened it, so an operator's own rule is never removed; with firewalld stopped, the permanent rules are removed with `firewall-offline-cmd`. Teardown no longer relies on a reboot.
- The rendered files and both units change together, in the `pod` step: a run stopped earlier leaves the previous config whole, so a reboot or a crash restart brings back one consistent config.
- A host without systemd and Quadlet still works, with a warning that nothing comes back after a reboot.

**Consequences.** The bootstrap kind cluster still doesn't survive a reboot; it is needed only until `dciab mgmt` moves Cluster API to MGMT.

## Amendment 3 (2026-12-03): Day 0 DHCP with Kea

**Context.** Day 0 provides each service a site needs and lacks ([ROADMAP](../ROADMAP.md)). Redfish virtual media needs no DHCP (decision 2), but PXE installs and BMCs that take their addresses over DHCP do. Issue #210 keeps Day 0 DHCP in `r1alpha`.

**Decisions.**
- `spec.dhcp` turns it on; it is off when absent, and needs `spec.hypervisors`, as Day 0 NTP does. `mode: server` hands out addresses from scopes (subnet, range, router, DNS servers, domain, lease time) and fixed addresses by MAC (reservations, each with a name the Day 0 DNS answers). The defaults come from the config: the node network's gateway, the DNS service IPs and `network.domain`.
- The server is Kea, from ISC's own `kea-dhcp4` image, pinned by digest (`day0.images.kea`) and shipped in the archive like CoreDNS and Caddy. Kea, not dnsmasq: ISC publishes the image, so DCiaB builds and publishes nothing (there is no maintained official dnsmasq image, and an image DCiaB built would leave the archive and `dciab media` without it until a follow-up pin); and `r1beta`'s DHCP on MGMT is Kea, so the scopes, reservations and leases carry over to the same engine.
- Kea runs in the services pod with host networking, on the interface that holds `spec.bootstrap.address` (`spec.bootstrap.interface`, or its VLAN interface with a tagged management VLAN), answering from that address. It retries a socket it can't open every 5 seconds (another DHCP server on UDP 67, a NIC that comes up late), and `ready` passes only when Kea holds UDP 67. It reads the node network directly through a raw socket (`NET_RAW`); other subnets need a DHCP relay on the site's router. UDP 67 is opened and recorded like the other ports, so `--down` closes it. Leases persist in the state folder.
- `validate` refuses a range or reservation that clashes with any address the config uses, overlapping scopes, and reservations that share a MAC, name or address.
- **Proxy mode** means proxy DHCP as PXE defines it: the site's DHCP keeps handing out addresses, and DCiaB answers only PXE clients, with boot options (a boot server and a boot file per client architecture). Kea has no proxy mode; dnsmasq does. It is only useful with something to boot, so it comes with PXE as an install method: `mode: proxy` is in the schema, and `validate` refuses it until then (#402).

**Consequences.** One more image in the archive (about 15 MB compressed). The pivot to Kea on MGMT, or to the site's DHCP, is `r1beta` work. A site whose BMCs sit on their own network gets DHCP there only through a relay, until the bootstrap host has a direct out-of-band interface.

## Amendment 4 (2026-12-14): the site's own DNS

**Context.** Decision 6 made DCiaB's DNS the only resolver every node and hypervisor uses on Day 0, whatever the site has. A site whose DNS, NTP, DHCP, IPAM and identity already work (the WAN up on arrival) still had to take DCiaB's DNS and pivot out of it later, against the roadmap's rule that each Day 0 service is used only when the site lacks its own.

**Decisions.**
- `spec.dns.servedBy` is `dciab` (the default, and decision 6 unchanged) or `site`, the same shape as `spec.time`. With `site`, `spec.dns.servers` lists the site's resolvers, and DCiaB serves no DNS: `network.upstreamResolvers` and `network.isolated` are refused, and `network.dnsServiceIPs` is needed only while DCiaB serves NTP, as its addresses.
- One list says where every DNS client points: the site's servers, or the DNS service addresses. Nodes, hypervisors and DHCP scopes get it; the bootstrap host itself resolves through the site's servers, or through `network.upstreamResolvers` as before.
- DCiaB still needs a few names. They are the records its own DNS would serve, from the same list, without `dns1` and `dns2`: `bootstrap` and `registry` (the seed registry), `ipam` with Day 0 NetBox, each hypervisor host and DHCP reservation, with PTRs for node-network addresses, as its DNS would have them. The site's DNS team adds them. DCiaB doesn't write to the site's DNS on Day 0.
- **No new command.** One check of the records, on every site server: a missing or wrong A record fails it, a missing PTR is only reported. `validate --live` runs it and prints the records as zone-file lines to hand to the DNS team; `dciab services --print` and `dciab up --print` print them in advance. The first step that needs the names runs it too, and stops until the records exist, so a rerun of `dciab up` carries on: `services`' ready step on a site with `spec.hypervisors` (before the hypervisors and templates use their names), `seed` otherwise (before the registry and kind). `seed` then removes a DNS-only pod an earlier run started, unless MGMT exists already (its nodes still resolve through it until the move below), and refuses the site's servers while they are that pod's own addresses.
- A site with hypervisors installed by DCiaB still runs the services pod for HTTP, and NTP and DHCP where it needs them, without CoreDNS. A site whose hypervisors exist and which serves its own DNS runs no Day 0 service at all: only the seed registry and kind.
- **Moving between the two** stays a config change and a rerun, built with the rest of the pivot in `r1beta`: set `servedBy: site`, add the records, rerun; Cluster API replaces the nodes with the new resolvers. Hypervisors DCiaB installed keep the DNS service addresses until then, so the simplest move needs no change on any host: the site's DNS takes over those two addresses (with `time.servedBy: site`; while DCiaB serves NTP there, they stay its). Keeping DCiaB's DNS while the rest of the site resolves its names needs no change in DCiaB today: the site's DNS forwards `network.domain` to the DNS service addresses.

**Consequences.** `spec.dns` is optional, so existing configs keep DCiaB's DNS. With `servedBy: site` there is no Day 1 DNS handoff; platform names (`auth`, `ironic`, the site registry's move) go into the site's DNS by hand until DCiaB can update it with RFC 2136 (TSIG-signed updates, BIND, Infoblox and PowerDNS; written up for `r1beta`, not built).

## Amendment 5 (2026-12-30): Day 0 services on every site

**Context.** The Day 0 services were tied to installing the hypervisors: only a bare site could have DCiaB's NTP, DHCP or NetBox, and a site whose hypervisors exist could choose only DNS. But hypervisors that exist make the site's NTP, DNS and DHCP likely, not certain, and its IPAM less likely still. A site may also have ESXi hosts with no vCenter yet, and building vCenter needs DNS and NTP first.

**Decisions.**
- Every Day 0 service (NTP, DNS, DHCP, IPAM) is a choice of its own on every site: the site's, or DCiaB's on the bootstrap host. Whether DCiaB installs the hypervisors decides only whether it installs them (and serves HTTP for the installers), not which services it may run. Each pivots on Day 1 as before.
- The manager DCiaB needs is vCenter for ESXi, and any node's API for Proxmox VE, clustered or not, as DCiaB's own installs leave them. Joining Proxmox Datacenter Manager stays a Day 1 step ([ROADMAP.md](../ROADMAP.md)). ESXi hosts with no vCenter are out of scope for now: the site builds vCenter, with its own core services or DCiaB's, then plans as a site whose hypervisors exist.

**Supersedes:** decision 1's "steps 1 and 2 run only when the config has `spec.hypervisors`" (step 2 still does; step 1, the services, runs whenever DCiaB serves NTP, DHCP or IPAM), amendment 3's "`spec.dhcp` needs `spec.hypervisors`", amendment 4's "a site whose hypervisors exist and which serves its own DNS runs no Day 0 service at all" (true only when NTP, DHCP and IPAM are the site's too), and [ADR 0012](0012-day0-ipam-netbox.md)'s NetBox for bare sites only. Amendment 4's check of the site's records then runs in `services`' ready step on any site that runs `services`.

**Consequences.** `validate` stops refusing `time.servedBy: dciab`, `spec.dhcp` and `spec.ipam` without `spec.hypervisors`; the services pod runs whatever the config gives DCiaB, and `dciab up` runs `services` whenever DCiaB serves more than DNS (#474). The planning flow asks about hypervisors first, then the four services on every path ([PLAN.md](../PLAN.md)).

## Not decided here (roadmap)

- **vCenter deployment** on the first ESXi host, and creating its datacenter, cluster and networks. Until then, ESXi sites need an existing vCenter.
- **Proxmox VE clustering** and shared storage across the installed hosts.
- **PXE** as a second install method, for servers without licensed virtual media.
- **Day 0 DHCP** on the bootstrap host: decided in amendment 3. Proxy DHCP waits for PXE (#402).
- **A direct out-of-band interface** on the bootstrap host, which serves BMC networks DHCP without a relay.
- **Joining hypervisors to a manager** (Proxmox Datacenter Manager, vCenter): Day 1, `r1beta` ([ROADMAP](../ROADMAP.md)).
- **Separate NTP service addresses**, if sharing the DNS service addresses proves limiting.
