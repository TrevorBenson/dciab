#!/usr/bin/env python3
"""Checks the lab's network settings (the repository variable LAB_NETWORK, written to a file by
.github/actions/lab-pve): every key the lab scripts read is there, with the type they expect.

  hack/lab/check-network.py FILE

A missing or mistyped key fails here, before a job creates anything, rather than as a KeyError
in whichever step reads it first. REQUIRED lists every key hack/lab/ reads (lab_get in the shell
scripts, site_config.py and cluster.sh's lab_values); tests/test_lab_workflows.py checks that.
"""
import ipaddress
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
