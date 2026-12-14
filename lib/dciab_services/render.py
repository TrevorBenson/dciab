"""Render the Day 0 services' configuration from a validated site config.

Pure functions: they read the config and bundle.lock's images, and
return file contents. Nothing here touches the host. See ADR 0001 for what each service
must serve:

- DNS (CoreDNS): authoritative for network.domain and the node network's reverse zones,
  answering only on network.dnsServiceIPs. Forward and reverse zones come from one record
  list, so they can't disagree. Other names go to network.upstreamResolvers; with an empty
  list CoreDNS forwards nothing and refuses them.
- NTP (chrony): only with spec.time.servedBy dciab (the site has no NTP of its own). One
  chronyd per DNS service IP, because chrony binds to one IPv4 address only.
- HTTP (Caddy): installer ISOs and per-host answer files, on spec.bootstrap.address:80.
- DHCP (Kea): only with spec.dhcp (mode server). ISC's kea-dhcp4 on spec.bootstrap.interface,
  answering from spec.bootstrap.address: the node network directly, other scopes through the
  site's DHCP relays. Leases persist in <state>/services/kea-leases. Each reservation also gets
  a DNS record (ADR 0001, amendment 3).
- IPAM (NetBox): only with spec.ipam provider netbox, mode dciab ("Day 0 NetBox"). NetBox, its
  RQ worker, PostgreSQL and Valkey in a pod of their own (dciab-ipam), on spec.bootstrap.address:<port>, so the services pod
  doesn't restart when IPAM changes, nor IPAM when DNS does. PostgreSQL and Valkey listen only on
  sockets in the state folder: no ports besides NetBox's own. Its data persists in
  <state>/services/ipam-data, its secrets in <state>/services/ipam-secrets (ADR 0012).

A site without spec.hypervisors gets DNS only (dns_only): CoreDNS alone in the pod, so that
registry.<network.domain> resolves during bootstrap. Its servers exist already, so there is
nothing to install over HTTP, and spec.time names the site's own NTP.

With spec.dns.servedBy site (ADR 0001, amendment 4) there is no CoreDNS: the site's DNS holds
records() (site_zone() prints them for its DNS team), and a site without spec.hypervisors has
nothing to run at all (needed).
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
from typing import Dict, List, Optional, Tuple

import yaml

import dciab_dns

POD = "dciab-services"
# Names DCiaB itself puts in the forward zone. A hypervisor may not use them.
RESERVED = ("dns1", "dns2", "bootstrap", "registry")
TTL = 300
# Where the containers see their files.
COREDNS_DIR = "/etc/coredns"
CHRONY_CONF = "/etc/dciab/chrony.conf"
CADDYFILE = "/etc/caddy/Caddyfile"
HTTP_ROOT = "/srv"
KEA_DIR = "/etc/kea"
KEA_CONF = f"{KEA_DIR}/kea-dhcp4.conf"
KEA_LEASES = "/var/lib/kea"
# Under conf_dir: the leases Kea keeps between restarts (state, never rendered or removed).
LEASES_DIR = "kea-leases"
LEASE_TIME = 3600
IPAM_POD = "dciab-ipam"
IPAM_PORT = 8000
IPAM_ADMIN = "admin"
# Under conf_dir: IPAM's rendered files (removed with Day 0 NetBox), its data and its secrets (state,
# never rendered or removed; --down keeps them, like Kea's leases).
IPAM_DIR = "ipam"
IPAM_DATA = "ipam-data"
IPAM_SECRETS = "ipam-secrets"
# The postgres image's own user (alpine: postgres, 70): its data folder is chowned to it.
POSTGRES_UID = 70
# Where the containers see their files.
PG_SOCKETS = "/run/postgresql"
VALKEY_SOCKET = "/run/valkey/valkey.sock"
NETBOX_CONF = "/etc/netbox/config/zz_dciab.py"   # loaded after netbox-docker's configuration.py
NETBOX_MEDIA = "/opt/netbox/netbox/media"
NETBOX_PY = "/opt/netbox/venv/bin/python"
NETBOX_MANAGE = "/opt/netbox/netbox/manage.py"


class ServicesError(Exception):
    """The config can't produce the Day 0 services."""


def wanted(doc: dict) -> bool:
    """The full services (DNS, NTP, HTTP) are for sites that start from bare servers (spec.hypervisors)."""
    return bool(doc["spec"].get("hypervisors"))


