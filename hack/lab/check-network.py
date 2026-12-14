#!/usr/bin/env python3
"""Checks the lab's network settings (the repository variable LAB_NETWORK, written to a file by
.github/actions/lab-pve): every key the lab scripts read is there, with the type they expect.

  hack/lab/check-network.py FILE

A missing or mistyped key fails here, before a job creates anything, rather than as a KeyError
in whichever step reads it first. REQUIRED lists every key hack/lab/ reads (lab_get in the shell
scripts, site_config.py and cluster.sh's lab_values); tests/test_lab_workflows.py checks that.
"""
import ipaddress
import re
import sys

import yaml

# key path -> what it must be
REQUIRED = {
    "proxmox.node": str,
    "proxmox.storage": str,
    "proxmox.import_storage": str,
    "proxmox.bridge": str,
    "network.prefix": int,
    "network.gateway": "ip",
    "network.dns": "ips",
    "network.ntp": "strs",
    "vmid.template.first": int,
    "vmid.template.last": int,
    "vmid.test.first": int,
    "vmid.test.last": int,
    "vmid.templateReplace": int,      # #291: the exact token's fixture, never deleted
    "vmid.templateReplaceTest": int,  # #291: the replace token's fixture, replaced by replace-test runs
    "testVM.ip": "ip",
    "clusters.lab01.apiVIP": "ip",
    "clusters.lab01.nodeIPRange": str,
    "clusters.lab01.podCIDR": "cidr",
    "clusters.lab01.serviceCIDR": "cidr",
    "clusters.mgmt.apiVIP": "ip",
    "clusters.mgmt.nodeIPRange": str,
    "clusters.mgmt.podCIDR": "cidr",
    "clusters.mgmt.serviceCIDR": "cidr",
    "site.domain": str,
    "site.lbPool": str,
    "site.dnsServiceIPs": "ips",
    "site.infra.apiVIP": "ip",
    "site.infra.nodeIPRange": str,
    "site.infra.lbPool": str,
    "site.infra.podCIDR": "cidr",
    "site.infra.serviceCIDR": "cidr",
    "backup.site": "url",
    # The offline proof's own network (#421): MGMT on an isolated SDN VNet, where pve1 holds the
    # gateway (its API and the NFS export) and nothing routes out. hack/lab/README.md, "The lab".
    "offline.zone": str,
    "offline.vnet": str,
    "offline.prefix": int,
    "offline.gateway": "ip",
    "offline.pveURL": "https",
    "offline.runner": "ip",
    "offline.backupSite": "url",
    "offline.dnsServiceIPs": "ips",
    "offline.mgmt.apiVIP": "ip",
    "offline.mgmt.nodeIPRange": str,
    "offline.mgmt.lbPool": str,
    "offline.infra.apiVIP": "ip",
    "offline.infra.nodeIPRange": str,
    "offline.infra.lbPool": str,
}


def _ok(value, kind) -> bool:
    try:
        if kind is int:
            return isinstance(value, int) and not isinstance(value, bool)
        if kind is str:
            return isinstance(value, str) and value != ""
        if kind == "ip":
            return isinstance(value, str) and bool(ipaddress.ip_address(value))
        if kind == "cidr":
            return isinstance(value, str) and bool(ipaddress.ip_network(value))
        if kind == "ips":
            return isinstance(value, list) and bool(value) and all(_ok(v, "ip") for v in value)
        if kind == "strs":
            return isinstance(value, list) and bool(value) and all(_ok(v, str) for v in value)
        if kind == "https":
            return isinstance(value, str) and value.startswith("https://") and len(value) > len("https://")
        if kind == "url":
            return isinstance(value, str) and value.split("://", 1)[0] in ("nfs", "s3") and "://" in value
    except ValueError:
        return False
    raise AssertionError(kind)


def _get(doc, path):
    for k in path.split("."):
        doc = doc[k]
    return doc


