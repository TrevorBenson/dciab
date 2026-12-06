#!/usr/bin/env python3
"""The offline proof's network (#421): pve1's firewall keeps the offline VNet in, read from the
Proxmox API before the proof starts. hack/lab/mgmt.sh vnet fetches the answers; this file only
reads them.

    vnet_firewall.py --subnet CIDR --node NODE --vnet VNET --node-options FILE --node-rules FILE
                     [--cluster-options FILE|-] [--vnet-options FILE|-] [--vnet-rules FILE|-]

Each FILE is the "data" of one GET; "-" means the job's token was refused (HTTP 403) and the item
is a manual precondition (hack/lab/README.md, "The offline VNet"), printed as an Actions notice.

What closes the VNet is the host's forward chain, not the VNet's (hack/lab/README.md): the SDN
gateway forwards the VNet's packets by the host's routes, so they meet only the host rules. So:
  - /nodes/NODE/firewall/options: nftables 1 (the nftables backend; without it PVE 9 stays on
    iptables, where host forward rules don't apply) and the host firewall not disabled
  - /nodes/NODE/firewall/rules: an enabled forward DROP with source SUBNET and one with dest
    SUBNET, on every protocol, port and interface, and no enabled forward ACCEPT or security
    group before either that could match the subnet's packets
  - /cluster/firewall/options: enable 1 (nothing filters without it)
  - /cluster/sdn/vnets/VNET/firewall/options and rules: enable 1, policy_forward DROP, and the
    forward ACCEPT within SUBNET that lets the VNet's guests reach each other

Exits 1, naming each problem, when any readable item is wrong.
"""
import argparse
import ipaddress
import json
import sys

# A rule with any of these set doesn't cover every packet of the subnet.
NARROWING = ("proto", "dport", "sport", "macro", "iface", "icmp-type")


def _net(text):
    try:
        return ipaddress.ip_network(str(text).strip(), strict=False)
    except ValueError:
        return None


def _enabled(rule):
    return str(rule.get("enable", 0)) == "1"


def _is(rule, typ, action):
    return _enabled(rule) and rule.get("type") == typ and str(rule.get("action", "")).upper() == action


def _same(text, subnet):
    return bool(text) and _net(text) == subnet


def _may_match(text, subnet):
    """An empty field matches everything; a CIDR that overlaps the subnet may match it; an alias
    or ipset name can't be told apart here, so it may too."""
    if not text:
        return True
    n = _net(text)
    return n is None or n.overlaps(subnet)


def _ordered(rules):
    return sorted((r for r in rules or [] if isinstance(r, dict)), key=lambda r: int(r.get("pos", 0)))


def host_problems(options, rules, subnet, node):
    out = []
    options = options or {}
    if str(options.get("nftables", 0)) != "1":
        out.append(f"/nodes/{node}/firewall/options: nftables isn't 1 (the host firewall runs on iptables, "
                   "where the forward rules below don't apply; set nftables: 1 on the node's firewall options)")
    if str(options.get("enable", 1)) == "0":
        out.append(f"/nodes/{node}/firewall/options: enable is 0 (the host firewall is off)")
    rules = _ordered(rules)

    def find(src, dst):
        for i, r in enumerate(rules):
            if (_is(r, "forward", "DROP") and _same(r.get(src), subnet) and not r.get(dst)
                    and not any(r.get(k) for k in NARROWING)):
                return i
        return None

    for src, dst, what in (("source", "dest", f"FORWARD DROP -source {subnet}"),
                           ("dest", "source", f"FORWARD DROP -dest {subnet}")):
        i = find(src, dst)
        if i is None:
            out.append(f"/nodes/{node}/firewall/rules: no enabled {what} on every protocol, port and interface "
                       "(the SDN gateway routes the VNet's packets through the host's forward chain: without it "
                       "they leave pve1)")
            continue
        for r in rules[:i]:
            if _enabled(r) and r.get("type") == "group":
                # A security group's rules aren't in this answer: any of them may accept the subnet.
                out.append(f"/nodes/{node}/firewall/rules: security group {r.get('action')!r} at pos {r.get('pos')} "
                           f"comes before {what}, and its rules may match the VNet's packets (move the DROP first)")
            elif _is(r, "forward", "ACCEPT") and _may_match(r.get(src), subnet):
                out.append(f"/nodes/{node}/firewall/rules: forward ACCEPT at pos {r.get('pos')} "
                           f"(source {r.get('source') or 'any'}, dest {r.get('dest') or 'any'}) comes before {what} "
                           "and may match the VNet's packets")
    return out


