# ADR 0012: Day 0 IPAM — NetBox on the bootstrap host

- Status: accepted
- Amended by: [ADR 0001](0001-day0-hypervisors-and-services.md) amendment 5 (Day 0 services, NetBox among them, on every site)
- Date: 2026-12-05

## Context

Day 0 provides each service a site needs and lacks ([ROADMAP](../ROADMAP.md)). A site without an IPAM of its own has nowhere to look up its networks and addresses except `dciab.yaml`. The `r1alpha` tag doesn't ship without one (#429).

[ADR 0008](0008-provider-pattern.md) (decision 7) already names the shape: `spec.ipam` with the providers `in-cluster` (the default: Cluster API's in-cluster IPAM pools on MGMT, from the config's ranges) and `netbox` (DCiaB's NetBox or the site's). Day 0 always uses the config's ranges. ADR 0008 places DCiaB's NetBox on INFRA, which doesn't exist at Day 0.

## Decisions

### 1. NetBox, from Day 0

`spec.ipam.provider: netbox` with `netbox.mode: dciab` turns it on. It is off when absent, and needs `spec.hypervisors`, as Day 0 DHCP and NTP do: it runs beside the full services pod, which runs only for sites that start from bare servers. A site with an IPAM of its own leaves it out. A site's own NetBox (`mode: site`) comes in `r2` (decision 5).

NetBox, because ADR 0008 and [COMPONENTS.md](../COMPONENTS.md) already chose it for INFRA. Day 0 then holds the same data, in the same tool, that the platform keeps later. It has a REST API for every object, an official container image and an official Helm chart.

### 2. A second pod on the bootstrap host, run by Quadlet

`dciab services` runs NetBox, its RQ worker (the same image), PostgreSQL and Valkey as a second podman pod, `dciab-ipam`, from its own Quadlet unit `dciab-ipam.kube`. It is the services pod's pattern: rendered files, the `created` record, `--down`, the firewall step. A pod of its own, because NetBox's first start runs every migration (minutes) and every start takes seconds: a DNS change mustn't restart NetBox, nor a NetBox change DNS. Each pod has its own fingerprint and restarts only when its own files change. A change confined to IPAM's files leaves the services pod running; enabling or removing IPAM also adds or drops `ipam.<domain>` in the DNS zone, so it restarts the services pod too.

- **Images.** netbox-docker's `docker.io/netboxcommunity/netbox`, with PostgreSQL and Valkey at the majors netbox-docker's compose file uses. All three are pinned by digest in `bundle.lock` (`day0.images.netbox`, `postgres`, `valkey`), shipped in the archive and preloaded by `dciab media`, like Kea.
- **Network.** Host networking, like the services pod. NetBox answers only on `spec.bootstrap.address`, at `spec.ipam.netbox.port` (default 8000), and the Day 0 DNS names it `ipam.<network.domain>`. PostgreSQL and Valkey listen only on sockets in the state folder, so the pod opens no other port.
- **Offline.** The bootstrap host has no internet. NetBox's settings turn off the census report, the release check, Copilot and plugins (`ISOLATED_DEPLOYMENT`). CI's IPAM job runs the pod with egress cut and fails on any connection off the runner.
- **Data.** PostgreSQL's data and NetBox's media persist in `<state>/services/ipam-data`. `--down` removes the pod, its unit and its port, and keeps the data, as it keeps Kea's leases.
- **Secrets.** Django's secret key, the database password, the API token pepper and the superuser's API token are generated once in `<state>/services/ipam-secrets` (root's, mode 600). NetBox reads them at every start, so they stay on the host. The superuser's password is `spec.ipam.netbox.adminPassword`, or generated there too. NetBox sets it on its first start only. These are Day 0 service secrets. ADR 0005 (decision 5) moves them into OpenBao at the platform step.

### 3. The config stays authoritative at Day 0

The `ipam` step of `dciab services` fills NetBox from `dciab.yaml` through its REST API: the site, VLANs, prefixes, IP ranges and IP addresses (the gateway, the bootstrap and DNS service addresses, each cluster's API VIP, the hypervisor hosts and their BMCs, the DHCP reservations). Every object carries the tag `dciab`.

- Objects match on natural keys: a site by slug, a VLAN by site and ID, a prefix, range or address by its addresses in the global table.
- A `dciab`-tagged object that differs from the config is updated, and one the config no longer has is deleted: the config is the source of truth, and NetBox must not keep claiming an address the config gave up. A deletion NetBox refuses fails the step, like any other refused change.
- An object without the tag is never changed or deleted. A match without it is reported and left alone.
- A rerun with the same config changes nothing.

No other step reads NetBox at Day 0. Reruns, offline runs and `--down` work without it, and Cluster API's pools still come from the config (ADR 0008, decision 7).

### 4. Day 1: NetBox moves to INFRA (`r1beta`, #430)

The official Helm chart (`oci://ghcr.io/netbox-community/netbox-chart/netbox`) runs NetBox on INFRA at the same NetBox version as the Day 0 pod. The pivot dumps the Day 0 database with `pg_dump`, restores it with `pg_restore` into INFRA's PostgreSQL (major 18 or later: `pg_restore` doesn't read a dump from a newer major), moves `ipam.<network.domain>` to INFRA, then removes the bootstrap pod. History and the change log come along. The `bundle.lock` pins keep both versions equal. Whether the config stays the source after the move is decided there; the `dciab` tag marks what it owns until then.

### 5. `r2`: merging into a site's NetBox (#431)

`dciab ipam export` writes the `dciab`-tagged objects to a file, which can travel on the stick before the WAN is up. An idempotent importer creates or updates them in the site's NetBox through its API, matching on the same natural keys. It reports conflicts and never overwrites the site's own data. The site's NetBox is then the source of truth (`netbox.mode: site`).

## Consequences

- Three more images in the archive: about 1.5 GB compressed, since the archive keeps every platform of each image (NetBox 2 platforms, about 480 MB; PostgreSQL 8, about 920 MB; Valkey 4, about 80 MB). For amd64 alone it is about 380 MB.
- The bootstrap host runs PostgreSQL. NetBox's first start takes a few minutes: the `ipam` step waits up to `DCIAB_IPAM_TIMEOUT` seconds (default 900).
- Upgrading NetBox is a `bundle.lock` change. NetBox migrates its database on the next start, and #430 needs the INFRA chart at the same version.
- A new PostgreSQL major in `bundle.lock` isn't a plain pin change: PostgreSQL doesn't start on another major's data folder, so the bump needs `pg_upgrade`, or a dump and restore, of `<state>/services/ipam-data/postgres`.
- CI proves it on a hosted runner, offline. The lab's services workflow uncomments the example's `ipam` block and runs it under SELinux enforcing.