def problems(doc) -> list:
    out = []
    for path, kind in REQUIRED.items():
        d = doc
        for k in path.split("."):
            if not isinstance(d, dict) or k not in d:
                out.append(f"{path}: missing")
                break
            d = d[k]
        else:
            if not _ok(d, kind):
                name = kind.__name__ if isinstance(kind, type) else kind
                out.append(f"{path}: {d!r} isn't a valid {name}")
    if out:
        return out
    # How the lab uses them: CI's VMIDs stay above hand-made ones (below 900) and its two ranges
    # don't overlap; lab01 and mgmt never run together, so they share one set of addresses.
    t0, t1 = _get(doc, "vmid.template.first"), _get(doc, "vmid.template.last")
    s0, s1 = _get(doc, "vmid.test.first"), _get(doc, "vmid.test.last")
    if not 900 <= t0 <= t1 < s0 <= s1 < 9900:
        out.append(f"vmid: template {t0}-{t1} and test {s0}-{s1} must be in order, apart, and within 900-9899")
    if _get(doc, "clusters.lab01") != _get(doc, "clusters.mgmt"):
        out.append("clusters: lab01 and mgmt must be the same addresses (they never run at the same time)")
    # The two fixtures may sit inside CI's template range: template.sh never hands them out.
    for key in ("vmid.templateReplace", "vmid.templateReplaceTest"):
        r = _get(doc, key)
        if not 900 <= r < 9900 or s0 <= r <= s1:
            out.append(f"{key}: {r} must be within 900-9899 and outside the test range {s0}-{s1}")
    if _get(doc, "vmid.templateReplace") == _get(doc, "vmid.templateReplaceTest"):
        out.append("vmid.templateReplaceTest: must differ from vmid.templateReplace (deleting a VM drops "
                   "its ACLs, so the exact token's fixture is never the one replaced)")
    out += _offline_problems(doc)
    return out


def _span(text):
    """An address or a-b range as (first, last), or None."""
    try:
        if "-" in text:
            lo, hi = (ipaddress.ip_address(x.strip()) for x in text.split("-", 1))
        else:
            lo = hi = ipaddress.ip_address(text.strip())
    except ValueError:
        return None
    return (lo, hi) if lo <= hi else None


def _offline_problems(doc) -> list:
    """The offline VNet is its own subnet, apart from the lab network, and holds every address
    the offline run uses: nothing there may need a route out."""
    out = []
    o = doc["offline"]
    subnet = ipaddress.ip_interface(f"{o['gateway']}/{o['prefix']}").network
    lab = ipaddress.ip_interface(f"{_get(doc, 'network.gateway')}/{_get(doc, 'network.prefix')}").network
    if not re.fullmatch(r"[a-z][a-z0-9]{0,7}", str(o["zone"])):
        out.append(f"offline.zone: {o['zone']!r} isn't a Proxmox VE SDN zone ID (a lowercase letter, then up to 7 "
                   "lowercase letters or digits)")
    if subnet.overlaps(lab):
        out.append(f"offline: {subnet} overlaps the lab network {lab}; the VNet must be a subnet of its own")
    hosts = {"offline.pveURL": o["pveURL"].split("://", 1)[1].split("/", 1)[0].rsplit(":", 1)[0].strip("[]"),
             "offline.backupSite": o["backupSite"].split("://", 1)[1].split(":", 1)[0].split("/", 1)[0]}
    spans = {"offline.runner": o["runner"], **hosts,
             **{f"offline.dnsServiceIPs[{i}]": a for i, a in enumerate(o["dnsServiceIPs"])},
             **{f"offline.{c}.{k}": o[c][k] for c in ("mgmt", "infra") for k in ("apiVIP", "nodeIPRange", "lbPool")}}
    for key, text in spans.items():
        span = _span(text)
        if span is None:
            out.append(f"{key}: {text!r} isn't an address or a first-last range")
        elif not (span[0] in subnet and span[1] in subnet):
            out.append(f"{key}: {text} is outside the offline VNet {subnet}")
    return out


def main(argv) -> int:
    if len(argv) != 2:
        print(__doc__.strip().splitlines()[2].strip(), file=sys.stderr)
        return 2
    try:
        with open(argv[1]) as f:
            doc = yaml.safe_load(f)
    except (OSError, yaml.YAMLError) as e:
        print(f"check-network: can't read {argv[1]}: {e}", file=sys.stderr)
        return 1
    found = problems(doc if isinstance(doc, dict) else {})
    for p in found:
        print(f"check-network: LAB_NETWORK {p}", file=sys.stderr)
    if found:
        return 1
    print(f"check-network: LAB_NETWORK has every key the lab scripts read ({len(REQUIRED)})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
