# `dciab services`: Day 0 DNS, NTP, HTTP, DHCP and IPAM on the bootstrap host

Runs the pivot services decided in [ADR 0001](adr/0001-day0-hypervisors-and-services.md) as one podman pod with host networking:

- **DNS (CoreDNS)** on `network.dnsServiceIPs`: authoritative for `network.domain` and the node network's reverse zones. Its records: `dns1` and `dns2` (the DNS service IPs), `bootstrap` and `registry` (`spec.bootstrap.address`), and every hypervisor host. Other names go to `network.upstreamResolvers` ([below](#forwarding-only-for-the-site)); with an empty list nothing is forwarded and those names are refused.
- **NTP (chrony)**, only with `spec.time.servedBy: dciab`: one server per DNS service IP, syncing from `time.upstream`, or serving the local clock when `serveLocalClock` is true (an isolated site). It never sets the host clock. Its image is built from `images/day0-chrony` when the archive is built, pinned in `bundle.lock` (`day0.images.chrony`) and shipped in the archive; nothing is built at the site.
- **HTTP (Caddy)** on `spec.bootstrap.address:80`: the installer ISOs under `/isos/` (from `--isos`), and each hypervisor's own ISO under `/host-isos/`, served to that host's BMC address only ([HYPERVISORS.md](HYPERVISORS.md)).
- **DHCP (Kea)**, only with `spec.dhcp`: addresses for the node network and any relayed scope, from `spec.bootstrap.address` ([below](#dhcp)).

With `spec.ipam` (`provider: netbox`), NetBox runs in a second pod beside it, filled from the config ([below](#ipam)).

A site whose servers exist (no `spec.hypervisors`) gets no HTTP for installers, and otherwise the same services ([ADR 0001](adr/0001-day0-hypervisors-and-services.md), amendment 5). When DCiaB serves only DNS there, it is CoreDNS alone (DNS-only), which `dciab seed` runs in its `dns` step.

**The site's own DNS** (`spec.dns.servedBy: site`, [ADR 0001](adr/0001-day0-hypervisors-and-services.md#amendment-4-2026-12-14-the-sites-own-dns)): no CoreDNS. Nodes, hypervisors and DHCP clients use `spec.dns.servers`, which must hold DCiaB's few records: `bootstrap`, `registry`, `ipam` with Day 0 NetBox, and each hypervisor host and DHCP reservation. `dciab services --print` (and `dciab up --print`) prints them as zone-file lines for the site's DNS team; `validate --live`, the `ready` step on a bare site, and `dciab seed` check them (a missing A record fails, a missing PTR is only reported). A bare site still runs the pod for HTTP, and NTP and DHCP where it needs them; a site whose servers exist and whose NTP, DHCP and IPAM are the site's too runs no Day 0 service at all.

> [!IMPORTANT]
> With DCiaB's DNS, the DNS service IPs are the cluster nodes' only resolvers. With an empty `network.upstreamResolvers`, nodes resolve only `network.domain`: anything they fetch by another name (an image the seed registry doesn't hold, an NTP pool, a package mirror) fails, and `kubeadm init` can stall waiting for images. Set `network.isolated: true` when that is intended; otherwise `dciab validate` warns.

```console
$ sudo ./dciab services dciab.yaml --state <state> --isos <work>/isos --print   # the plan and every rendered file; changes nothing
$ sudo ./dciab services dciab.yaml --state <state> --isos <work>/isos
$ sudo ./dciab services dciab.yaml --down --state <state>                       # take it all away
```

It runs as root. Steps: `preflight`, `render`, `address`, `firewall`, `images`, `pod`, `ready`, and `ipam` with NetBox. Each is safe to rerun, and a run with an unchanged config changes nothing. `ready` checks, from the network's side, DNS both ways and `registry.<domain>`, NTP and HTTP. With `spec.dhcp` it also checks that Kea holds UDP 67 on `spec.bootstrap.address` and still does a few seconds later. `ipam` waits for NetBox, then fills it.

The services go on the bootstrap interface: `spec.bootstrap.interface`, or with `spec.bootstrap.managementVLAN: tagged` the interface that holds `spec.bootstrap.address` (the VLAN interface, `vlan<network.nodes.vlan>` on the bootstrap appliance). The DNS service IPs are added there, and the firewall ports open in its firewalld zone. With a tagged management VLAN, the preflight stops unless exactly one interface holds the address.

Its options and their defaults: [CLI.md](CLI.md#dciab-services). Use the same `--state` for every step ([STATE.md](STATE.md)). After `dciab media`, pass `--isos <work>/isos`. With the archive's payload, the pinned images are loaded from it and nothing is pulled from the internet. `--down` removes what the services added to the host ([below](#what-it-adds-to-the-host-and-taking-it-away)).

`DCIAB_CHRONY_IMAGE` names a chrony image already in local storage in place of the pinned one, for building and testing DCiaB; the step warns when it is set.

`render` stages the new files under `<state>/services/.staged`; the files the running pod reads, the units, and the removal of what the old config added all change together in `pod`. So a run that stops before `pod` (`--until`, or a failure such as a missing image) leaves the previous config whole: the old addresses, files and units still match each other, and a reboot or a crash restart brings that config back.

## Forwarding only for the site

When `network.upstreamResolvers` lists servers, CoreDNS forwards names outside the site's zones only for queries from the site's own networks, so the DNS service IPs are never an open resolver:

- `network.nodes.cidr` (nodes, hypervisors and the bootstrap host)
- each `network.storage[].cidr`
- each cluster's `podCIDR`
- `127.0.0.0/8`

Queries for other names from anywhere else are refused (CoreDNS `acl`). Forwarded answers aren't cached, because CoreDNS consults its cache before `acl` and would hand a cached answer to anyone. The site's own zones answer anyone who can reach the addresses.

## DHCP

`spec.dhcp` turns on Day 0 DHCP, for a site that needs it and has none: BMCs that get their addresses over DHCP, or other clients on the node network. It gives no boot options, so it doesn't serve PXE installs (#402); Redfish virtual media installs need no DHCP. Leave `spec.dhcp` out when the site runs its own DHCP. It needs `spec.hypervisors`, like the rest of the full services. [ADR 0001, amendment 3](adr/0001-day0-hypervisors-and-services.md#amendment-3-2026-12-03-day-0-dhcp-with-kea) records the design.

```yaml
dhcp:
  mode: server
  scopes:
    - subnet: 10.30.110.0/24              # network.nodes.cidr
      range: 10.30.110.100-10.30.110.149
  reservations:
    - {mac: "b8:ca:3a:02:00:01", name: console01, address: 10.30.110.60}
```

- **The server.** Kea (ISC's `kea-dhcp4` image, `bundle.lock` `day0.images.kea`) runs in the pod. It listens on the interface that holds `spec.bootstrap.address` (the bootstrap interface: `spec.bootstrap.interface`, or its VLAN interface with a tagged management VLAN) and answers from that address. The preflight stops when no interface holds it, and warns when another process holds UDP 67: Kea doesn't start next to another DHCP server on the host, and the `ready` step fails until it does start. The image ships in the archive, and `dciab media` preloads it with the other Day 0 images.
- **Scopes.** Each scope is a subnet and the range Kea hands out in it. The node network (`network.nodes.cidr`) is served directly. Any other subnet needs a DHCP relay on the site's router that forwards to `spec.bootstrap.address`, and its own `router`. Clients get the scope's `router` (default: `network.nodes.gateway`), `dnsServers` (default: the DNS service IPs) and `domain` (default: `network.domain`). A lease lasts `leaseTime` seconds (default: 3600).
- **Reservations.** A reservation gives one MAC a fixed address and a name. Kea hands the client its name, and the Day 0 DNS answers `<name>.<network.domain>` (and the reverse name, inside the node network); with the site's DNS, the site holds that record.
- **Leases** are kept in `<state>/services/kea-leases`, so a restart or a reboot hands each client the address it had. `--down` leaves them there.
- **The firewall.** The `firewall` step opens UDP 67, for relayed requests. Kea reads the node network's broadcasts through a raw socket, so it needs `NET_RAW` in its container.
- **One DHCP server per network.** DCiaB is authoritative on its scopes: it tells a client asking for an address from elsewhere to start over. Make sure no other DHCP server answers on those networks.

`dciab validate` refuses a scope or reservation that clashes with the config:

- a range outside its subnet, or holding an address another field uses (the gateway, the bootstrap and DNS service addresses, hypervisor hosts, cluster VIPs, node ranges and pools);
- scope subnets that overlap each other, part of the node network, or a pod, service, storage or Metal3 network;
- a reservation outside every scope's subnet, inside a range, on an address another field uses, or with a MAC, name or address another reservation has. A hypervisor host's own address is allowed, with that host's `bootMACAddress`.

`mode: proxy` is in the schema but not built: there, the site's DHCP keeps handing out addresses and DCiaB would answer only PXE clients, with boot options. `validate` refuses it until PXE exists (#402). In `r1beta` the scopes and reservations move to Kea on MGMT, or to the site's DHCP ([ROADMAP.md](ROADMAP.md)).

## IPAM

`spec.ipam` with `provider: netbox` and `netbox.mode: dciab` gives a site that has no IPAM of its own a NetBox on the bootstrap host. Leave `spec.ipam` out when the site has one. It needs `spec.hypervisors`, like the rest of the full services. Day 1 moves NetBox to INFRA (`r1beta`). [ADR 0012](adr/0012-day0-ipam-netbox.md) records the design.

```yaml
ipam:
  provider: netbox
  netbox:
    mode: dciab
    port: 8000                                  # optional, the default
    adminUser: admin                            # optional, the default
    adminPassword: {file: ./secrets/ipam/admin}  # optional: generated when unset
```

- **The pod.** NetBox, its background worker, PostgreSQL and Valkey run as their own pod, `dciab-ipam`, from the unit `dciab-ipam.kube`. The images are pinned in `bundle.lock` (`day0.images.netbox`, `postgres`, `valkey`), ship in the archive, and `dciab media` preloads them. The pod restarts only when its own files change: a DNS or DHCP change doesn't restart NetBox.
- **Where it answers.** `http://<spec.bootstrap.address>:<port>`, and only there. The Day 0 DNS, or the site's, names it `ipam.<network.domain>`. The `firewall` step opens the port. PostgreSQL and Valkey listen only on sockets inside the state folder.
- **No internet.** NetBox's census report, release check, Copilot and plugins are off.
- **Logging in.** The superuser is `adminUser` (default `admin`), with `adminPassword`, or a generated password in `<state>/services/ipam-secrets/superuser_password` (root's file). NetBox creates the superuser, with its name and password, on its first start only: a later change to `adminUser` or `adminPassword` changes nothing in NetBox. Rename the user or change its password in NetBox instead.
- **The first start** creates the database and runs every migration, which takes a few minutes. The `ipam` step waits up to `DCIAB_IPAM_TIMEOUT` seconds (default 900). Later starts take seconds.
- **Data.** PostgreSQL's database and NetBox's media are in `<state>/services/ipam-data`, its secrets in `<state>/services/ipam-secrets`. They survive restarts, reboots and `--down`. To start NetBox afresh, run `--down`, then remove both folders.

### What goes into NetBox

The `ipam` step fills NetBox from the config through its API, and tags every object `dciab`:

| NetBox | From the config |
| --- | --- |
| Site | `metadata.name` |
| VLANs | `network.nodes.vlan`, each storage network's `vlan` |
| Prefixes | the node network, the storage networks, each cluster's `podCIDR` and `serviceCIDR`, each DHCP scope's subnet |
| IP ranges | each cluster's `nodeIPRange` and `lbPool`, each DHCP range |
| IP addresses | the node gateway, the bootstrap address, the DNS service IPs, each cluster's `apiVIP`, the hypervisor hosts and their BMCs (given by IP), the DHCP reservations, with their DNS names |

The config stays the source of truth at Day 0:

- A `dciab`-tagged object that differs from the config is updated, so edit the config, not those objects.
- A `dciab`-tagged object the config no longer has is deleted. If NetBox refuses (another object still uses it), the step says so and fails, and the next run tries again.
- An object without the tag is someone else's: it is never changed or deleted. When it sits where the config puts one (the same address or prefix), the step says so and leaves it.
- A rerun with the same config changes nothing and says `NetBox unchanged`.

Add your own objects freely, without the tag. No other step reads NetBox at Day 0: Cluster API's address pools still come from the config.

## What it adds to the host, and taking it away

Every change to the host is listed in `<state>/services/created` before it is made: the DNS service IPs on the bootstrap interface, the firewalld ports in that interface's zone, the pods, and the units that bring them back after a reboot. NetBox's data and Kea's leases are state, not changes: `--down` keeps them. A port is listed per scope (runtime, permanent), and only for the scope DCiaB opened: a rule the operator already had, at runtime or permanently, is never listed and never removed. (Records from earlier releases list ports without a scope; those were opened at runtime only, and are closed at runtime only.)

- **A changed config** (another DNS service IP, another interface or zone, or a site that no longer needs HTTP or NTP), or a bootstrap interface that moved (a site that changed to a tagged management VLAN, or one run by an earlier release that put a tagged site's DNS service IPs and ports on `spec.bootstrap.interface`): the next run adds what the new config wants and, in the `pod` step, removes the listed addresses and ports it doesn't. Each pod is replaced when anything it renders changes. A config that drops NetBox stops and removes its pod and unit, and keeps its data. Removing an address can take others in its subnet with it (the kernel drops secondary addresses with their primary), so the run puts back any listed address the config still wants.
- **firewalld not running:** the run can't tell which zone the interface is in, so it leaves every listed port alone, at runtime and permanently, and says so. Run it again with firewalld running to update the ports.
- **`--down`** removes exactly what the list holds, whatever the config says now, and nothing else. It doesn't need a valid config, but it finds the list through the state folder: pass the same `--state` (or the same config location) as the runs that added it. If the list is empty while `dciab-services.kube` is installed, `--down` says which state folder the unit runs from and fails, instead of reporting success. With firewalld stopped, the permanent rules are removed with `firewall-offline-cmd` (runtime rules ended with firewalld); without that tool they stay listed. A change is dropped from the list only once it is known to be gone: when its state can't be read (a missing tool, a podman or firewalld error) or a unit won't stop, it stays listed and `--down` fails; while a unit won't stop, the pod, addresses and ports it would bring back are left alone too. Removing a DNS service IP puts back any other address on the interface that the kernel removed with it (the operator's included, with its lifetime, scope and label); those addresses are listed (`restore` lines) before the removal, so a run that stops or fails halfway still puts them back next time. A rerun after a complete teardown changes nothing; anything it couldn't remove stays listed, so the next `--down` tries again. Restore lines carry the boot they were written in. One from an earlier boot, or without a readable boot ID, is dropped, not replayed: the address may belong to someone else by then, or was removed on purpose. If that address isn't on the interface, the run prints the `ip addr add` command that puts it back by hand (without its old lifetimes); run it only if the address belongs there, and for a DHCP address renew the lease instead. A restore line for an address the run is removing isn't replayed either: it stays listed until that removal succeeds, then is dropped. A listed address whose interface no longer exists, or a port in a firewalld zone that no longer exists, counts as gone.
- **`--down --forget '<line>'`** drops one line from the list without touching the host, for a change you know is gone but `--down` can't confirm (say, a podman or firewalld error that won't clear). The line must match the list exactly; with no match it prints what the list holds. Forgetting an `address` line also drops the `restore` lines for that address, so a later run can't put it back with nothing listing it. Root only; `dciab seed --remove` reads the same list (`<state>/services/created`), so this also unblocks it.
- **One state folder at a time.** `dciab services` refuses to install its units over a `dciab-services.kube` that runs from another state folder, and `dciab seed` refuses a `dciab-registry.container` that serves another state folder's registry: that folder's `--down` or `--remove` would otherwise remove this one's. The units only assert DNS service IPs that `dciab services` added itself; a service IP that is already the operator's address is left to the operator.
- **`dciab seed --remove`** does the same for the DNS-only services seed ran. It and `dciab services` take the same lock (`/run/dciab-services.lock`), so they never rewrite the list at the same time.

## After a reboot

On a host with systemd and Podman's Quadlet generator (the bootstrap appliance, and any Rocky Linux 10 host), the pod and its addresses come back on their own:

- `dciab-services-addresses.service` adds `network.dnsServiceIPs` to the bootstrap interface at boot (`/etc/systemd/system`).
- `dciab-services.kube` (Quadlet, in `/etc/containers/systemd`) runs the pod from `<state>/services/pod.yaml` after the addresses, once the state folder, the ISO folders and container storage are mounted; Quadlet generates `dciab-services.service` from it. Each start of the pod adds the DNS service IPs again.
- Both retry every 5 seconds with no start limit, so an interface that comes up late is picked up. When the addresses change, the units first list the old and the new ones, then the files move, then the units drop the old ones: a crash or power loss in between still leaves units that bring up every address the live config binds.
- With NetBox, `dciab-ipam.kube` runs its pod from `<state>/services/ipam/pod.yaml` once the state folder and container storage are mounted. NetBox waits for `spec.bootstrap.address`: until the host's network brings it up, NetBox exits and the pod starts it again.
- The firewalld ports are opened at runtime and permanently.
- On the bootstrap appliance, all three start after `dciab-bootstrap-setup.service`, which sets up the node network at boot: it leaves an unchanged connection alone, and when the config changed it activates the new one before the DNS service IPs go on, so NetworkManager doesn't drop them.

**If the addresses disappear while the host runs.** NetworkManager drops addresses it didn't configure when it reapplies the interface (`nmcli device reapply`, `nmcli connection up`, a changed connection profile). On the bootstrap appliance that includes `systemctl restart dciab-bootstrap-setup` after a change to the network settings in `dciab.yaml`, which activates the new connection; a reboot applies the change without this, since the services start after the setup. The pod keeps running but stops answering on those addresses. Restart it, which adds them again: `systemctl restart dciab-services.service` (or rerun `dciab services`).

The unit files are listed in `<state>/services/created`, so `--down` stops and removes them, then closes the ports (runtime and permanent). Without systemd and Quadlet, the step warns and runs the pods with `podman kube play`, which doesn't survive a reboot.

The seed registry comes back the same way (`dciab seed`, [SEED.md](SEED.md)). The bootstrap kind cluster doesn't: it is only needed until `dciab mgmt` moves Cluster API to MGMT. See [SEED.md](SEED.md) ("After a reboot") for what to do with it.

## Status

`dciab status` reports the pod (`services`, or `dns` for the DNS-only pod seed runs) and runs the services step's DNS readiness checks on each DNS service IP, from the network's side: `bootstrap.<domain>` forward and reverse, and `registry.<domain>`. No pod is `missing`, even when something else still answers on the addresses.
