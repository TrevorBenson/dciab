#!/usr/bin/env python3
"""The offline proof (#418): the nftables ruleset that cuts DCiaB's own egress, and the verdict
on what it refused. hack/lab/offline.sh runs both; this file only builds and reads.

  offline.py rules --network FILE --uplink DEV [--uplink DEV...] [--pve-url URL] [--resolver IP...]
  offline.py rules --local [--allow ADDR...] [--exempt-cgroup PATH...] --uplink DEV [--uplink DEV...]
      The ruleset, on stdout, for `nft -f -`: table inet dciab_offline, deleted and added in one
      transaction (so loading it twice is the same as once). On the uplink only (the interfaces
      the default routes use), it refuses
        - packets root's sockets send (OUTPUT, meta skuid 0): dciab seed, dciab mgmt and their
          tools, and seed's host-network containers (the services pod runs as root)
        - forwarded packets (FORWARD): rootful podman's bridged containers (the kind node and
          its containerd, the Zot registry)
      to anything but the lab: every address, range and CIDR in LAB_NETWORK (the node network
      from network.gateway and network.prefix first), the Proxmox API's host, DNS (port 53 only)
      to network.dns and the resolvers the host uses, link-local, multicast and broadcast.
      The runner user's own traffic (the Actions runner, GitHub, actions/* steps) is untouched,
      as is traffic between containers and the host (it never leaves by the uplink), and replies
      on connections made from outside (ct direction reply: sshd and the services pod listen as
      root). An allowlist element as broad as the internet (wider than /8 or /16, or holding
      0.0.0.0 or ::) is refused: it would let anything through.
      --local (a GitHub-hosted runner, no lab): no LAB_NETWORK and no resolvers; the allowlist is
      only the --allow addresses, ranges or CIDRs, plus link-local, multicast and broadcast. The
      job's own test networks (bridges, veths, namespaces) never leave by the uplink, so they
      need no entry. --exempt-cgroup spares root's sockets in a cgroup (a path under
      /sys/fs/cgroup, such as azure.slice): the hosted platform's own agents, never DCiaB's.
      Each refused packet counts in the named counter `refused`, and the first ones a second go
      to the kernel log with the prefix "dciab-offline: " (with the sending socket's UID).
  offline.py report --counter FILE --log FILE [--no-names] [--local]
      FILE: `nft -j list counter inet dciab_offline refused` and the kernel log's
      dciab-offline: lines since the cut. Exits 0 when nothing was refused; otherwise names each
      destination ("offline: <address> port <n>/<proto> (<name>) was reached for ...") and exits 1.
"""
import argparse
import ipaddress
import json
import re
import socket
import subprocess
import sys
from collections import OrderedDict
from urllib.parse import urlsplit

import yaml

TABLE = "dciab_offline"
PREFIX = "dciab-offline: "
COUNTER = "refused"
# Not the internet: the host's own link, multicast and the limited broadcast (DHCP replies).
ALWAYS4 = ["169.254.0.0/16", "224.0.0.0/4", "255.255.255.255"]
ALWAYS6 = ["fe80::/10", "ff00::/8"]
# Names, not addresses, live under these keys: the resolvers get DNS only, NTP nothing (the runner
# runs no NTP client of its own; MGMT's nodes are on the offline VNet, which routes nowhere, #421).
DNS_KEY, SKIP = ("network", "dns"), {("network", "ntp")}
# The widest element allowed: anything wider is most of the internet, not a lab.
WIDEST = {4: 8, 6: 16}


def _addr(text):
    """An address, CIDR or a-b range as (version, nft element), or None for anything else."""
    text = text.strip()
    try:
        a = ipaddress.ip_address(text)
        return a.version, str(a)
    except ValueError:
        pass
    if "/" in text:
        try:
            n = ipaddress.ip_network(text, strict=False)
            return n.version, str(n)
        except ValueError:
            return None
    if text.count("-") == 1:
        lo, hi = text.split("-")
        try:
            a, b = ipaddress.ip_address(lo.strip()), ipaddress.ip_address(hi.strip())
        except ValueError:
            return None
        if a.version == b.version and a <= b:
            return a.version, f"{a}-{b}"
    return None