def dns_only(doc: dict) -> bool:
    """Sites whose hypervisors exist already get CoreDNS alone (or nothing, with the site's DNS)."""
    return not wanted(doc)


def serves_dns(doc: dict) -> bool:
    """DCiaB serves DNS (CoreDNS), unless spec.dns.servedBy is site."""
    return not dciab_dns.site_dns(doc["spec"])


def needed(doc: dict) -> bool:
    """There is a service to run: a bare site's (spec.hypervisors), or DCiaB's DNS."""
    return wanted(doc) or serves_dns(doc)


def records(doc: dict) -> List[Tuple[str, str, bool]]:
    """(name, address, has_ptr) for the forward zone; names are relative to network.domain. With
    the site's DNS, the records it must hold: no dns1 and dns2, which name DCiaB's DNS."""
    spec = doc["spec"]
    net = spec["network"]
    boot = spec["bootstrap"]["address"]
    out = [("dns1", net["dnsServiceIPs"][0], True), ("dns2", net["dnsServiceIPs"][1], True)] if serves_dns(doc) else []
    out += [
        ("bootstrap", boot, True),
        # The seed registry runs on the bootstrap host; one PTR per address is enough.
        ("registry", boot, False),
    ]
    seen = set(RESERVED)
    if ipam(doc):
        # NetBox, on the bootstrap host until Day 1 moves it (and this name) to INFRA.
        out.append(("ipam", boot, False))
        seen.add("ipam")
    for host in spec.get("hypervisors", {}).get("hosts", []):
        name = host["name"]
        if name in seen:
            raise ServicesError(f"spec.hypervisors.hosts: the name '{name}' is used twice or is reserved "
                                f"for DCiaB ({', '.join(RESERVED)})")
        seen.add(name)
        out.append((name, host["address"], True))
    # A DHCP reservation's name, unless it is a hypervisor host's own (same name and address).
    have = {(n, a) for n, a, _ in out}
    for r in (dhcp(doc) or {}).get("reservations", []):
        if (r["name"], r["address"]) in have:
            continue
        if r["name"] in seen:
            raise ServicesError(f"spec.dhcp.reservations: the name '{r['name']}' is used twice or is reserved")
        seen.add(r["name"])
        # A hypervisor host's address reserved under another name keeps the host's PTR.
        out.append((r["name"], r["address"], r["address"] not in {a for _, a, ptr in out if ptr}))
    return out