def cluster_problems(options):
    if str((options or {}).get("enable", 0)) != "1":
        return ["/cluster/firewall/options: enable isn't 1 (the datacenter firewall is off, so no rule applies)"]
    return []


def vnet_problems(options, rules, subnet, vnet):
    out = []
    if options is not None:
        if str(options.get("enable", 0)) != "1":
            out.append(f"/cluster/sdn/vnets/{vnet}/firewall/options: enable isn't 1")
        if str(options.get("policy_forward", "")).upper() != "DROP":
            out.append(f"/cluster/sdn/vnets/{vnet}/firewall/options: policy_forward is "
                       f"{options.get('policy_forward', 'unset')}, not DROP")
    if rules is not None and not any(_is(r, "forward", "ACCEPT") and _same(r.get("source"), subnet)
                                     and _same(r.get("dest"), subnet) for r in _ordered(rules)):
        out.append(f"/cluster/sdn/vnets/{vnet}/firewall/rules: no enabled forward ACCEPT -source {subnet} -dest {subnet} "
                   "(with policy_forward DROP the VNet's guests, the runner included, can't reach each other)")
    return out


def _read(path):
    if path == "-":
        return None
    with open(path) as f:
        return json.load(f)


def main(argv) -> int:
    p = argparse.ArgumentParser(prog="vnet_firewall.py")
    p.add_argument("--subnet", required=True)
    p.add_argument("--node", required=True)
    p.add_argument("--vnet", required=True)
    p.add_argument("--node-options", required=True)
    p.add_argument("--node-rules", required=True)
    p.add_argument("--cluster-options", default="-")
    p.add_argument("--vnet-options", default="-")
    p.add_argument("--vnet-rules", default="-")
    a = p.parse_args(argv)
    subnet = _net(a.subnet)
    if subnet is None:
        print(f"vnet: {a.subnet!r} isn't a CIDR", file=sys.stderr)
        return 2
    try:
        node_options, node_rules = _read(a.node_options), _read(a.node_rules)
        cluster, vopts, vrules = _read(a.cluster_options), _read(a.vnet_options), _read(a.vnet_rules)
    except (OSError, ValueError) as e:
        print(f"vnet: can't read the firewall answers ({e})", file=sys.stderr)
        return 1
    if node_options is None or node_rules is None:
        print(f"vnet: the host firewall of {a.node} must be readable (Sys.Audit on /nodes/{a.node})", file=sys.stderr)
        return 1
    found = host_problems(node_options, node_rules, subnet, a.node)
    unread = []
    if cluster is None:
        unread.append("the datacenter firewall is enabled (/cluster/firewall/options: needs Sys.Audit on /)")
    else:
        found += cluster_problems(cluster)
    if vopts is None or vrules is None:
        unread.append(f"VNet {a.vnet}'s firewall (enable 1, policy_forward DROP, forward ACCEPT within {subnet}: "
                      f"needs SDN.Audit on the VNet)")
    found += vnet_problems(vopts, vrules, subnet, a.vnet) if (vopts is not None or vrules is not None) else []
    for f in found:
        print(f"vnet: {f}", file=sys.stderr)
    for u in unread:
        print(f"::notice::vnet: this job's token can't read whether {u}: a manual precondition "
              "(hack/lab/README.md, \"The offline VNet\"); MGMT's egress check still tests it from a node")
    if found:
        print(f"vnet: pve1's firewall doesn't keep {subnet} in (above): the offline proof would prove nothing",
              file=sys.stderr)
        return 1
    print(f"vnet: {a.node}'s host firewall drops forwarding from and to {subnet} (nftables)"
          + ("" if cluster is None else "; the datacenter firewall is on")
          + ("" if vopts is None else f"; VNet {a.vnet}'s firewall drops forwarding but within the subnet"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