def _url_host(text):
    """The host of a URL (https://h:8006, nfs://h:/export), or None."""
    if "://" not in text:
        return None
    rest = text.split("://", 1)[1]
    if rest.startswith("["):
        return rest[1:rest.index("]")] if "]" in rest else None
    host = re.split(r"[:/]", rest, maxsplit=1)[0]
    return host or None


def _walk(doc, path=()):
    if isinstance(doc, dict):
        for k, v in doc.items():
            yield from _walk(v, path + (str(k),))
    elif isinstance(doc, list):
        for v in doc:
            yield from _walk(v, path)
    elif isinstance(doc, str):
        yield path, doc


def _too_broad(element):
    """Why an nft element (address, CIDR or a-b range) lets the internet through, or ""."""
    if "/" in element:
        n = ipaddress.ip_network(element)
        lo, hi, version = n.network_address, n.broadcast_address, n.version
    elif "-" in element:
        lo, hi = (ipaddress.ip_address(x) for x in element.split("-"))
        version = lo.version
    else:
        lo = hi = ipaddress.ip_address(element)
        version = lo.version
    if int(lo) == 0:
        return f"it holds {lo}"
    bits = 32 if version == 4 else 128
    if int(hi) - int(lo) + 1 > 2 ** (bits - WIDEST[version]):
        return f"it is wider than /{WIDEST[version]}"
    return ""


def allowlist(network, pve_url="", resolvers=(), resolve=None):
    """{"lab4", "lab6", "dns4", "dns6"} -> ordered nft elements, from LAB_NETWORK's document."""
    out = {k: OrderedDict() for k in ("lab4", "lab6", "dns4", "dns6")}
    resolve = resolve or _resolve

    def add(kind, text, where):
        found = _addr(text)
        if found:
            why = _too_broad(found[1])
            if why:
                raise SystemExit(f"offline: {where} allows {found[1]}, but {why}: "
                                 "that is the internet, not the lab, so the cut would prove nothing")
            out[f"{kind}{found[0]}"][found[1]] = None
        return bool(found)

    def add_host(host, where):
        if not add("lab", host, where):
            for addr in resolve(host, where):
                add("lab", addr, f"{where} ({host})")

    net = network["network"]
    add("lab", str(ipaddress.ip_interface(f"{net['gateway']}/{net['prefix']}").network),
        "network.gateway/network.prefix")
    for path, value in _walk(network):
        if path[:2] == DNS_KEY or path[:2] in SKIP:
            continue
        where = ".".join(path)
        if not add("lab", value, where):
            host = _url_host(value)
            if host:
                add_host(host, where)
    for r in net.get("dns") or []:
        add("dns", str(r), "network.dns")
    for r in resolvers:
        add("dns", str(r), "/etc/resolv.conf")
    if pve_url:
        add_host(_url_host(pve_url) or pve_url, "PVE_URL")
    return {k: list(v) for k, v in out.items()}


def local_allowlist(allowed=()):
    """{"lab4", "lab6", "dns4", "dns6"} -> ordered nft elements, from --allow alone (--local)."""
    out = {k: OrderedDict() for k in ("lab4", "lab6", "dns4", "dns6")}
    for text in allowed:
        found = _addr(str(text))
        if not found:
            raise SystemExit(f"offline: --allow {text}: not an address, range or CIDR")
        why = _too_broad(found[1])
        if why:
            raise SystemExit(f"offline: --allow {found[1]}, but {why}: "
                             "that is the internet, not the job's own networks, so the cut would prove nothing")
        out[f"lab{found[0]}"][found[1]] = None
    return {k: list(v) for k, v in out.items()}


def _resolve(host, where="PVE_URL"):
    try:
        return sorted({i[4][0] for i in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)})
    except socket.gaierror as exc:
        raise SystemExit(f"offline: can't resolve {where}'s host {host}: {exc}")