def reverse_zones(cidr: str) -> List[ipaddress.IPv4Network]:
    """The in-addr.arpa zones covering a network, on octet boundaries.

    A /22 gives four /24 zones; anything narrower than /24 gives its /24.
    """
    net = ipaddress.ip_network(cidr, strict=False)
    if net.prefixlen > 24:
        return [net.supernet(new_prefix=24)]
    boundary = -(-net.prefixlen // 8) * 8  # round up to 8, 16 or 24
    return list(net.subnets(new_prefix=boundary)) if boundary > net.prefixlen else [net]


def zone_name(net: ipaddress.IPv4Network) -> str:
    octets = str(net.network_address).split(".")[: net.prefixlen // 8]
    return ".".join(reversed(octets)) + ".in-addr.arpa"


def _soa(domain: str) -> List[str]:
    # No secondaries read these zones, so the serial never needs to move.
    return [
        f"$TTL {TTL}",
        f"@ IN SOA dns1.{domain}. hostmaster.{domain}. 1 3600 600 86400 {TTL}",
        f"@ IN NS dns1.{domain}.",
        f"@ IN NS dns2.{domain}.",
    ]


def zones(doc: dict) -> Dict[str, str]:
    """{zone name: zone file text}: the forward zone first, then the reverse zones."""
    net = doc["spec"]["network"]
    domain = net["domain"].rstrip(".")
    recs = records(doc)
    forward = [f"$ORIGIN {domain}.", *_soa(domain)]
    forward += [f"{name} IN A {addr}" for name, addr, _ in recs]
    out = {domain: "\n".join(forward) + "\n"}
    for rnet in reverse_zones(net["nodes"]["cidr"]):
        zname = zone_name(rnet)
        lines = [f"$ORIGIN {zname}.", *_soa(domain)]
        for name, addr, ptr in recs:
            ip = ipaddress.ip_address(addr)
            if ptr and ip in rnet:
                rel = ip.reverse_pointer[: -(len(zname) + 1)]
                lines.append(f"{rel} IN PTR {name}.{domain}.")
        out[zname] = "\n".join(lines) + "\n"
    return out


def in_node_network(doc: dict, addr: str) -> bool:
    """addr is in the node network, the only one DCiaB's DNS has reverse zones for."""
    return ipaddress.ip_address(addr) in ipaddress.ip_network(doc["spec"]["network"]["nodes"]["cidr"], strict=False)


def site_zone(doc: dict) -> List[str]:
    """The records the site's DNS must hold (servedBy site), as zone-file lines for its DNS team:
    each A record, then the PTRs DCiaB's own DNS would have served (node-network addresses)."""
    domain = doc["spec"]["network"]["domain"].rstrip(".")
    recs = records(doc)
    lines = [f"{name}.{domain}. {TTL} IN A {addr}" for name, addr, _ in recs]
    lines += [f"{ipaddress.ip_address(addr).reverse_pointer}. {TTL} IN PTR {name}.{domain}."
              for name, addr, ptr in recs if ptr and in_node_network(doc, addr)]
    return lines


def corefile(doc: dict) -> str:
    net = doc["spec"]["network"]
    bind = " ".join(net["dnsServiceIPs"])
    blocks = []
    for zname in zones(doc):
        blocks.append(f"{zname} {{\n    bind {bind}\n    file {COREDNS_DIR}/zones/db.{zname}\n"
                      f"    errors\n    log\n}}\n")
    upstream = net["upstreamResolvers"]
    for u in upstream:
        try:
            ipaddress.IPv4Address(u)
        except ValueError:
            raise ServicesError(f"network.upstreamResolvers: '{u}' is not an IPv4 address") from None
    if upstream:
        # Forwarding only for the site's own networks: anything else is refused, so the DNS
        # service IPs are never an open resolver. No cache here: CoreDNS runs its cache before
        # acl, so a name an allowed client looked up would be answered to anyone.
        allow = " ".join(client_networks(doc))
        blocks.append(f". {{\n    bind {bind}\n    acl {{\n        allow net {allow}\n        block\n    }}\n"
                      f"    forward . {' '.join(upstream)}\n"
                      f"    errors\n    log\n}}\n")
    head = "# Rendered by dciab services from dciab.yaml. Changes are overwritten.\n"
    if not upstream:
        head += "# network.upstreamResolvers is empty: names outside these zones are refused.\n"
    return head + "\n".join(blocks)


def client_networks(doc: dict) -> List[str]:
    """The networks whose names the seed DNS forwards upstream: the node network (nodes,
    hypervisors, the bootstrap host), the storage networks, each cluster's pod network (pods
    resolving through their node), each DHCP scope's subnet (relayed clients get the DNS service
    IPs by default) and loopback (checks on the bootstrap host itself)."""
    spec = doc["spec"]
    nets = [spec["network"]["nodes"]["cidr"]]
    nets += [n["cidr"] for n in spec["network"].get("storage", []) if n.get("cidr")]
    nets += [c["podCIDR"] for c in (spec.get("clusters") or {}).values()
             if isinstance(c, dict) and c.get("podCIDR")]
    d = spec.get("dhcp")
    if d and not dns_only(doc):
        nets += [sc["subnet"] for sc in d.get("scopes", []) if sc.get("subnet")]
    nets.append("127.0.0.0/8")
    out: List[str] = []
    for n in nets:
        n = str(ipaddress.ip_network(n, strict=False))
        if n not in out:
            out.append(n)
    return out


def ports(doc: dict) -> List[str]:
    """The firewalld ports the pod needs on the bootstrap interface's zone."""
    out = ["53/udp", "53/tcp"] if serves_dns(doc) else []
    if not dns_only(doc):
        out.append("80/tcp")
    if chrony_confs(doc):
        out.append("123/udp")
    if dhcp(doc):
        out.append("67/udp")   # relayed requests; Kea's raw socket sees the node network's broadcasts
    if ipam(doc):
        out.append(f"{ipam_port(doc)}/tcp")
    return out


def ipam(doc: dict) -> Optional[dict]:
    """spec.ipam.netbox when DCiaB runs NetBox (provider netbox, mode dciab), else None. Like
    DHCP, only in the full services (validate refuses it without spec.hypervisors)."""
    d = doc["spec"].get("ipam") or {}
    if d.get("provider", "in-cluster") != "netbox" or dns_only(doc):
        return None
    nb = d["netbox"]
    if nb["mode"] != "dciab":
        raise ServicesError(f"spec.ipam.netbox.mode {nb['mode']} isn't built; use mode: dciab")
    return nb


def ipam_port(doc: dict) -> int:
    return int((ipam(doc) or {}).get("port", IPAM_PORT))


def ipam_url(doc: dict) -> str:
    """Where NetBox answers: spec.bootstrap.address and spec.ipam.netbox.port."""
    return f"http://{doc['spec']['bootstrap']['address']}:{ipam_port(doc)}"


def netbox_conf() -> str:
    """NetBox's own settings, loaded after netbox-docker's configuration.py (which reads the rest
    from the environment and /run/secrets)."""
    return f"""# Rendered by dciab services from dciab.yaml. Changes are overwritten.
# Valkey over its socket in the pod: background tasks in database 0, the cache in 1.
REDIS = {{
    'tasks': {{'URL': 'unix://{VALKEY_SOCKET}?db=0', 'DATABASE': 0}},
    'caching': {{'URL': 'unix://{VALKEY_SOCKET}?db=1', 'DATABASE': 1}},
}}
# Nothing reaches the internet: no census report, no release check, no Copilot, no plugins
# (a site's bootstrap host is offline).
CENSUS_REPORTING_ENABLED = False
RELEASE_CHECK_URL = None
ISOLATED_DEPLOYMENT = True
COPILOT_ENABLED = False
PLUGINS = []
"""


def ipam_pod(doc: dict, images: Dict[str, str], conf_dir: str) -> str:
    """The dciab-ipam pod: NetBox (granian on spec.bootstrap.address only), its RQ worker (same
    image), PostgreSQL and Valkey. Host networking like the services pod; PostgreSQL and Valkey
    listen only on sockets, in folders under ipam-data that the pod's containers share.
    PostgreSQL's and Valkey's own entrypoints run as root, own their folders, and drop to their
    users. NetBox runs as root, as in the services pod: its secrets are root's files (mode 600)."""
    d = ipam(doc)
    if d is None:
        raise ServicesError("spec.ipam.provider isn't netbox")
    for key in ("netbox", "postgres", "valkey"):
        if not images.get(key):
            raise ServicesError(f"bundle.lock has no day0.images.{key}")
    spec = doc["spec"]
    data, secrets = f"{conf_dir}/{IPAM_DATA}", f"{conf_dir}/{IPAM_SECRETS}"
    root = {"runAsUser": 0, "runAsGroup": 0}

    def host(name: str, path: str, kind: str = "Directory") -> dict:
        return {"name": name, "hostPath": {"path": path, "type": kind}}

    env = [{"name": k, "value": v} for k, v in (
        ("DB_HOST", PG_SOCKETS), ("DB_NAME", "netbox"), ("DB_USER", "netbox"), ("DB_SSLMODE", "disable"),
        # The first start creates the database and runs every migration: give PostgreSQL time.
        ("MAX_DB_WAIT_TIME", "300"),
        ("SUPERUSER_NAME", d.get("adminUser", IPAM_ADMIN)),
        ("SUPERUSER_EMAIL", f"{d.get('adminUser', IPAM_ADMIN).split('@')[0]}@{spec['network']['domain'].rstrip('.')}"),
        ("GRANIAN_PORT", str(ipam_port(doc))), ("GRANIAN_WORKERS", "2"),
    )]
    netbox_mounts = [
        {"name": "pg-sockets", "mountPath": PG_SOCKETS},
        {"name": "valkey", "mountPath": VALKEY_SOCKET.rsplit("/", 1)[0]},
        {"name": "media", "mountPath": NETBOX_MEDIA},
        {"name": "secrets", "mountPath": "/run/secrets", "readOnly": True},
        {"name": "netbox-conf", "mountPath": NETBOX_CONF, "readOnly": True},
    ]
    # launch-netbox.sh binds granian to every address ("::"); a later --host wins, so NetBox
    # answers only on the bootstrap address (GRANIAN_EXTRA_ARGS is that script's own hook).
    launch = 'GRANIAN_EXTRA_ARGS=(--host "$0"); . /opt/netbox/launch-netbox.sh'
    # The worker waits until NetBox's first start has migrated the database.
    worker = (f"until {NETBOX_PY} {NETBOX_MANAGE} migrate --check >/dev/null 2>&1; do sleep 5; done; "
              f"exec {NETBOX_PY} {NETBOX_MANAGE} rqworker")
    containers = [
        {
            "name": "postgres",
            "image": images["postgres"],
            "args": ["postgres", "-c", "listen_addresses="],
            "env": [{"name": "POSTGRES_USER", "value": "netbox"}, {"name": "POSTGRES_DB", "value": "netbox"},
                    {"name": "POSTGRES_PASSWORD_FILE", "value": "/run/secrets/db_password"}],
            "securityContext": dict(root),
            "volumeMounts": [
                {"name": "postgres", "mountPath": "/var/lib/postgresql"},   # the image's VOLUME
                {"name": "pg-sockets", "mountPath": "/var/run/postgresql"},
                {"name": "db-password", "mountPath": "/run/secrets/db_password", "readOnly": True},
            ],
        },
        {
            "name": "valkey",
            "image": images["valkey"],
            # No persistence (no RDB snapshot, no AOF): Valkey holds only NetBox's cache and its
            # queue of background jobs. A restart loses the cache, which NetBox fills again, and
            # any queued job (webhooks, scripts), which the Day 0 seed doesn't use: it writes
            # through the API, and every object lives in PostgreSQL.
            "args": ["valkey-server", "--port", "0", "--unixsocket", "/data/valkey.sock", "--unixsocketperm", "770",
                     "--save", "", "--appendonly", "no"],
            "securityContext": dict(root),
            "volumeMounts": [{"name": "valkey", "mountPath": "/data"}],
        },
        {
            "name": "netbox",
            "image": images["netbox"],
            "command": ["/usr/bin/tini", "--", "/opt/netbox/docker-entrypoint.sh", "/bin/bash", "-c", launch,
                        spec["bootstrap"]["address"]],
            "env": env,
            "securityContext": dict(root),
            "volumeMounts": netbox_mounts,
        },
        {
            "name": "worker",
            "image": images["netbox"],
            "command": ["/usr/bin/tini", "--", "/bin/sh", "-c", worker],
            "env": env,
            "securityContext": dict(root),
            "volumeMounts": netbox_mounts,
        },
    ]
    volumes = [
        host("postgres", f"{data}/postgres"),
        host("pg-sockets", f"{data}/postgres-run"),
        host("valkey", f"{data}/valkey"),
        host("media", f"{data}/media"),
        host("secrets", secrets),
        host("db-password", f"{secrets}/db_password", "File"),
        host("netbox-conf", f"{conf_dir}/{IPAM_DIR}/netbox.py", "File"),
    ]
    manifest = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": IPAM_POD, "labels": {"app.kubernetes.io/part-of": "dciab"}},
        "spec": {"hostNetwork": True, "restartPolicy": "Always", "containers": containers, "volumes": volumes},
    }
    return "# Rendered by dciab services. Run with: podman kube play --replace\n" + \
        yaml.safe_dump(manifest, sort_keys=False)


def dhcp(doc: dict) -> Optional[dict]:
    """spec.dhcp in server mode, or None when DCiaB serves no DHCP. Like NTP, only in the full
    services (validate refuses spec.dhcp without spec.hypervisors). Proxy mode isn't built
    (validate refuses it too)."""
    d = doc["spec"].get("dhcp")
    if not d or dns_only(doc):
        return None
    if d["mode"] != "server":
        raise ServicesError(f"spec.dhcp.mode {d['mode']} isn't built yet; use mode: server")
    return d


def subnet_id(cidr: str) -> int:
    """A Kea subnet ID that stays with the subnet when scopes are reordered (leases name it)."""
    return int(ipaddress.ip_network(cidr, strict=False).network_address) or 1


def kea_conf(doc: dict, nic: str) -> str:
    """kea-dhcp4's configuration: one subnet per scope, the reservations in their subnets.
    nic: the interface that holds spec.bootstrap.address (services.sh finds it: with a tagged
    management VLAN that is the VLAN interface, not spec.bootstrap.interface)."""
    d = dhcp(doc)
    if d is None:
        raise ServicesError("spec.dhcp isn't set")
    spec = doc["spec"]
    net = spec["network"]
    nodes = ipaddress.ip_network(net["nodes"]["cidr"], strict=False)
    subnets = []
    for sc in d["scopes"]:
        n = ipaddress.ip_network(sc["subnet"], strict=False)
        router = sc.get("router") or (net["nodes"]["gateway"] if n == nodes else None)
        if router is None:
            raise ServicesError(f"spec.dhcp.scopes: {sc['subnet']} has no router")
        first, last = sc["range"].split("-")
        options = [
            {"name": "routers", "data": router},
            {"name": "domain-name-servers", "data": ", ".join(sc.get("dnsServers") or dciab_dns.resolvers(spec))},
            {"name": "domain-name", "data": (sc.get("domain") or net["domain"]).rstrip(".")},
        ]
        # Kea 3.0 sends a reservation's hostname (option 12) even to a client that didn't ask
        # for it, so it needs no always-send option here.
        reservations = [{"hw-address": r["mac"].lower(), "ip-address": r["address"], "hostname": r["name"]}
                        for r in d.get("reservations", [])
                        if ipaddress.ip_address(r["address"]) in n]
        subnets.append({
            "id": subnet_id(sc["subnet"]),
            "subnet": str(n),
            "pools": [{"pool": f"{first} - {last}"}],
            "valid-lifetime": sc.get("leaseTime", LEASE_TIME),
            "option-data": options,
            "reservations": reservations,
        })
    conf = {"Dhcp4": {
        # Raw sockets: clients without an address yet are answered on the link. The address is
        # the server identifier and where the site's relays forward. A socket Kea can't open
        # (another DHCP server holds UDP 67, the NIC has no link yet) is retried every 5 seconds,
        # so Kea recovers on its own once the cause is gone, without the pod restarting it in a
        # tight loop. Retries hide nothing: the ready step checks the socket itself (ss) and
        # fails on Kea's socket-failure log lines.
        "interfaces-config": {
            "interfaces": [f"{nic}/{spec['bootstrap']['address']}"],
            "dhcp-socket-type": "raw",
            "service-sockets-require-all": True,
            "service-sockets-max-retries": 1000000,
            "service-sockets-retry-wait-time": 5000,
        },
        "lease-database": {"type": "memfile", "persist": True, "name": f"{KEA_LEASES}/kea-leases4.csv",
                           "lfc-interval": 3600},
        # The only DHCP server on these subnets: a client asking for an address it can't have
        # (from another network or an old server) is told so at once.
        "authoritative": True,
        "calculate-tee-times": True,
        "host-reservation-identifiers": ["hw-address"],
        "subnet4": subnets,
        "loggers": [{"name": "kea-dhcp4", "output-options": [{"output": "stdout"}], "severity": "INFO"}],
    }}
    return json.dumps(conf, indent=2) + "\n"


def chrony_confs(doc: dict) -> Dict[str, str]:
    """{service IP: chrony.conf}, or {} when the site has its own NTP."""
    spec = doc["spec"]
    ntp = spec["time"]
    if ntp["servedBy"] != "dciab" or dns_only(doc):
        return {}
    net = spec["network"]
    out = {}
    for ip in net["dnsServiceIPs"]:
        lines = ["# Rendered by dciab services from dciab.yaml. Changes are overwritten.",
                 f"bindaddress {ip}",
                 "cmdport 0",                      # the host's own chronyd keeps 127.0.0.1:323
                 f"allow {net['nodes']['cidr']}"]
        lines += [f"server {s} iburst" for s in ntp["upstream"]]
        if ntp["serveLocalClock"]:
            lines.append("local stratum 10")
        out[ip] = "\n".join(lines) + "\n"
    return out


def caddyfile(doc: dict) -> str:
    """The base installer ISOs for anyone who can reach the bootstrap address; each
    hypervisor's own ISO (/host-isos/<name>.iso, built by dciab hypervisors with its answer
    file and root password hash inside) only for that host's BMC address."""
    from dciab_hypervisors.iso import bmc_ip
    spec = doc["spec"]
    addr = spec["bootstrap"]["address"]
    entries = spec.get("hypervisors", {}).get("hosts", [])
    bmcs = {h["name"]: bmc_ip(h["bmc"]["address"]) for h in entries}
    own = "".join(f"""\t@hostiso_{name.replace('-', '_')} {{
\t\tpath /host-isos/{name}.iso
\t\tnot remote_ip {ip}
\t}}
\trespond @hostiso_{name.replace('-', '_')} 403
""" for name, ip in bmcs.items())
    allowed = " ".join(sorted(set(bmcs.values()))) or "127.0.0.1/32"
    return f"""# Rendered by dciab services from dciab.yaml. Changes are overwritten.
{{
\tadmin off
\tauto_https off
}}

http://{addr}:80 {{
\tbind {addr}
\trespond /healthz "ok" 200
\t@hostisos_denied {{
\t\tpath /host-isos /host-isos/*
\t\tnot remote_ip {allowed}
\t}}
\trespond @hostisos_denied 403
{own}\troot * {HTTP_ROOT}
\tfile_server
\tlog {{
\t\toutput stdout
\t}}
}}
"""


def pod(doc: dict, images: Dict[str, str], chrony: Optional[str], conf_dir: str,
        isos_dir: str, host_isos_dir: str) -> str:
    """The Kubernetes-style Pod for `podman kube play`: host networking, root in the containers
    (the files they read are root-only)."""
    root = {"runAsUser": 0, "runAsGroup": 0}

    def host(name: str, path: str, kind: str) -> dict:
        return {"name": name, "hostPath": {"path": path, "type": kind}}

    containers: list = []
    volumes: list = []
    if serves_dns(doc):
        containers.append({
            "name": "coredns",
            "image": images["coredns"],
            "args": ["-conf", f"{COREDNS_DIR}/Corefile"],
            "securityContext": dict(root),
            "volumeMounts": [{"name": "coredns", "mountPath": COREDNS_DIR, "readOnly": True}],
        })
        volumes.append(host("coredns", f"{conf_dir}/coredns", "Directory"))
    for i, _ in enumerate(chrony_confs(doc), start=1):
        if not chrony:
            raise ServicesError("spec.time.servedBy is dciab but no chrony image was given")
        containers.append({
            "name": f"chrony-{i}",
            "image": chrony,
            "securityContext": dict(root),
            "volumeMounts": [{"name": f"chrony-{i}", "mountPath": CHRONY_CONF, "readOnly": True}],
        })
        volumes.append(host(f"chrony-{i}", f"{conf_dir}/chrony-{i}.conf", "File"))
    if not dns_only(doc):
        _add_caddy(containers, volumes, images, conf_dir, isos_dir, host_isos_dir)
    if dhcp(doc):
        _add_kea(containers, volumes, images, conf_dir)
    manifest = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": POD, "labels": {"app.kubernetes.io/part-of": "dciab"}},
        "spec": {"hostNetwork": True, "restartPolicy": "Always",
                 "containers": containers, "volumes": volumes},
    }
    return "# Rendered by dciab services. Run with: podman kube play --replace\n" + \
        yaml.safe_dump(manifest, sort_keys=False)


