#!/usr/bin/env python3
"""The lab's site config (dciab.yaml): examples/proxmox.yaml with handoff/lab/network.yaml's
lab filled in. One builder for every lab run that gives dciab a site config:

    site_config.py mgmt --template-id N --address A --interface I --admin-key PUB --recipient R [--recipient R]
        hack/lab/mgmt.sh config: dciab seed and dciab mgmt. Adds the bootstrap's age recipients,
        MGMT's size (3 control plane nodes, no workers) and a site OIDC issuer.
    site_config.py templates --template-id N --address A --interface I --admin-key PUB
        hack/lab/template.sh dciab: dciab templates, with the publisher token as templateImport.

Environment: PVE_URL, PVE_TLS_FINGERPRINT, CAPMOX_TOKEN_ID; PVE_TOKEN_ID for templates;
LAB_NETWORK (default handoff/lab/network.yaml). The token secrets never appear: the config
names the environment variables dciab reads them from (DCIAB_PVE_TOKEN, DCIAB_TEMPLATE_TOKEN).
Prints the YAML on stdout.
"""
import argparse
import os
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent


def env(name):
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"site_config: {name} is not set")
    return value


def build(purpose, template_id, address, interface, admin_key, recipients=()):
    n = yaml.safe_load(Path(os.environ.get("LAB_NETWORK") or ROOT / "handoff/lab/network.yaml").read_text())
    c = yaml.safe_load((ROOT / "examples/proxmox.yaml").read_text())
    s, px, net, site, m = c["spec"], c["spec"]["platform"]["proxmox"], n["network"], n["site"], n["clusters"]["mgmt"]
    node = n["proxmox"]["node"]
    px.update(url=env("PVE_URL"), tlsFingerprint=env("PVE_TLS_FINGERPRINT"), nodes=[node], templateNode=node,
              templateID=int(template_id), storage=n["proxmox"]["storage"], bridge=n["proxmox"]["bridge"])
    px.pop("vlanTag", None)
    # CAPMOX's token is the only credential dciab seed and mgmt get (task 0008).
    px["credentials"] = {"tokenID": env("CAPMOX_TOKEN_ID"), "tokenSecret": {"env": "DCIAB_PVE_TOKEN"}}
    if purpose == "templates":
        px["templateImport"] = {"credentials": {"tokenID": env("PVE_TOKEN_ID"),
                                                "tokenSecret": {"env": "DCIAB_TEMPLATE_TOKEN"}}}
    s["bootstrap"].update(interface=interface, address=address, managementVLAN="untagged")
    if purpose == "mgmt":
        s["bootstrap"]["recipients"] = list(recipients)
    s["network"].update(domain=site["domain"], upstreamResolvers=net["dns"], dnsServiceIPs=site["dnsServiceIPs"])
    s["network"].pop("isolated", None)
    s["network"].pop("storage", None)
    s["network"]["nodes"] = {"cidr": ".".join(net["gateway"].split(".")[:3]) + ".0/%d" % net["prefix"],
                             "gateway": net["gateway"], "vlan": 1}
    s["time"] = {"servedBy": "site", "servers": net["ntp"]}
    s["failureDomains"] = {"domains": [{"name": node, "proxmox": {"node": node}}],
                           "notHighlyAvailable": {"reason": "the lab has one Proxmox node"}}
    s["clusters"]["mgmt"].update(apiVIP=m["apiVIP"], nodeIPRange=m["nodeIPRange"], lbPool=site["lbPool"],
                                 podCIDR=m["podCIDR"], serviceCIDR=m["serviceCIDR"])
    if purpose == "mgmt":
        s["clusters"]["mgmt"].update(controlPlane={"replicas": 3, "cpu": 2, "memoryGiB": 4, "diskGiB": 25},
                                     workerPools=[])
    i = s["clusters"]["infra"]
    i.update(apiVIP=site["infra"]["apiVIP"], nodeIPRange=site["infra"]["nodeIPRange"], lbPool=site["infra"]["lbPool"],
             podCIDR=site["infra"]["podCIDR"], serviceCIDR=site["infra"]["serviceCIDR"])
    i.pop("storageIPRanges", None)
    s["pki"] = {"mode": "generate-root", "commonName": "DCiaB lab root CA"}
    s["identity"]["initialAdmins"] = [{"username": "ci", "email": "ci@lab.invalid", "sshPublicKey": admin_key}]
    # INFRA's block storage (INFRA isn't built here): Longhorn needs no token of its own. MGMT
    # gets none (ADR 0008, decision 4a); mgmt.sh checks verifies that.
    s["storage"] = {"block": {"provider": "longhorn", "longhorn": {"replicaCount": 2}}}
    if purpose == "mgmt":
        # MGMT's API trusts a site OIDC issuer (provider external, ADR 0008 decision 3), so
        # mgmt.sh checks can verify the AuthenticationConfiguration on a real API server and the
        # role bindings. Nothing answers at the issuer's URL: the API server must load the file
        # and keep serving anyway.
        s["identity"].update(provider="external", consumers=["kubernetes"], roles={"viewer": "dciab-lab-viewers"},
                             external={"issuer": "https://sso.lab.invalid/realms/dciab",
                                       "claims": {"username": "preferred_username", "groups": "groups"},
                                       "clients": {"kubernetes": {"clientID": "dciab-lab"}}})
    s["backup"]["targets"]["site"] = {"url": "nfs://%s:/exports/longhorn" % net["gateway"]}
    return c


def main(argv):
    p = argparse.ArgumentParser(prog="site_config.py", description="The lab's site config, on stdout.")
    p.add_argument("purpose", choices=["mgmt", "templates"])
    p.add_argument("--template-id", required=True, type=int)
    p.add_argument("--address", required=True, help="the bootstrap host's address on the node network")
    p.add_argument("--interface", required=True, help="the bootstrap host's interface on the node network")
    p.add_argument("--admin-key", required=True, help="the initial admin's SSH public key")
    p.add_argument("--recipient", action="append", default=[], help="an age recipient (mgmt: at least one)")
    a = p.parse_args(argv)
    if a.purpose == "mgmt" and not a.recipient:
        p.error("mgmt needs at least one --recipient")
    if a.purpose == "templates" and a.recipient:
        p.error("templates takes no --recipient")
    c = build(a.purpose, a.template_id, a.address, a.interface, a.admin_key, a.recipient)
    print(yaml.safe_dump(c, sort_keys=False))


if __name__ == "__main__":
    main(sys.argv[1:])