def _set(name, kind, elements):
    body = f"\t\ttype {kind}; flags interval; auto-merge\n"
    if elements:
        body += "\t\telements = { " + ", ".join(elements) + " }\n"
    return f"\tset {name} {{\n{body}\t}}\n"


def _exempt(path):
    """An nft rule that lets root's sockets in cgroup PATH (and below it) through, or exits."""
    path = path.strip("/")
    if not re.fullmatch(r"[A-Za-z0-9_.@:-]+(/[A-Za-z0-9_.@:-]+)*", path) or ".." in path.split("/"):
        raise SystemExit(f"offline: --exempt-cgroup {path!r} isn't a plain cgroup path")
    return f'\t\tsocket cgroupv2 level {len(path.split("/"))} "{path}" return\n'


def ruleset(allow, uplinks, exempt_cgroups=()):
    if not uplinks:
        raise SystemExit("offline: no uplink (no default route): nothing to cut")
    for dev in uplinks:
        if not re.fullmatch(r"[A-Za-z0-9_.@:-]{1,15}", dev):
            raise SystemExit(f"offline: {dev!r} isn't an interface name")
    devs = ", ".join(f'"{d}"' for d in uplinks)
    lab4 = allow["lab4"] + ALWAYS4
    lab6 = allow["lab6"] + ALWAYS6
    # A base chain per hook: a packet must pass every base chain on its hook, so the reject here
    # is final whatever firewalld's and netavark's own tables accept. Before them (filter - 10)
    # so the log line comes first.
    hook = "\t\ttype filter hook {} priority filter - 10; policy accept;\n\t\toifname {{ {} }} {}jump egress\n"
    return (
        f"# DCiaB lab: the offline proof (hack/lab/offline.py). Remove with: nft delete table inet {TABLE}\n"
        f"table inet {TABLE}\n"
        f"delete table inet {TABLE}\n"
        f"table inet {TABLE} {{\n"
        f"\tcounter {COUNTER} {{\n\t}}\n"
        + _set("lab4", "ipv4_addr", lab4) + _set("lab6", "ipv6_addr", lab6)
        + _set("dns4", "ipv4_addr", allow["dns4"]) + _set("dns6", "ipv6_addr", allow["dns6"])
        + "\tchain egress {\n"
        # Replies on connections made from outside (sshd and the services pod listen as root):
        # never the host's own reach for the internet.
        "\t\tct direction reply return\n"
        "\t\tip daddr @lab4 return\n"
        "\t\tip6 daddr @lab6 return\n"
        "\t\tip daddr @dns4 meta l4proto { tcp, udp } th dport 53 return\n"
        "\t\tip6 daddr @dns6 meta l4proto { tcp, udp } th dport 53 return\n"
        f'\t\tlimit rate 20/second burst 100 packets log prefix "{PREFIX}" flags skuid\n'
        f"\t\tcounter name {COUNTER}\n"
        "\t\treject with icmpx type admin-prohibited\n"
        "\t}\n"
        "\tchain output {\n" + hook.format("output", devs, "meta skuid 0 ").replace(
            "\t\toifname", "".join(_exempt(c) for c in exempt_cgroups) + "\t\toifname", 1) + "\t}\n"
        "\tchain forward {\n" + hook.format("forward", devs, "") + "\t}\n"
        "}\n"
    )


FIELD = re.compile(r"\b(IN|OUT|SRC|DST|PROTO|DPT|UID)=(\S*)")


def refusals(log_text):
    """(destination, port/proto, where) -> packets logged, from the kernel log's lines."""
    out = OrderedDict()
    for line in log_text.splitlines():
        if PREFIX.strip() not in line:
            continue
        f = dict(FIELD.findall(line))
        if "DST" not in f:
            continue
        proto = f.get("PROTO", "?").lower()
        port = f"port {f['DPT']}/{proto}" if f.get("DPT") else proto
        where = f"a container (via {f['IN']})" if f.get("IN") else \
            (f"the host, uid {f['UID']}" if f.get("UID") else "the host")
        key = (f["DST"], port, where)
        out[key] = out.get(key, 0) + 1
    return out