def _add_caddy(containers: list, volumes: list, images: Dict[str, str], conf_dir: str,
               isos_dir: str, host_isos_dir: str) -> None:
    def host(name: str, path: str, kind: str) -> dict:
        return {"name": name, "hostPath": {"path": path, "type": kind}}

    containers.append({
        "name": "caddy",
        "image": images["caddy"],
        "args": ["caddy", "run", "--config", CADDYFILE, "--adapter", "caddyfile"],
        "securityContext": {"runAsUser": 0, "runAsGroup": 0},
        "volumeMounts": [
            {"name": "caddyfile", "mountPath": CADDYFILE, "readOnly": True},
            {"name": "isos", "mountPath": f"{HTTP_ROOT}/isos", "readOnly": True},
            {"name": "host-isos", "mountPath": f"{HTTP_ROOT}/host-isos", "readOnly": True},
        ],
    })
    volumes += [host("caddyfile", f"{conf_dir}/Caddyfile", "File"),
                host("isos", isos_dir, "Directory"),
                host("host-isos", host_isos_dir, "Directory")]


def _add_kea(containers: list, volumes: list, images: Dict[str, str], conf_dir: str) -> None:
    """kea-dhcp4: NET_RAW for its raw socket (its binary carries that file capability, so it
    won't even start without it). A restarted container keeps its old PID file, which Kea would
    take for another kea-dhcp4 running, so it goes first."""
    if not images.get("kea"):
        raise ServicesError("bundle.lock has no day0.images.kea")
    containers.append({
        "name": "kea",
        "image": images["kea"],
        "command": ["/bin/sh", "-c", f"rm -f /run/kea/*.pid {KEA_LEASES}/*.pid && exec /usr/sbin/kea-dhcp4 -c {KEA_CONF}"],
        "securityContext": {"runAsUser": 0, "runAsGroup": 0, "capabilities": {"add": ["NET_RAW"]}},
        "volumeMounts": [
            {"name": "kea", "mountPath": KEA_DIR, "readOnly": True},
            {"name": "kea-leases", "mountPath": KEA_LEASES},
        ],
    })
    volumes += [{"name": "kea", "hostPath": {"path": f"{conf_dir}/kea", "type": "Directory"}},
                {"name": "kea-leases", "hostPath": {"path": f"{conf_dir}/{LEASES_DIR}", "type": "DirectoryOrCreate"}}]


def render(doc: dict, images: Dict[str, str], chrony: Optional[str], conf_dir: str,
           isos_dir: str, host_isos_dir: str, dhcp_nic: Optional[str] = None) -> Dict[str, str]:
    """{path relative to conf_dir: content}: everything dciab services writes. dhcp_nic: the
    interface that holds spec.bootstrap.address, where Kea listens (services.sh finds it; it
    always passes one before writing). Without one (--print on a host that doesn't have the
    address), Kea's file names spec.bootstrap.interface as written."""
    files: Dict[str, str] = {}
    if serves_dns(doc):
        files["coredns/Corefile"] = corefile(doc)
        for zname, text in zones(doc).items():
            files[f"coredns/zones/db.{zname}"] = text
    for i, text in enumerate(chrony_confs(doc).values(), start=1):
        files[f"chrony-{i}.conf"] = text
    if not dns_only(doc):
        files["Caddyfile"] = caddyfile(doc)
    if dhcp(doc):
        files["kea/kea-dhcp4.conf"] = kea_conf(doc, dhcp_nic or doc["spec"]["bootstrap"]["interface"])
    files["pod.yaml"] = pod(doc, images, chrony, conf_dir, isos_dir, host_isos_dir)
    if ipam(doc):
        files[f"{IPAM_DIR}/netbox.py"] = netbox_conf()
        files[f"{IPAM_DIR}/pod.yaml"] = ipam_pod(doc, images, conf_dir)
    return files