def _name(ip):
    try:
        r = subprocess.run(["getent", "hosts", ip], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    parts = r.stdout.split()
    return parts[1] if r.returncode == 0 and len(parts) > 1 else ""


def report(counter_json, log_text, names=True, local=False):
    """(exit code, lines to print). local: the cut was --local (a hosted runner, no lab)."""
    outside = "the job's own networks" if local else "the lab"
    try:
        doc = json.loads(counter_json)
        packets = next(o["counter"]["packets"] for o in doc["nftables"] if "counter" in o)
    except (ValueError, KeyError, StopIteration, TypeError):
        return 1, [f"offline: can't read the {COUNTER} counter of table inet {TABLE}: "
                   "the cut may be gone, so nothing is proven"]
    if packets == 0:
        return 0, [f"offline: nothing outside {outside} was reached for from the host's root processes "
                   "or its containers since the cut (0 packets refused)"]
    lines = [f"offline: {packets} packet(s) to destinations outside {outside} were refused since the cut"]
    found = refusals(log_text)
    for (dst, port, where), n in found.items():
        name = _name(dst) if names else ""
        lines.append(f"offline: {dst} {port}{f' ({name})' if name else ''} was reached for from {where} "
                     f"({n} logged)")
    if not found:
        lines.append(f"offline: no '{PREFIX.strip()}' kernel log lines since the cut, so the destinations "
                     "are unknown (journalctl -k on the runner)")
    return 1, lines


def main(argv):
    p = argparse.ArgumentParser(prog="offline.py", description=__doc__.strip().splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("rules")
    mode = r.add_mutually_exclusive_group(required=True)
    mode.add_argument("--network", help="the LAB_NETWORK file")
    mode.add_argument("--local", action="store_true", help="no lab: allow only --allow (a hosted runner)")
    r.add_argument("--allow", action="append", default=[], help="with --local: an address, range or CIDR to allow")
    r.add_argument("--exempt-cgroup", action="append", default=[],
                   help="with --local: a cgroup (path under /sys/fs/cgroup) whose root sockets aren't cut")
    r.add_argument("--uplink", action="append", default=[], help="an interface a default route uses")
    r.add_argument("--pve-url", default="", help="PVE_URL: its host is allowed (resolved first if a name)")
    r.add_argument("--resolver", action="append", default=[], help="a DNS server the host uses (port 53 only)")
    rp = sub.add_parser("report")
    rp.add_argument("--counter", required=True)
    rp.add_argument("--log", required=True)
    rp.add_argument("--no-names", action="store_true", help="don't look up the destinations' names")
    rp.add_argument("--local", action="store_true", help="the cut was --local: word it for the job's own networks")
    a = p.parse_args(argv)
    if a.cmd == "rules" and a.local:
        if a.pve_url or a.resolver:
            p.error("--local takes no --pve-url or --resolver")
        print(ruleset(local_allowlist(a.allow), a.uplink, a.exempt_cgroup), end="")
        return 0
    if a.cmd == "rules":
        if a.allow or a.exempt_cgroup:
            p.error("--allow and --exempt-cgroup go with --local; the lab's allowlist is LAB_NETWORK")
        with open(a.network) as f:
            network = yaml.safe_load(f)
        resolvers = []
        for x in a.resolver:
            found = _addr(x)
            if found and "/" not in found[1] and "-" not in found[1]:
                resolvers.append(found[1])
        print(ruleset(allowlist(network, a.pve_url, resolvers), a.uplink), end="")
        return 0
    with open(a.counter) as f:
        counter = f.read()
    with open(a.log) as f:
        log = f.read()
    rc, lines = report(counter, log, names=not a.no_names, local=a.local)
    for line in lines:
        print(line)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