def is_ipam(rel: str) -> bool:
    """A rendered file of the IPAM pod (under ipam/), not of the services pod."""
    return rel.startswith(IPAM_DIR + "/")


def fingerprint(files: Dict[str, str], ipam_files: bool = False) -> str:
    """One hash over one pod's rendered files: the pod is recreated when it changes. The services
    pod's by default, the IPAM pod's (under ipam/) with ipam_files."""
    h = hashlib.sha256()
    for path in sorted(p for p in files if is_ipam(p) == ipam_files):
        h.update(path.encode() + b"\0" + files[path].encode() + b"\0")
    return h.hexdigest()


def network(doc: dict) -> Dict[str, object]:
    """What the host must have: the service IPs on the bootstrap interface, in the node network's
    prefix (none when DCiaB serves neither DNS nor NTP). tagged: spec.bootstrap.managementVLAN is tagged, so the bootstrap interface is the
    VLAN interface that holds bootstrap.address (services.sh finds it), not bootstrap.interface."""
    spec = doc["spec"]
    net = spec["network"]
    prefix = ipaddress.ip_network(net["nodes"]["cidr"], strict=False).prefixlen
    return {
        "interface": spec["bootstrap"]["interface"],
        "tagged": spec["bootstrap"].get("managementVLAN") == "tagged",
        "prefix": prefix,
        "serviceIPs": list(net["dnsServiceIPs"]) if serves_dns(doc) or chrony_confs(doc) else [],
        "bootstrapAddress": spec["bootstrap"]["address"],
        "ntp": bool(chrony_confs(doc)),
        "dhcp": bool(dhcp(doc)),
        "ipam": bool(ipam(doc)),
        "dnsOnly": dns_only(doc),
        "dns": serves_dns(doc),
        "needed": needed(doc),
    }
