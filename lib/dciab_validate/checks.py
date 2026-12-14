"""Semantic checks that a schema can't express: address plans, references, secrets, counts.

These run only on a document that already passed the schema, so required fields exist
and have the right types.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path as FsPath
from typing import Dict, List, Optional, Tuple

import dciab_backup as bk
import dciab_dns
import dciab_identity as idp
import dciab_storage as st
from dciab_cluster.values import place_pools, usable_domains

from . import netutil as nu
from . import pending
from .findings import ERROR, WARNING, Finding, Path, format_path

SECRET_KEYS = {"password", "rootPassword", "tokenSecret", "backupCredentials", "certificate", "key", "chain", "caBundle",
               "credentials", "readCredentials", "clientSecret", "bindPassword"}
RESERVED_CLUSTER_NAMES = {"mgmt", "infra"}
# CAs below an imported intermediate: OpenBao's SPIFFE intermediate, the SPIRE root CA and
# each child SPIRE CA (ADR 0004 and ADR 0005).
PKI_MIN_PATH_LEN = 3
ONE_YEAR_SECONDS = 365 * 24 * 3600
# A MachineDeployment's name ends up in its machines' host names, <cluster>-<md>-<5>-<5>,
# which must fit a 63-character DNS label with a 20-character cluster name.
MAX_MD_NAME = 30
# The ClusterClasses' authentication variable takes at most this many issuers.
MAX_TIER_ISSUERS = 4
# How the note for a host held_is_pending lets through starts (dciab_services.cli._load prints it).
DEFERRED = "proxmox: deferred: "


@dataclass
class Claim:
    """An address or range that one field reserves inside one network."""

    path: Path
    text: str
    span: nu.Span


class Checker:
    def __init__(self, doc: dict, config_path: FsPath, root: FsPath, state: Optional[FsPath] = None,
                 held_is_pending: bool = False):
        """held_is_pending: for the steps that run before or around dciab hypervisors (services,
        hypervisors itself). A host it held on signs of an install (its held marker), or whose
        Proxmox VE ran before DCiaB (a record with no install ISO), needs its token and
        tlsFingerprint given by hand or a --reinstall, which those steps make possible: there
        the missing token and tlsFingerprint are a note, not an error. validate, templates,
        seed and cluster-values (mgmt) keep the error: they need both."""
        self.doc = doc
        self.held_is_pending = held_is_pending
        self._deferred_noted = False
        self.spec = doc["spec"]
        self.config_path = config_path
        self.config_dir = config_path.resolve().parent
        self.root = root
        # The state folder, for the install records (pending): --state, else the default.
        self.state = state if state is not None else pending.default_state(config_path)
        self._api: Optional[pending.ApiState] = None
        self.findings: List[Finding] = []
        self.notes: List[str] = []
        self._node_net = None
        self._node_claims: List[Claim] = []

    def api_state(self) -> pending.ApiState:
        """Where the Proxmox VE API stands (Proxmox platforms only)."""
        if self._api is None:
            self._api = pending.proxmox_api(self.spec, self.state)
        return self._api

    def _deferred(self, api: pending.ApiState) -> bool:
        """A host held_is_pending lets through: held on signs of an install, or set up before DCiaB."""
        return self.held_is_pending and (api.held or api.foreign)

    def _note_deferred(self, api: pending.ApiState) -> None:
        if self._deferred_noted:
            return
        self._deferred_noted = True
        why = (f"dciab hypervisors held {api.name} ({api.held_why}; {self.state}/installs/{api.name}.held)"
               if api.held else f"{api.name}'s Proxmox VE ran before DCiaB (its install record names no install ISO)")
        self.notes.append(f"{DEFERRED}{why}, so DCiaB creates no Proxmox token and pins no certificate there. This "
                          f"step goes on, but dciab validate and the later steps refuse the config until the token "
                          f"and tlsFingerprint are given (docs/PROXMOX.md) or {api.name} is reinstalled (dciab "
                          f"hypervisors --reinstall {api.name})")

    # -- helpers ---------------------------------------------------------------

    def error(self, path: Path, found: str, fix: str) -> None:
        self.findings.append(Finding(ERROR, path, found, fix))

    def warn(self, path: Path, found: str, fix: str) -> None:
        self.findings.append(Finding(WARNING, path, found, fix))

    def _parse_span(self, path: Path, text: str, kind: str) -> Optional[nu.Span]:
        try:
            return nu.span_of_range(text) if kind == "range" else nu.span_of_ip(text)
        except nu.NetError as exc:
            self.error(path, text, f"fix the value: {exc}")
            return None

    def _parse_net(self, path: Path, text: str):
        try:
            return nu.net(text)
        except nu.NetError as exc:
            self.error(path, text, f"fix the value: {exc}")
            return None

    # -- entry -----------------------------------------------------------------

    def run(self) -> Tuple[List[Finding], List[str]]:
        self.check_bundle_version()
        self.check_bundle_lock()
        self.check_secrets(self.spec, ("spec",))
        self.check_proxmox_api()
        self.check_proxmox_scheduler()
        self.check_platform_and_classes()
        self.check_names()
        self.check_addresses()
        self.check_cidrs()
        self.check_baremetal()
        self.check_bootstrap_notes()
        self.check_resolvers()
        self.check_time()
        self.check_hypervisors()
        self.check_dhcp()
        self.check_ipam()
        self.check_failure_domains()
        self.check_storage_networks()
        self.check_storage()
        self.check_backup()
        self.check_resilience()
        self.check_template_version()
        self.check_pki_intermediate()
        self.check_identity()
        return self.findings, self.notes

    # -- individual checks -------------------------------------------------------

    def check_bundle_version(self) -> None:
        version_file = self.root / "VERSION"
        want = self.spec["bundleVersion"]
        if not version_file.is_file():
            self.error(("spec", "bundleVersion"), want,
                       f"run validate from an unpacked archive; {version_file} is missing")
            return
        have = version_file.read_text(encoding="utf-8").strip()
        if want != have:
            self.error(("spec", "bundleVersion"), want,
                       f"set it to {have}, the version of this archive (or use the archive for {want})")

    def check_bundle_lock(self) -> None:
        """The config's Kubernetes version must be the one this archive ships."""
        lock_file = self.root / "bundle.lock"
        path = ("spec", "kubernetes", "version")
        want = self.spec["kubernetes"]["version"]
        if not lock_file.is_file():
            self.error(path, want, f"run validate from an unpacked archive; {lock_file} is missing")
            return
        import yaml  # imported here so the module loads even where only the CLI checks run

        lock = yaml.safe_load(lock_file.read_text(encoding="utf-8"))
        have = lock["kubernetes"]["version"]
        if want != have:
            self.error(path, want, f"use {have}: this archive's node images and ClusterClasses are built for it")
        plat = self.spec["platform"]
        if plat["type"] == "proxmox":
            px = plat["proxmox"]
            if px["templateNode"] not in px["nodes"]:
                self.error(("spec", "platform", "proxmox", "templateNode"), px["templateNode"],
                           "use one of spec.platform.proxmox.nodes: " + ", ".join(px["nodes"]))

    def check_secrets(self, node, path: Path) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                p = path + (key,)
                if key in SECRET_KEYS and isinstance(value, dict) and len(value) == 1 and set(value) <= {"file", "env"}:
                    self._check_secret_ref(p, value)
                else:
                    self.check_secrets(value, p)
        elif isinstance(node, list):
            for i, value in enumerate(node):
                self.check_secrets(value, path + (i,))

    def check_proxmox_scheduler(self) -> None:
        """memoryAdjustment 0 turns CAPMOX's memory check off: a warning, since nothing then
        stops machines from being placed on a node with no memory left for them."""
        if self.spec["platform"]["type"] != "proxmox":
            return
        if self.spec["platform"]["proxmox"].get("memoryAdjustment") == 0:
            self.warn(("spec", "platform", "proxmox", "memoryAdjustment"),
                      "0: CAPMOX's memory check is off",
                      "CAPMOX then places a machine on a node however much memory the VMs there already have, "
                      "so a full node fails at boot or swaps instead of at scheduling. Prefer a percentage that "
                      "matches the nodes' real overcommit, such as 200 with ballooning (docs/PROXMOX.md)")

    def check_proxmox_api(self) -> None:
        """tlsFingerprint: required, except for a Proxmox VE that spec.hypervisors installs
        (pending, then the certificate its install record pins)."""
        if self.spec["platform"]["type"] != "proxmox":
            return
        px = self.spec["platform"]["proxmox"]
        imp = (px.get("templateImport") or {}).get("credentials")
        if imp and imp["tokenID"] == px["credentials"]["tokenID"]:
            self.error(("spec", "platform", "proxmox", "templateImport", "credentials", "tokenID"),
                       f"{imp['tokenID']}, CAPMOX's token",
                       "give dciab templates a token of its own (docs/PROXMOX.md): CAPMOX's token never imports templates")
        api = self.api_state()
        if api.host is not None:
            # post writes the token where tokenSecret points: never over a file it must not touch.
            _, why, refused = pending.token_home(self.doc, self.config_path)
            if refused and not any(f.path == pending.TOKEN_PATH + ("file",) for f in self.findings):
                self.error(pending.TOKEN_PATH + ("file",), why,
                           "point tokenSecret at a file of its own, under ./secrets/ (dciab hypervisors' post "
                           "writes the token there)")
        if px.get("tlsFingerprint"):
            return
        if api.host is None:
            self.error(pending.FINGERPRINT_PATH, "not set",
                       "set it to the Proxmox API certificate's fingerprint (SHA-256): it can be left out only when "
                       "platform.proxmox.url names a host spec.hypervisors installs that is one of "
                       "platform.proxmox.nodes")
        elif api.unreadable:
            self.error(pending.FINGERPRINT_PATH,
                       f"not set, and {api.name}'s install record ({self.state}/installs/{api.name}.json) can't be read",
                       "run as root (the state folder is root-only) with --state naming the steps' state folder, "
                       "repair the record, or set tlsFingerprint")
        elif self._deferred(api) and not api.fingerprint:
            self._note_deferred(api)
        elif api.foreign and not self.held_is_pending:
            self.error(pending.FINGERPRINT_PATH,
                       f"not set, and {api.name} wasn't installed by DCiaB (its Proxmox VE already ran: its install "
                       "record names no install ISO), so dciab hypervisors pins no certificate for it",
                       "set it to the Proxmox API certificate's fingerprint (SHA-256), and create the CAPMOX token "
                       "as docs/PROXMOX.md says")
        elif api.held and not self.held_is_pending:
            self.error(pending.FINGERPRINT_PATH,
                       f"not set, and dciab hypervisors held {api.name} ({api.held_why}; {self.state}/installs/"
                       f"{api.name}.held), so it installs nothing there and pins no certificate for it",
                       "set it to the Proxmox API certificate's fingerprint (SHA-256), and create the CAPMOX token "
                       f"as docs/PROXMOX.md says; or, if {api.name} may be wiped, run dciab hypervisors --reinstall "
                       f"{api.name}")
        elif api.fingerprint:
            self.notes.append(f"proxmox: tlsFingerprint isn't set, so the Proxmox API on {api.name} is trusted by the "
                              f"certificate dciab hypervisors pinned in its install record ({api.fingerprint})")
        elif api.pending:
            self.notes.append(f"proxmox: pending: the Proxmox API's certificate on {api.name}: dciab hypervisors pins it "
                              f"in the host's install record when it sets the host up ({self.state}/installs/"
                              f"{api.name}.json); tlsFingerprint may stay unset{pending.held_hint(api)}")
        else:
            self.error(pending.FINGERPRINT_PATH,
                       f"not set, and {api.name}'s install record ({self.state}/installs/{api.name}.json) says post is "
                       "done but pins no API certificate (an older dciab hypervisors, or an install that didn't end "
                       "installed)",
                       "set tlsFingerprint to the Proxmox API certificate's fingerprint (SHA-256), or run dciab "
                       "hypervisors again so its post pins it")

    def _token_pending(self, ref: dict) -> bool:
        """The CAPMOX token doesn't exist yet and dciab hypervisors will create it: a note, not
        an error (#276)."""
        api = self.api_state() if self.spec["platform"]["type"] == "proxmox" else None
        if api is None or not (api.pending or self._deferred(api)):
            return False
        if "env" in ref:
            if os.environ.get(ref["env"]):
                return False
            where = (f"environment variable {ref['env']}, which post can't set: open the token's sealed copy "
                     f"({self.state}/proxmox/{api.name}.token.age) into it once post has run")
        else:
            raw = ref["file"]
            target = FsPath(raw) if os.path.isabs(raw) else self.config_dir / raw
            if target.is_file() and target.stat().st_size > 0:
                return False
            where = f"file {raw}, which dciab hypervisors' post-install writes"
        if self._deferred(api):
            self._note_deferred(api)
            return True
        self.notes.append(f"proxmox: pending: the CAPMOX token (spec.platform.proxmox.credentials.tokenSecret, {where}): "
                          f"dciab hypervisors creates it once it has installed {api.name}{pending.held_hint(api)}")
        return True

    def _check_secret_ref(self, path: Path, ref: dict) -> None:
        if path == pending.TOKEN_PATH and self._token_pending(ref):
            return
        if "env" in ref:
            var = ref["env"]
            if not os.environ.get(var):
                self.error(path + ("env",), f"environment variable {var} is not set or empty",
                           f"export {var} before running dciab, or use {{file: <path>}}")
            return
        raw = ref["file"]
        target = FsPath(raw) if os.path.isabs(raw) else self.config_dir / raw
        if os.path.realpath(target) == os.path.realpath(self.config_path):
            self.error(path + ("file",), f"{raw} is the config file itself", "point at a file that holds only the secret")
            return
        if not target.exists():
            fix = "create the file, or correct the path; relative paths start at the config file's folder"
            if path == pending.TOKEN_PATH and self.api_state().unreadable:
                name = self.api_state().name
                fix = (f"{name}'s install record ({self.state}/installs/{name}.json) can't be read, so nothing says "
                       "whether dciab hypervisors has created the token yet: run as root with --state naming the "
                       "steps' state folder, or repair the record")
            elif path == pending.TOKEN_PATH and self.api_state().foreign:
                fix = (f"{self.api_state().name}'s Proxmox VE ran before DCiaB, so dciab hypervisors creates no token "
                       "there: create it as docs/PROXMOX.md says and write its secret into this file")
            elif path == pending.TOKEN_PATH and self.api_state().held:
                name = self.api_state().name
                fix = (f"dciab hypervisors held {name} ({self.api_state().held_why}), so it creates no token there: "
                       "create it as docs/PROXMOX.md says and write its secret into this file; or, if "
                       f"{name} may be wiped, run dciab hypervisors --reinstall {name}")
            elif path == pending.TOKEN_PATH and self.api_state().host is not None:
                name = self.api_state().name
                fix = (f"dciab hypervisors' post-install wrote it when it created the token on {name}; open its "
                       f"sealed copy ({self.state}/proxmox/{name}.token.age) into it with age (docs/TROUBLESHOOTING.md)")
            self.error(path + ("file",), f"{raw}: no such file (looked at {target})", fix)
            return
        if not target.is_file():
            self.error(path + ("file",), f"{raw} is not a regular file", "point at a file that holds the secret")
            return
        if target.stat().st_size == 0:
            self.error(path + ("file",), f"{raw} is empty", "write the secret into the file")
            return
        mode = target.stat().st_mode
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            self.warn(path + ("file",), f"{raw} is readable by group or others (mode {oct(mode & 0o777)})",
                      f"chmod 600 {target}")

    def check_platform_and_classes(self) -> None:
        ptype = self.spec["platform"]["type"]
        metal = self.spec["baremetal"]["enabled"]
        for i, wc in enumerate(self.spec.get("workloadClusters", [])):
            cls = wc["class"]
            p = ("spec", "workloadClusters", i, "class")
            if cls in ("vsphere", "proxmox") and cls != ptype:
                self.error(p, cls, f"use class: {ptype} (this site's platform.type) or class: metal3")
            if cls == "metal3" and not metal:
                self.error(p, "metal3 while spec.baremetal.enabled is false",
                           "set spec.baremetal.enabled: true and describe the hosts, or use a VM class")

    def check_names(self) -> None:
        seen: Dict[str, Path] = {}
        for i, wc in enumerate(self.spec.get("workloadClusters", [])):
            p = ("spec", "workloadClusters", i, "name")
            name = wc["name"]
            if name in RESERVED_CLUSTER_NAMES:
                self.error(p, name, "choose another name; mgmt and infra are the platform clusters")
            elif name in seen:
                self.error(p, name, f"choose a unique name; {format_path(seen[name])} already uses it")
            else:
                seen[name] = p
        for cpath, cluster in self._clusters():
            pools: Dict[str, int] = {}
            for j, pool in enumerate(cluster.get("workerPools", [])):
                if pool["name"] in pools:
                    self.error(cpath + ("workerPools", j, "name"), pool["name"],
                               f"choose a unique pool name; workerPools[{pools[pool['name']]}] already uses it")
                else:
                    pools[pool["name"]] = j

    def _clusters(self):
        yield ("spec", "clusters", "mgmt"), self.spec["clusters"]["mgmt"]
        yield ("spec", "clusters", "infra"), self.spec["clusters"]["infra"]
        for i, wc in enumerate(self.spec.get("workloadClusters", [])):
            yield ("spec", "workloadClusters", i), wc

    def _vm_clusters(self):
        for cpath, c in self._clusters():
            if c.get("class", "vm") != "metal3":
                yield cpath, c

    def _metal_networks(self) -> Dict[str, dict]:
        if not self.spec["baremetal"]["enabled"]:
            return {}
        return {n["name"]: n for n in self.spec["baremetal"]["networks"]}

    def check_addresses(self) -> None:
        """Every address and range sits inside its network and no two of them overlap."""
        nodes = self.spec["network"]["nodes"]
        node_net = self._parse_net(("spec", "network", "nodes", "cidr"), nodes["cidr"])
        claims: Dict[str, List[Claim]] = {"nodes": []}
        nets = {"nodes": (node_net, ("spec", "network", "nodes", "cidr"))}
        for name, n in self._metal_networks().items():
            idx = self.spec["baremetal"]["networks"].index(n)
            npath = ("spec", "baremetal", "networks", idx)
            nets[name] = (self._parse_net(npath + ("cidr",), n["cidr"]), npath + ("cidr",))
            claims[name] = []
            self._claim(claims[name], npath + ("gateway",), n["gateway"], "ip")

        net_spec = self.spec["network"]
        self._claim(claims["nodes"], ("spec", "network", "nodes", "gateway"), nodes["gateway"], "ip")
        self._claim(claims["nodes"], ("spec", "bootstrap", "address"), self.spec["bootstrap"]["address"], "ip")
        for i, a in enumerate(net_spec.get("dnsServiceIPs", [])):
            self._claim(claims["nodes"], ("spec", "network", "dnsServiceIPs", i), a, "ip")
        self._claim_site_resolvers(claims["nodes"], nodes["cidr"])

        for cpath, c in self._clusters():
            if c.get("class") == "metal3":
                cp_net = c["controlPlane"]["network"]
                if cp_net not in claims:
                    continue  # reported by check_baremetal
                self._claim(claims[cp_net], cpath + ("apiVIP",), c["apiVIP"], "ip")
                self._claim(claims[cp_net], cpath + ("lbPool",), c["lbPool"], "range")
                for role_path, role in self._metal_roles(cpath, c):
                    if role["network"] in claims:
                        self._claim(claims[role["network"]], role_path + ("nodeIPRange",), role["nodeIPRange"], "range")
            else:
                self._claim(claims["nodes"], cpath + ("apiVIP",), c["apiVIP"], "ip")
                self._claim(claims["nodes"], cpath + ("nodeIPRange",), c["nodeIPRange"], "range")
                self._claim(claims["nodes"], cpath + ("lbPool",), c["lbPool"], "range")
                self._check_vm_range_size(cpath, c)

        # After the clusters, so an overlap is reported on the hypervisor address.
        for i, h in enumerate(self.spec.get("hypervisors", {}).get("hosts", [])):
            self._claim(claims["nodes"], ("spec", "hypervisors", "hosts", i, "address"), h["address"], "ip")

        # check_dhcp compares its ranges and reservations with these.
        self._node_net, self._node_claims = node_net, list(claims["nodes"])
        for name, items in claims.items():
            n, npath = nets[name]
            if n is None:
                continue
            usable = nu.usable_hosts(n)
            for cl in items:
                if not nu.within(cl.span, usable):
                    self.error(cl.path, f"{cl.text}, outside {format_path(npath)} ({n})",
                               f"choose usable addresses inside {n}")
            for a_i, a in enumerate(items):
                for b in items[a_i + 1:]:
                    if nu.overlaps(a.span, b.span):
                        self.error(b.path, f"{b.text}, which overlaps {format_path(a.path)} ({a.text})",
                                   f"choose addresses in {n} that no other field uses")

        if self.spec["baremetal"]["enabled"]:
            ironic_path = ("spec", "baremetal", "ironicIP")
            ironic = self._parse_span(ironic_path, self.spec["baremetal"]["ironicIP"], "ip")
            pool_text = self.spec["clusters"]["mgmt"]["lbPool"]
            pool = self._parse_span(("spec", "clusters", "mgmt", "lbPool"), pool_text, "range")
            if ironic and pool and not nu.within(ironic, pool):
                self.error(ironic_path, f"{self.spec['baremetal']['ironicIP']}, outside spec.clusters.mgmt.lbPool ({pool_text})",
                           "choose an address inside spec.clusters.mgmt.lbPool; Ironic gets a fixed LoadBalancer IP on MGMT")

        if node_net is not None and net_spec["loadBalancer"]["mode"] == "bgp":
            for i, peer in enumerate(net_spec["loadBalancer"]["bgp"]["peers"]):
                p = ("spec", "network", "loadBalancer", "bgp", "peers", i, "address")
                span = self._parse_span(p, peer["address"], "ip")
                if span and not nu.within(span, nu.span_of_net(node_net)):
                    self.warn(p, f"{peer['address']}, outside the node network {node_net}",
                              "peers are usually on the node network; check that nodes can reach this peer")

    def _claim_site_resolvers(self, bucket: List[Claim], cidr: str) -> None:
        """The site's resolvers (spec.dns.servedBy site) that sit in the node network: no node,
        VIP, pool or DCiaB address may take them."""
        if not dciab_dns.site_dns(self.spec):
            return
        for i, s in enumerate(self.spec["dns"]["servers"]):
            try:
                inside = nu.within(nu.span_of_ip(s), nu.span_of_net(nu.net(cidr)))
            except nu.NetError:
                continue
            if inside:
                self._claim(bucket, ("spec", "dns", "servers", i), s, "ip")

    def _claim(self, bucket: List[Claim], path: Path, text: str, kind: str) -> None:
        span = self._parse_span(path, text, kind)
        if span is not None:
            bucket.append(Claim(path, text, span))

    def _check_vm_range_size(self, cpath: Path, c: dict) -> None:
        try:
            have = nu.size(nu.span_of_range(c["nodeIPRange"]))
        except nu.NetError:
            return
        need = c["controlPlane"]["replicas"] + sum(p["replicas"] for p in c["workerPools"]) + 1
        if have < need:
            self.error(cpath + ("nodeIPRange",), f"{c['nodeIPRange']} holds {have} addresses",
                       f"widen it to at least {need}: every node plus one spare for rolling updates")

    def _metal_roles(self, cpath: Path, c: dict):
        yield cpath + ("controlPlane",), c["controlPlane"]
        for j, pool in enumerate(c["workerPools"]):
            yield cpath + ("workerPools", j), pool

    def check_cidrs(self) -> None:
        nets = []
        nets.append((("spec", "network", "nodes", "cidr"), self.spec["network"]["nodes"]["cidr"]))
        for cpath, c in self._clusters():
            nets.append((cpath + ("podCIDR",), c["podCIDR"]))
            nets.append((cpath + ("serviceCIDR",), c["serviceCIDR"]))
            pod = self._parse_net(cpath + ("podCIDR",), c["podCIDR"])
            svc = self._parse_net(cpath + ("serviceCIDR",), c["serviceCIDR"])
            if pod is not None and pod.prefixlen > 22:
                self.error(cpath + ("podCIDR",), c["podCIDR"],
                           "use /22 or larger: Cilium gives each node a /24 from this range")
            if svc is not None and svc.prefixlen < 12:
                self.error(cpath + ("serviceCIDR",), c["serviceCIDR"],
                           "use /12 or smaller: the Kubernetes API server rejects a larger service range")
        for i, n in enumerate(self.spec["network"].get("storage", [])):
            nets.append((("spec", "network", "storage", i, "cidr"), n["cidr"]))
        if self.spec["baremetal"]["enabled"]:
            for i, n in enumerate(self.spec["baremetal"]["networks"]):
                nets.append((("spec", "baremetal", "networks", i, "cidr"), n["cidr"]))
            for i, n in enumerate(self.spec["baremetal"]["bmcNetworks"]):
                nets.append((("spec", "baremetal", "bmcNetworks", i), n))

        parsed = []
        for path, text in nets:
            try:
                parsed.append((path, text, nu.span_of_net(nu.net(text))))
            except nu.NetError:
                pass  # reported where the value is parsed with context, or below
        for i, (pa, ta, sa) in enumerate(parsed):
            for pb, tb, sb in parsed[i + 1:]:
                if nu.overlaps(sa, sb):
                    self.error(pb, f"{tb}, which overlaps {format_path(pa)} ({ta})",
                               "pick non-overlapping networks for every node, pod, service, bare-metal and BMC range")

    def check_baremetal(self) -> None:
        bm = self.spec["baremetal"]
        if not bm["enabled"]:
            return
        base = ("spec", "baremetal")
        images = self._unique(bm["images"], "name", base + ("images",))
        networks = self._unique(bm["networks"], "name", base + ("networks",))
        self._unique(bm["hosts"], "name", base + ("hosts",))

        macs: Dict[str, int] = {}
        bmcs: Dict[str, int] = {}
        for i, h in enumerate(bm["hosts"]):
            hp = base + ("hosts", i)
            mac = h["bootMACAddress"].lower()
            if mac in macs:
                self.error(hp + ("bootMACAddress",), h["bootMACAddress"],
                           f"each host needs its own boot MAC; hosts[{macs[mac]}] already uses it")
            macs.setdefault(mac, i)
            addr = self._bmc_host(h)
            if addr in bmcs:
                self.error(hp + ("bmc", "address"), addr,
                           f"each host needs its own BMC; hosts[{bmcs[addr]}] already uses {addr}")
            bmcs.setdefault(addr, i)

        for i, n in enumerate(bm["networks"]):
            npath = base + ("networks", i)
            if n["vlan"] == self.spec["network"]["nodes"]["vlan"]:
                self.warn(npath + ("vlan",), str(n["vlan"]),
                          "this is the node network's VLAN too; use a separate VLAN unless that is intended")

        archive = (self.root / "os-images").is_dir()
        for i, img in enumerate(bm["images"]):
            if archive and not (self.root / img["file"]).is_file():
                self.error(base + ("images", i, "file"), f"{img['file']}: not in this archive",
                           "use an image listed in the archive's os-images/ folder")
        if not archive:
            self.notes.append("not running from a built archive, so image files in spec.baremetal.images were not checked")

        claimed: Dict[str, Path] = {}
        for cpath, c in self._clusters():
            if c.get("class") != "metal3":
                continue
            for role_path, role in self._metal_roles(cpath, c):
                if role["network"] not in networks:
                    self.error(role_path + ("network",), role["network"],
                               "use the name of an entry in spec.baremetal.networks: " + ", ".join(sorted(networks)))
                if role["image"] not in images:
                    self.error(role_path + ("image",), role["image"],
                               "use the name of an entry in spec.baremetal.images: " + ", ".join(sorted(images)))
                sel = role["hostSelector"]
                matches = [h["name"] for h in bm["hosts"]
                           if all(h["labels"].get(k) == v for k, v in sel.items())]
                need = role["replicas"]
                found = f"{len(matches)} host(s) match {sel}" + (f": {', '.join(matches)}" if matches else "")
                if len(matches) < need:
                    self.error(role_path + ("hostSelector",), found,
                               f"label at least {need} hosts to match, or lower replicas")
                elif need and len(matches) == need:
                    self.warn(role_path + ("hostSelector",), found,
                              "add one spare host so rolling upgrades can replace nodes, or plan for upgrades with no surge")
                for name in matches:
                    if name in claimed and claimed[name] != role_path:
                        self.warn(role_path + ("hostSelector",), f"{name} also matches {format_path(claimed[name])}",
                                  "make the selectors pick disjoint hosts so it is clear which pool owns each one")
                    claimed.setdefault(name, role_path)
            if c["controlPlane"]["network"] in networks:
                cp_net = networks[c["controlPlane"]["network"]]
                for role_path, role in self._metal_roles(cpath, c):
                    if role["network"] != cp_net["name"] and role["network"] in networks:
                        self.warn(role_path + ("network",), role["network"],
                                  "this pool is on a different network from its control plane; make sure the networks route to each other")

    def check_bootstrap_notes(self) -> None:
        if "workDisk" not in self.spec["bootstrap"]:
            self.notes.append("spec.bootstrap.workDisk isn't set; dciab media and the DCiaB appliance installer "
                              "need it (disk: for the appliance, path: for a Rocky Linux 10 host you provide)")
        if "managementVLAN" not in self.spec["bootstrap"]:
            self.notes.append("spec.bootstrap.managementVLAN isn't set; the DCiaB bootstrap appliance needs it "
                              "(tagged or untagged) to configure its own network")

    def check_resolvers(self) -> None:
        """network.upstreamResolvers. The seed DNS (network.dnsServiceIPs) is every node's only
        resolver; with no upstream it answers network.domain and refuses everything else. That is
        right for an isolated site and a silent stall anywhere else, so it must be said. With the
        site's DNS (spec.dns.servedBy site), only unused DNS service IPs are worth a word."""
        net = self.spec["network"]
        base = ("spec", "network")
        if dciab_dns.site_dns(self.spec):
            # Its servers are claimed with the node network's addresses (check_addresses), so one
            # that is the bootstrap address, a DNS service IP, a VIP or in a range is an error there.
            if net.get("dnsServiceIPs") and self.spec["time"]["servedBy"] == "site":
                self.warn(base + ("dnsServiceIPs",), "set, but nothing uses them (the site serves DNS and time)",
                          "remove network.dnsServiceIPs: they only reserve addresses for DCiaB's DNS or NTP")
            return
        isolated = net.get("isolated", False)
        if not net["upstreamResolvers"] and not isolated:
            self.warn(base + ("upstreamResolvers",), "[] and network.isolated isn't true",
                      "list the site's DNS servers, or set network.isolated: true if the site has none. Without "
                      "upstream resolvers the nodes resolve only network.domain: any name outside it (an image "
                      "registry the seed registry doesn't mirror, an NTP pool, package mirrors) fails, and "
                      "kubeadm init can stall waiting for images")
        elif net["upstreamResolvers"] and isolated:
            self.warn(base + ("isolated",), "true, but upstreamResolvers lists servers",
                      "remove isolated: true (the seed DNS forwards to upstreamResolvers), or empty the list")

    def check_time(self) -> None:
        """spec.time. With servedBy dciab the bootstrap host serves NTP on the DNS service IPs,
        so nodes use exactly those; with servedBy site nothing may point at them."""
        t = self.spec["time"]
        base = ("spec", "time")
        service_ips = list(self.spec["network"].get("dnsServiceIPs", []))
        if t["servedBy"] == "dciab":
            if "hypervisors" not in self.spec:
                self.error(base + ("servedBy",), "dciab without spec.hypervisors",
                           "use servedBy: site with the site's servers, or add spec.hypervisors: for now DCiaB "
                           "serves NTP only from the Day 0 steps, which run for sites that start from bare servers")
            for i, up in enumerate(t["upstream"]):
                if up in service_ips:
                    self.error(base + ("upstream", i), f"{up} (a DNS service IP)",
                               "use an NTP server outside the site: DCiaB itself serves NTP on the DNS service IPs")
            if "servers" in t and set(t["servers"]) != set(service_ips):
                self.error(base + ("servers",), ", ".join(t["servers"]),
                           "leave it out, or use exactly the DNS service IPs: " + ", ".join(service_ips)
                           + " (that is where DCiaB serves NTP)")
            if t["serveLocalClock"]:
                self.warn(base + ("serveLocalClock",), "true: the site has one time source, DCiaB's own clock",
                          "set this host's clock correctly before running dciab; at least two hardware or "
                          "GPS-backed upstream servers are better, when the site can have them")
        else:
            overlap = sorted(set(t["servers"]) & set(service_ips))
            if overlap:
                self.error(base + ("servers",), ", ".join(overlap) + " (a DNS service IP)",
                           "use servedBy: dciab so DCiaB serves NTP there, or list the site's own NTP servers")

    def check_hypervisors(self) -> None:
        hv = self.spec.get("hypervisors")
        if hv is None:
            return
        base = ("spec", "hypervisors")
        ptype = self.spec["platform"]["type"]
        want = {"proxmox": "proxmox", "esxi": "vsphere"}[hv["type"]]
        if want != ptype:
            self.error(base + ("type",), hv["type"],
                       f"use type: {'esxi' if ptype == 'vsphere' else 'proxmox'} to match spec.platform.type ({ptype})")

        if hv.get("managementVLAN") == "tagged" and self.spec["network"]["nodes"].get("vlan") == 1:
            self.error(("spec", "network", "nodes", "vlan"), "1 (with spec.hypervisors.managementVLAN: tagged)",
                       "not supported: VLAN 1 is the bridge's default PVID; use managementVLAN: untagged "
                       "(docs/HYPERVISORS.md)")
        px = self.spec["platform"].get("proxmox") or {}
        node_vlan = self.spec["network"]["nodes"].get("vlan")
        if hv.get("managementVLAN") == "tagged" and hv["type"] == "proxmox" and px.get("vlanTag") != node_vlan:
            self.error(("spec", "platform", "proxmox", "vlanTag"),
                       f"{px.get('vlanTag', 'unset')} (with spec.hypervisors.managementVLAN: tagged)",
                       f"set vlanTag: {node_vlan} (network.nodes.vlan): with a tagged management VLAN, vmbr0 is a "
                       "trunk, so node VMs' NICs must tag the node VLAN to reach the node network")
        bridge = px.get("bridge")
        if hv.get("managementVLAN") == "tagged" and hv["type"] == "proxmox" and bridge not in (None, "vmbr0"):
            self.error(("spec", "platform", "proxmox", "bridge"), f"{bridge} (with spec.hypervisors.managementVLAN: tagged)",
                       "use vmbr0: with a tagged management VLAN, the installed hosts' first-boot hook makes vmbr0 "
                       "VLAN-aware and puts the management address on vmbr0.<network.nodes.vlan>")
        zone = px.get("sdnZone")
        if hv["type"] == "proxmox" and zone not in (None, "localnetwork"):
            self.error(("spec", "platform", "proxmox", "sdnZone"), f"{zone} (with spec.hypervisors)",
                       "leave sdnZone out: the hosts dciab hypervisors installs have no SDN zones, and "
                       "platform.proxmox.bridge is a Linux bridge on them")
        if "bridgeVids" in hv:
            try:
                vids = nu.parse_vlan_list(hv["bridgeVids"])
            except ValueError as exc:
                self.error(base + ("bridgeVids",), str(hv["bridgeVids"]),
                           f"use VLAN IDs and ranges within 2-4094 separated by spaces, such as 2-4094 or "
                           f"\"110 200-210\" ({exc})")
            else:
                want = {}
                if hv.get("managementVLAN") == "tagged" and node_vlan:
                    want["network.nodes.vlan"] = node_vlan
                if px.get("vlanTag"):
                    want["platform.proxmox.vlanTag"] = px["vlanTag"]
                for what, vlan in want.items():
                    if not nu.vlan_in(vids, int(vlan)):
                        self.error(base + ("bridgeVids",), f"{hv['bridgeVids']} (without {what}, {vlan})",
                                   f"add {vlan}: vmbr0 must carry {what} or that traffic is dropped")
        self._unique(hv["hosts"], "name", base + ("hosts",))
        macs: Dict[str, Path] = {}
        bmcs: Dict[str, Path] = {}
        if self.spec["baremetal"]["enabled"]:
            for i, h in enumerate(self.spec["baremetal"]["hosts"]):
                macs.setdefault(h["bootMACAddress"].lower(), ("spec", "baremetal", "hosts", i))
                bmcs.setdefault(self._bmc_host(h), ("spec", "baremetal", "hosts", i))
        for i, h in enumerate(hv["hosts"]):
            hp = base + ("hosts", i)
            mac = h["bootMACAddress"].lower()
            if mac in macs:
                self.error(hp + ("bootMACAddress",), h["bootMACAddress"],
                           f"each server needs its own MAC; {format_path(macs[mac])} already uses it")
            macs.setdefault(mac, hp)
            addr = self._bmc_host(h)
            if addr in bmcs:
                self.error(hp + ("bmc", "address"), addr,
                           f"each server needs its own BMC; {format_path(bmcs[addr])} already uses {addr}")
            bmcs.setdefault(addr, hp)

        if ptype == "proxmox" and hv["type"] == "proxmox":
            # ADR 0010 (decisions 6 and 7): the hosts dciab hypervisors installs aren't clustered
            # and have only a fresh install's local storage, so CAPMOX clones every VM on the
            # template's node. nodes lists just that node; the other hosts wait for clustering.
            px = self.spec["platform"]["proxmox"]
            nodes, template = px["nodes"], px["templateNode"]
            names = [h["name"] for h in hv["hosts"]]
            extra = [n for n in nodes if n != template]
            # Matched by name only, so a renamed local pool isn't caught yet, offline or by --live
            # (its node-local storage check, ADR 0010 decision 6, is #377).
            if extra and px["storage"] in ("local", "local-lvm", "local-zfs"):
                self.error(("spec", "platform", "proxmox", "nodes"), ", ".join(nodes),
                           f"list only the template node ([{template}]): on {px['storage']}, local to one host, "
                           f"CAPMOX can't clone the template to {', '.join(extra)} (ADR 0010)")
            idle = [n for n in names if n not in nodes]
            if idle:
                # A note, not a warning: notHighlyAvailable already warns once about the single host
                # (ADR 0010 decision 7), and there's nothing here for the operator to change.
                verb = "is" if len(idle) == 1 else "are"
                self.notes.append(f"{', '.join(idle)} {verb} installed but not in spec.platform.proxmox.nodes: "
                                  "CAPMOX uses them once they're clustered with shared storage (ADR 0010)")
            missing = [n for n in nodes if n not in names]
            if missing:
                self.notes.append("spec.platform.proxmox.nodes lists hosts DCiaB won't install ("
                                  + ", ".join(missing) + "); they must already exist and be joined to the cluster")
        if hv["type"] == "esxi":
            self.notes.append("spec.hypervisors installs ESXi only; vCenter (spec.platform.vsphere.server) "
                              "must already exist or be deployed separately for now")
            self._check_esxi_installer(base + ("installerFile",), hv["installerFile"])

    # The issue that builds spec.dhcp mode proxy (validate refuses it until then).
    DHCP_PROXY_ISSUE = "#402"

    def check_dhcp(self) -> None:
        """spec.dhcp (ADR 0001, amendment 3): Day 0 DHCP from dciab services. Scopes don't
        overlap each other or other networks; a range holds no address the config uses, no BMC
        given by IP, no scope's DNS server and no reservation; a scope's router on the node network is
        no other field's address; a reservation sits in a scope's subnet, outside every range, is no
        scope's DNS server, and has its own MAC, name and address."""
        dhcp = self.spec.get("dhcp")
        if dhcp is None:
            return
        base = ("spec", "dhcp")
        if "hypervisors" not in self.spec:
            self.error(base, "spec.dhcp without spec.hypervisors",
                       "leave spec.dhcp out, or add spec.hypervisors: Day 0 DHCP runs in the dciab services "
                       "pod, which runs for sites that start from bare servers")
        if dhcp["mode"] == "proxy":
            self.error(base + ("mode",), "proxy",
                       f"not built yet ({self.DHCP_PROXY_ISSUE}): proxy DHCP answers PXE clients, and DCiaB has no "
                       "PXE install yet. Use mode: server where DCiaB may hand out addresses, or leave spec.dhcp "
                       "out and use the site's DHCP")
            return
        nodes_text = self.spec["network"]["nodes"]["cidr"]
        node_net = self._node_net
        scopes = []   # (path, network, range span or None, router span or None)
        for i, sc in enumerate(dhcp["scopes"]):
            sp = base + ("scopes", i)
            n = self._parse_net(sp + ("subnet",), sc["subnet"])
            if n is None:
                continue
            is_nodes = node_net is not None and n == node_net
            if node_net is not None and not is_nodes and n.overlaps(node_net):
                self.error(sp + ("subnet",), f"{sc['subnet']}, which overlaps network.nodes.cidr ({nodes_text})",
                           f"use exactly {nodes_text} for the node network, or a subnet outside it")
            for other_path, other, _, _ in scopes:
                if n.overlaps(other):
                    self.error(sp + ("subnet",), f"{sc['subnet']}, which overlaps {format_path(other_path)} ({other})",
                               "give each scope its own subnet")
            for other_path, text in self._other_networks():
                try:
                    other = nu.net(text)
                except nu.NetError:
                    continue
                if n.overlaps(other):
                    self.error(sp + ("subnet",), f"{sc['subnet']}, which overlaps {format_path(other_path)} ({text})",
                               "serve DHCP only on networks the config doesn't use for pods, services, storage "
                               "or Metal3")
            usable = nu.usable_hosts(n)
            rng = self._parse_span(sp + ("range",), sc["range"], "range")
            if rng is not None and not nu.within(rng, usable):
                self.error(sp + ("range",), f"{sc['range']}, outside {sc['subnet']}",
                           f"choose usable addresses inside {sc['subnet']}")
            if rng is not None:
                for cl in self._node_claims:
                    if is_nodes and nu.overlaps(rng, cl.span):
                        self.error(sp + ("range",), f"{sc['range']}, which holds {format_path(cl.path)} ({cl.text})",
                                   "choose a range that no other field uses: DHCP would hand those addresses out")
            router = None
            if "router" in sc:
                router = self._parse_span(sp + ("router",), sc["router"], "ip")
                if router is not None and not nu.within(router, usable):
                    self.error(sp + ("router",), f"{sc['router']}, outside {sc['subnet']}",
                               f"use the gateway of {sc['subnet']}")
                elif router is not None and rng is not None and nu.overlaps(router, rng):
                    self.error(sp + ("router",), f"{sc['router']}, inside range {sc['range']}",
                               "take the gateway out of the range")
                elif router is not None and is_nodes:
                    for cl in self._node_claims:
                        if cl.path != ("spec", "network", "nodes", "gateway") and nu.overlaps(router, cl.span):
                            self.error(sp + ("router",), f"{sc['router']}, which {format_path(cl.path)} uses ({cl.text})",
                                       "use the node network's gateway (network.nodes.gateway) or an address no "
                                       "other field uses: DHCP clients would route through it")
            elif not is_nodes:
                self.error(sp, f"no router for {sc['subnet']}",
                           "set router: only the node network's gateway (network.nodes.gateway) is the default")
            scopes.append((sp, n, rng, router))
        self._check_dhcp_ranges(dhcp["scopes"], scopes)
        self._check_dhcp_reservations(base, dhcp.get("reservations", []), scopes)

    def _check_dhcp_ranges(self, raw_scopes: List[dict], scopes: list) -> None:
        """Addresses no range may hold, whatever its subnet: BMCs given by IP (a relayed BMC
        network may have a scope) and the DNS servers a scope hands out."""
        claims = []   # (path, text, span)
        hosts = [(("spec", "hypervisors", "hosts", i), h)
                 for i, h in enumerate(self.spec.get("hypervisors", {}).get("hosts", []))]
        if self.spec["baremetal"]["enabled"]:
            hosts += [(("spec", "baremetal", "hosts", i), h) for i, h in enumerate(self.spec["baremetal"]["hosts"])]
        for hp, h in hosts:
            addr = self._bmc_host(h)
            if addr.count(":") == 1:
                addr = addr.split(":", 1)[0]   # host:port
            try:
                claims.append((hp + ("bmc", "address"), addr, nu.span_of_ip(addr)))
            except nu.NetError:
                continue   # a BMC name, not an address
        for i, sc in enumerate(raw_scopes):
            # The resolvers the scope hands out: its own, or the site's with spec.dns.servedBy site.
            given = [(("spec", "dhcp", "scopes", i, "dnsServers", j), d) for j, d in enumerate(sc.get("dnsServers") or [])]
            if not given and dciab_dns.site_dns(self.spec):
                given = [(("spec", "dns", "servers", j), d) for j, d in enumerate(self.spec["dns"]["servers"])]
            for path, d in given:
                try:
                    claims.append((path, d, nu.span_of_ip(d)))
                except nu.NetError:
                    continue   # the schema reports it
        for sp, _, rng, _ in scopes:
            if rng is None:
                continue
            for path, text, span in claims:
                if nu.overlaps(span, rng):
                    self.error(sp + ("range",), f"{raw_scopes[sp[-1]]['range']}, which holds {format_path(path)} ({text})",
                               "choose a range that no other field uses: DHCP would hand those addresses out")

    def _other_networks(self):
        """The networks no DHCP scope may overlap: pods, services, storage and Metal3's networks
        (Ironic serves DHCP there). A BMC network may have a scope: handing BMCs addresses is one
        reason to run DHCP."""
        for cpath, c in self._clusters():
            yield cpath + ("podCIDR",), c["podCIDR"]
            yield cpath + ("serviceCIDR",), c["serviceCIDR"]
        for i, n in enumerate(self.spec["network"].get("storage", [])):
            yield ("spec", "network", "storage", i, "cidr"), n["cidr"]
        if self.spec["baremetal"]["enabled"]:
            for i, n in enumerate(self.spec["baremetal"]["networks"]):
                yield ("spec", "baremetal", "networks", i, "cidr"), n["cidr"]

    # TCP ports on the bootstrap host that NetBox may not take (spec.ipam.netbox.port).
    IPAM_TAKEN_PORTS = {22: "SSH", 53: "the Day 0 DNS", 80: "the Day 0 HTTP (Caddy)", 443: "the seed registry"}

    def check_ipam(self) -> None:
        """spec.ipam provider netbox (ADR 0012): Day 0 NetBox in the dciab services' IPAM pod, on
        spec.bootstrap.address. It needs the full services (spec.hypervisors), a port that no
        other Day 0 service or SSH holds on the bootstrap host, and the DNS name ipam.<domain>,
        which no hypervisor host or DHCP reservation may use."""
        ipam = self.spec.get("ipam") or {}
        if ipam.get("provider", "in-cluster") != "netbox":
            return
        base = ("spec", "ipam", "netbox")
        if "hypervisors" not in self.spec:
            self.error(("spec", "ipam", "provider"), "netbox without spec.hypervisors",
                       "leave spec.ipam out, or add spec.hypervisors: Day 0 NetBox runs beside the dciab services "
                       "pod, which runs for sites that start from bare servers")
        port = ipam["netbox"].get("port", 8000)
        if port in self.IPAM_TAKEN_PORTS:
            self.error(base + ("port",), str(port),
                       f"choose another port: {self.IPAM_TAKEN_PORTS[port]} uses {port} on the bootstrap host")
        for i, h in enumerate(self.spec.get("hypervisors", {}).get("hosts", [])):
            if h["name"] == "ipam":
                self.error(("spec", "hypervisors", "hosts", i, "name"), "ipam (with NetBox)",
                           "rename the host: with NetBox, ipam.<network.domain> is NetBox's name in the Day 0 DNS")
        for i, r in enumerate((self.spec.get("dhcp") or {}).get("reservations", [])):
            if r["name"] == "ipam":
                self.error(("spec", "dhcp", "reservations", i, "name"), "ipam (with NetBox)",
                           "rename the reservation: with NetBox, ipam.<network.domain> is NetBox's name in the "
                           "Day 0 DNS")

    def _check_dhcp_reservations(self, base: Path, reservations: List[dict], scopes: list) -> None:
        hosts = self.spec.get("hypervisors", {}).get("hosts", [])
        by_mac = {h["bootMACAddress"].lower(): h for h in hosts}
        taken_names = {n: "a name DCiaB puts in the DNS zone" for n in ("dns1", "dns2", "bootstrap", "registry")}
        taken_names.update({h["name"]: f"hypervisor host {h['name']}" for h in hosts})
        macs: Dict[str, Path] = {}
        addrs: Dict[str, Path] = {}
        names: Dict[str, Path] = {}
        dns_servers = []   # (path, text, span): the DNS servers the scopes hand out
        for i, sc in enumerate(self.spec["dhcp"]["scopes"]):
            for j, d in enumerate(sc.get("dnsServers") or []):
                try:
                    dns_servers.append((base + ("scopes", i, "dnsServers", j), d, nu.span_of_ip(d)))
                except nu.NetError:
                    continue   # the schema reports it
        for i, r in enumerate(reservations):
            rp = base + ("reservations", i)
            mac = r["mac"].lower()
            host = by_mac.get(mac)
            same_host = host is not None and host["address"] == r["address"]
            if mac in macs:
                self.error(rp + ("mac",), r["mac"], f"give each client one reservation; {format_path(macs[mac])} already has it")
            macs.setdefault(mac, rp)
            if r["address"] in addrs:
                self.error(rp + ("address",), r["address"],
                           f"give each reservation its own address; {format_path(addrs[r['address']])} already uses it")
            addrs.setdefault(r["address"], rp)
            if r["name"] in names:
                self.error(rp + ("name",), r["name"], f"give each reservation its own name; {format_path(names[r['name']])} already uses it")
            names.setdefault(r["name"], rp)
            if r["name"] in taken_names and not (same_host and r["name"] == host["name"]):
                self.error(rp + ("name",), f"{r['name']} ({taken_names[r['name']]})", "choose another name")
            if host is not None and not same_host:
                self.error(rp + ("address",), f"{r['address']}, for {r['mac']} (hypervisor host {host['name']}'s MAC)",
                           f"use {host['name']}'s address, {host['address']}, or leave this reservation out")
            span = self._parse_span(rp + ("address",), r["address"], "ip")
            if span is None:
                continue
            for path, text, dns in dns_servers:
                if span == dns:
                    self.error(rp + ("address",), f"{r['address']}, which {format_path(path)} hands out ({text})",
                               "use another address: clients use that one for DNS")
            inside = [s for s in scopes if nu.within(span, nu.usable_hosts(s[1]))]
            if not inside:
                self.error(rp + ("address",), f"{r['address']}, outside every scope's subnet",
                           "use an address inside a scope's subnet, or add a scope for it")
                continue
            sp, n, rng, router = inside[0]
            if rng is not None and nu.overlaps(span, rng):
                self.error(rp + ("address",), f"{r['address']}, inside {format_path(sp + ('range',))}",
                           "use an address outside the range, or shrink the range")
            if router is not None and span == router:
                self.error(rp + ("address",), f"{r['address']}, the scope's router", "use another address")
            if self._node_net is not None and n == self._node_net and not same_host:
                for cl in self._node_claims:
                    if nu.overlaps(span, cl.span):
                        self.error(rp + ("address",), f"{r['address']}, which {format_path(cl.path)} uses ({cl.text})",
                                   "use an address no other field uses")

    @staticmethod
    def _bmc_host(host: dict) -> str:
        return host["bmc"]["address"].split("://", 1)[1].split("/", 1)[0].lower()

    def _check_esxi_installer(self, path: Path, raw: str) -> None:
        import yaml

        lock_file = self.root / "bundle.lock"
        if not lock_file.is_file():
            return  # reported by check_bundle_lock
        pin = yaml.safe_load(lock_file.read_text(encoding="utf-8")).get("hypervisors", {}).get("esxi", {})
        if not pin.get("isoSHA256"):
            self.error(path, raw, "this archive has no tested ESXi build pinned (bundle.lock hypervisors.esxi); "
                                  "use an archive that has one")
            return
        target = FsPath(raw) if os.path.isabs(raw) else self.config_dir / raw
        if not target.is_file():
            self.error(path, f"{raw}: no such file (looked at {target})",
                       f"copy the ESXi installer ({pin.get('isoFile') or pin.get('version')}) there, or correct the path")
            return
        digest = hashlib.sha256()
        with target.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
        if digest.hexdigest() != pin["isoSHA256"]:
            self.error(path, f"{raw} has sha256 {digest.hexdigest()}",
                       f"use the ESXi build this archive was tested with: {pin.get('isoFile') or pin.get('version')} "
                       f"(sha256 {pin['isoSHA256']})")

    def _unique(self, items: List[dict], key: str, path: Path) -> Dict[str, dict]:
        out: Dict[str, dict] = {}
        for i, item in enumerate(items):
            if item[key] in out:
                self.error(path + (i, key), item[key], f"choose a unique {key}")
            else:
                out[item[key]] = item
        return out

    # -- block storage (ADR 0008, decisions 4, 4a and 5) ------------------------------

    def _tiers(self) -> List[str]:
        """The tiers DCiaB gives block storage: INFRA always, MGMT only through overrides.mgmt
        (it keeps no volumes otherwise), workload clusters only through overrides.workload
        (tenants otherwise bring their own)."""
        over = (st.base_block(self.spec).get("overrides") or {})
        return [t for t in st.TIERS if t == "infra" or t in over]

    def _tier_clusters(self, tier: str):
        """(path, cluster, class) of each cluster in a tier."""
        if tier in ("mgmt", "infra"):
            yield ("spec", "clusters", tier), self.spec["clusters"][tier], self.spec["platform"]["type"]
            return
        for i, wc in enumerate(self.spec.get("workloadClusters", [])):
            yield ("spec", "workloadClusters", i), wc, wc["class"]

    def _block_path(self, tier: str, key: Optional[str] = None, field: Optional[str] = None) -> Path:
        """Where a tier's provider (key None) or one of its settings is written."""
        if st.legacy(self.spec):
            return ("spec", "storage", "longhorn") + ((field,) if field else ())
        base = ("spec", "storage", "block")
        if tier in st.STANDALONE:
            # The mgmt and workload overrides stand alone: nothing in them comes from block.
            return base + ("overrides", tier, key or "provider") + ((field,) if field else ())
        over = (self.spec["storage"]["block"].get("overrides") or {}).get(tier) or {}
        if key is None:
            return base + (("overrides", tier, "provider") if "provider" in over else ("provider",))
        sub = over.get(key)
        if isinstance(sub, dict) and (field is None or field in sub):
            return base + ("overrides", tier, key) + ((field,) if field else ())
        return base + (key,) + ((field,) if field else ())

    def check_storage(self) -> None:
        if st.legacy(self.spec):
            import yaml

            new = yaml.safe_dump({"storage": {"block": {"provider": "longhorn",
                                                        "longhorn": self.spec["storage"]["longhorn"]}}},
                                 sort_keys=False, default_flow_style=None).strip().replace("\n", "; ")
            self.warn(("spec", "storage", "longhorn"), "the old form of block storage",
                      f"write it as {new} (ADR 0008); the old form is accepted for one minor release. "
                      "It is INFRA's storage now: MGMT keeps no volumes unless spec.storage.block.overrides.mgmt "
                      "asks for them (decision 4a), and dciab mgmt leaves a Longhorn an earlier run installed "
                      "on MGMT in place (docs/MGMT.md)")
        else:
            over = self.spec["storage"]["block"].get("overrides") or {}
            base_provider = self.spec["storage"]["block"]["provider"]
            for tier, o in over.items():
                provider = o.get("provider", base_provider)
                for key in st.SETTINGS.values():
                    if key in o and key != st.SETTINGS[provider]:
                        self.error(("spec", "storage", "block", "overrides", tier, key), f"set for provider {provider}",
                                   "remove it, or set provider in this override to the one it belongs to")
        if "mgmt" not in self._tiers():
            self.notes.append("storage: MGMT keeps no volumes (ADR 0008, decision 4a); dciab mgmt installs no Longhorn, "
                              "CSI driver or StorageClass there. spec.storage.block is INFRA's")
        for tier in self._tiers():
            self._check_tier_storage(tier)
        for cpath, c, klass in self._all_clusters():
            self._check_data_disks(cpath, c, klass)

    def _all_clusters(self):
        for tier in ("mgmt", "infra", "workload"):
            for cpath, c, klass in self._tier_clusters(tier):
                yield cpath, c, klass

    def _check_tier_storage(self, tier: str) -> None:
        b = st.tier_block(self.spec, tier)
        provider, settings = b["provider"], b["settings"]
        key = st.SETTINGS[provider]
        ppath = self._block_path(tier)
        if not settings and provider != "vsphere-csi":
            self.error(self._block_path(tier, key), "missing", f"add {key}: the settings of provider {provider} for {tier}")
            return
        if provider not in st.INSTALLED:
            fix = ("choose a provider DCiaB installs today (" + ", ".join(st.INSTALLED) + "); "
                   f"{provider} is accepted so the config can be written, and comes in a later release")
            if provider == "vendor-csi":
                fix += ". No vendor driver is pinned in bundle.lock yet"
            (self.error if tier == "mgmt" else self.warn)(ppath, f"{provider}: not yet installed by DCiaB", fix)
        if provider in st.CLASS_ONLY:
            want = st.CLASS_ONLY[provider]
            for cpath, _, klass in self._tier_clusters(tier):
                if klass != want:
                    self.error(ppath, f"{provider} for {format_path(cpath)}, a {klass} cluster",
                               f"{provider} works only on {want} clusters; give {tier} another provider "
                               "(overrides.workload for workload clusters)")
        if provider == "longhorn":
            self._check_longhorn(tier, settings)
        if provider == "proxmox-csi" and self.spec["platform"]["type"] == "proxmox":
            self._check_proxmox_csi_zones(tier, settings)
            capmox = self.spec["platform"]["proxmox"]["credentials"]["tokenID"]
            if settings["credentials"]["tokenID"] == capmox:
                self.error(self._block_path(tier, key, "credentials"), f"tokenID {capmox}, CAPMOX's token",
                           "give the Proxmox CSI driver a token of its own (docs/PROXMOX.md), so each holds only "
                           "the privileges it uses")

    # -- backups (ADR 0009) --------------------------------------------------------------

    def check_backup(self) -> None:
        if bk.legacy(self.spec):
            self._check_backup_legacy()
            return
        b = self.spec["backup"]
        bpath = ("spec", "backup")
        site = b["targets"]["site"]
        spath = bpath + ("targets", "site")
        self._check_target_url(spath + ("url",), spath + ("credentials",), site["url"], "credentials" in site,
                               "credentials")
        if "caBundle" in site and not site["url"].startswith("s3://"):
            self.error(spath + ("caBundle",), "set for an NFS target", "remove it: only an S3 endpoint has a CA")
        if site["url"].startswith("nfs://"):
            self.notes.append("backup: the site target is NFS, so OpenBao and CloudNativePG will write to an S3 shim "
                              "on MGMT backed by it (ADR 0009, decision 4a); it comes with those services")
        tiers = b.get("tiers") or {}
        tpath = bpath + ("tiers",)
        if bk.tier_target(self.spec, "mgmt") != "site":
            self.error(tpath + ("mgmt", "target"), bk.tier_target(self.spec, "mgmt"),
                       "use site: MGMT always backs up to the site target, never to INFRA's object store, as "
                       "restoring INFRA needs MGMT (ADR 0009, decision 1)")
        self._check_offsite(bpath + ("targets", "offsite"), bk.offsite(self.spec))
        off = bk.offsite(self.spec)
        if off["mode"] == "none" and bk.tier_target(self.spec, "infra") == "objectStore":
            where = tpath + ("infra", "target") if "target" in (tiers.get("infra") or {}) else tpath
            self.error(where, "INFRA backs up to its own object store, and there is no off-site copy",
                       "set tiers.infra.target: site, so INFRA's critical set has a copy off INFRA's hardware, or "
                       "give an off-site target (ADR 0009, decision 1)")
        key = (b.get("key") or {}).get("publicKey")
        if key and key in self.spec["bootstrap"]["recipients"]:
            self.error(bpath + ("key", "publicKey"), "one of spec.bootstrap.recipients",
                       "use a key of its own: the backup key's private half lives in OpenBao and the recovery "
                       "bundle, a recipient's never does (ADR 0009, decision 10)")
        self._check_workload_backups(tiers.get("workloads") or {})

    def _check_offsite(self, opath: Path, off: dict) -> None:
        mode = off["mode"]
        if mode == "none":
            self.warn(opath + ("mode",), f"none ({off['reason']})",
                      "nothing survives losing the site; give an off-site target, or mode: removable to carry "
                      "an encrypted export away (ADR 0009, decision 8)")
            return
        if mode == "copy":
            self._check_target_url(opath + ("url",), opath + ("credentials",), off["url"], "credentials" in off,
                                   "credentials")
            if off["url"] == self.spec["backup"]["targets"]["site"]["url"]:
                self.error(opath + ("url",), "the site target", "give a target at another location")
            if off["url"].startswith("nfs://"):
                self.warn(opath + ("url",), "an NFS off-site target",
                          "NFS can't be made write-once: a compromised copier could delete the off-site copy. "
                          "Prefer S3 with object lock or versioning (ADR 0009, decision 8)")
            for k in ("readCredentials", "caBundle"):
                if k in off and not off["url"].startswith("s3://"):
                    self.error(opath + (k,), "set for an NFS target", "remove it: it applies to S3 only")
            self.notes.append("backup: the off-site copier (rclone, ADR 0009, decision 8) isn't built yet; until it is, "
                              "nothing is copied off site")
        if mode == "removable":
            self.notes.append(f"backup: off site by removable media every {off['everyDays']} days; the export "
                              "(dciab backup export) isn't built yet")
        if off["retentionDays"] < bk.OFFSITE_RETENTION_DAYS:
            self.warn(opath + ("retentionDays",), str(off["retentionDays"]),
                      f"the off-site store keeps one retention for everything, and OpenBao's snapshots plan on "
                      f"{bk.OFFSITE_RETENTION_DAYS} days off site (ADR 0009, decisions 4 and 8); use at least that "
                      "unless the site's policy says otherwise")

    def _check_workload_backups(self, wl: dict) -> None:
        if not self.spec.get("workloadClusters"):
            return
        t = bk.tiers(self.spec)["workloads"]
        etcd = "on" if t["etcdSnapshots"] else "off"
        vols = "every volume of the replicated classes" if t["volumeBackups"] else "only volumes their tenants opt in"
        self.notes.append(f"backup: workload clusters get etcd snapshots ({etcd}) and volume backups ({vols}) to "
                          f"{t['target']} once DCiaB builds workload clusters")
        if not t["etcdSnapshots"]:
            self.warn(("spec", "backup", "tiers", "workloads", "etcdSnapshots"), "false",
                      "a workload cluster without etcd snapshots can only be rebuilt, not restored; leave it on "
                      "unless tenants back up their clusters themselves (ADR 0009, decision 2)")

    def _check_backup_legacy(self) -> None:
        target = bk.site_target(self.spec)
        if target is None:
            self.error(("spec", "backup"), "missing",
                       "add spec.backup with targets.site (the site's S3 bucket or NFS export) and targets.offsite "
                       "(ADR 0009): MGMT's etcd snapshots and CAPI exports need a target")
            return
        import yaml

        new = {"backup": {"targets": {"site": target, "offsite": {"mode": "copy", "url": "<another location>"}}}}
        self.warn(("spec", "backup"), "missing: the backup target is read from the Longhorn settings' backupTarget",
                  "move it to spec.backup (ADR 0009): " +
                  yaml.safe_dump(new, sort_keys=False, default_flow_style=None).strip().replace("\n", "; ") +
                  ". Without it there is no off-site copy")

    def _check_proxmox_csi_zones(self, tier: str, csi: dict) -> None:
        """The plugin finds VMs by UUID, but a volume on node-local storage carries its PVE node
        as topology, matched against the nodes' topology.kubernetes.io/zone label (ADR 0010: the
        zone is the PVE node name). In r1 a Proxmox control plane gets a zone only on a
        one-domain site. So on node-local storage (proxmoxCSI.shared: false), a control plane
        that holds volumes needs one domain. Shared storage needs no zone."""
        local = not csi["shared"]
        for path, c, klass in self._tier_clusters(tier):
            if klass != "proxmox" or not local:
                continue
            zones = usable_domains(self.spec, c, "proxmox")
            workers = any(p["replicas"] > 0 for p in c.get("workerPools", []))
            if not workers and len(zones) > 1:
                self.error(path + ("workerPools",),
                           f"none, over {len(zones)} failure domains, with proxmox-csi on {csi['storage']}",
                           f"add a worker pool, narrow the cluster to one failure domain, or use shared storage: "
                           f"volumes on node-local storage (shared: false) need the node's zone label (its PVE node), and "
                           "the control plane isn't spread in r1, so its nodes get none (ADR 0010)")
        if local:
            self.notes.append(f"{tier}: Proxmox CSI volumes on {csi['storage']} stay on the PVE node they were made on; "
                              "a pod that uses one runs only there")

    def _check_target_url(self, tpath: Path, cpath: Path, url: str, has_creds: bool, cred_key: str) -> None:
        """An s3:// or nfs:// target, with credentials for S3 and none for NFS."""
        if url.startswith("s3://"):
            if not bk.S3_URL.match(url):
                self.error(tpath, url, "use s3://<bucket>@<endpoint>[/<path>]")
            if not has_creds:
                self.error(cpath, "missing", f"add {cred_key}: {{file: <path>}} holding the S3 access key and secret")
        else:
            if not bk.NFS_URL.match(url):
                self.error(tpath, url, "use nfs://<server>:/<export>")
            if has_creds:
                self.error(cpath, "set for an NFS target", "remove it: NFS targets take no credentials")

    def _check_longhorn(self, tier: str, lh: dict) -> None:
        if "backupTarget" in lh:
            tpath = self._block_path(tier, "longhorn", "backupTarget")
            cpath = self._block_path(tier, "longhorn", "backupCredentials")
            self._check_target_url(tpath, cpath, lh["backupTarget"], "backupCredentials" in lh, "backupCredentials")
            if not bk.legacy(self.spec):
                site = self.spec["backup"]["targets"]["site"]["url"]
                if tier == "mgmt" and lh["backupTarget"] != site:
                    self.error(tpath, f"{lh['backupTarget']}, not the site target {site}",
                               "remove it: MGMT's Longhorn always backs up to spec.backup.targets.site (ADR 0009, "
                               "decision 1)")
                else:
                    self.warn(tpath, "the old place of the backup target, ignored while spec.backup is set",
                              f"remove backupTarget and backupCredentials: {tier}'s Longhorn backs up to "
                              f"spec.backup.tiers.{bk.backup_tier(tier)}'s target (ADR 0009)")
        elif "backupCredentials" in lh:
            self.error(self._block_path(tier, "longhorn", "backupCredentials"), "set without backupTarget",
                       "remove it: the backup target and its credentials are in spec.backup.targets")
        replicas = lh["replicaCount"]
        rpath = self._block_path(tier, "longhorn", "replicaCount")
        if replicas == 1:
            self.warn(rpath, "1", "use 2 or 3: with one replica a volume is lost with its node. On VMs, Longhorn's "
                                  "data is on the VM's own disk, which is deleted when a node is replaced, so a "
                                  "replicated datastore doesn't keep it; use the array's CSI driver instead")
        for path, c, klass in self._tier_clusters(tier):
            if klass == "metal3":
                continue
            nodes = sum(g.get("replicas", 0) for _, g in self._longhorn_nodes(path, c))
            if nodes < replicas:
                self.warn(rpath, f"{replicas} replicas, but {format_path(path)} has {nodes} node(s) that hold Longhorn data",
                          f"use at most {nodes} replica(s), or add nodes: each replica needs a node of its own, so "
                          "every volume stays degraded")
        if tier == "mgmt":
            mgmt = self.spec["clusters"]["mgmt"]
            zones = len(usable_domains(self.spec, mgmt, self.spec["platform"]["type"]))
            if 0 < zones < replicas and "notHighlyAvailable" not in self.spec["failureDomains"]:
                self.warn(rpath, f"{replicas}, over {zones} failure domain(s) on MGMT",
                          "two replicas will share a domain; Longhorn then allows it (soft zone anti-affinity), "
                          "but losing that domain loses both")
        # Workload clusters of another VM class than the platform are an error of their own.
        ptype = self.spec["platform"]["type"]
        classes = {klass for _, _, klass in self._tier_clusters(tier)} & {ptype, "metal3"}
        if replicas > 1 and "vsphere" in classes:
            ds = self.spec["platform"]["vsphere"]["datastore"]
            self.warn(rpath, f"{replicas} Longhorn replicas for {tier} on vSphere datastore {ds}",
                      "if the datastore replicates (vSAN, a replicated array), every write is replicated twice: "
                      "use provider vsphere-csi there (ADR 0008, decision 4). Don't lower replicaCount instead: "
                      "a replaced node takes its VM disk, and its replica, with it")
        px = self.spec["platform"]["proxmox"]["storage"] if "proxmox" in classes else ""
        # local, local-lvm and local-zfs are a Proxmox host's own disks, which don't replicate.
        if replicas > 1 and px and not px.startswith("local"):
            self.warn(rpath, f"{replicas} Longhorn replicas for {tier} on Proxmox storage {px}",
                      "if the storage is shared and replicated (Ceph RBD, a SAN LUN), every write is replicated twice: "
                      "use provider proxmox-csi there (ADR 0008, decision 4). Don't lower replicaCount instead: "
                      "a replaced node takes its VM disk, and its replica, with it")
        for path, c, klass in self._tier_clusters(tier):
            if klass == "proxmox":
                self.warn(path, "Longhorn on Proxmox VMs, on the root disk that etcd uses",
                          "CAPMOX can't give a machine a second disk yet, so Longhorn's I/O competes with etcd and "
                          "a full Longhorn disk fills the node; use provider proxmox-csi for this tier")
            elif klass == "vsphere":
                self._check_longhorn_disks(path, c)

    def _longhorn_nodes(self, cpath: Path, c: dict):
        """(path, group) of the node groups Longhorn runs on: the worker pools, or the control
        plane when there are no worker nodes."""
        pools = c.get("workerPools", [])
        if any(p["replicas"] > 0 for p in pools):
            return [(cpath + ("workerPools", j), p) for j, p in enumerate(pools)]
        return [(cpath + ("controlPlane",), c["controlPlane"])]

    def _check_longhorn_disks(self, cpath: Path, c: dict) -> None:
        # The old form (spec.storage.longhorn) still validates as before, with a warning: the
        # error is for configs written in the new form.
        report = self.warn if st.legacy(self.spec) else self.error
        for gpath, g in self._longhorn_nodes(cpath, c):
            if "dataDiskGiB" not in g:
                report(gpath + ("dataDiskGiB",), "missing",
                       "add dataDiskGiB: Longhorn runs on these nodes and needs its own disk, "
                       "never the root disk etcd uses (ADR 0008, decision 4)")

    def _check_data_disks(self, cpath: Path, c: dict, klass: str) -> None:
        if klass == "metal3":
            return
        tier = st.tier_of(self.spec, cpath[-1] if cpath[1] == "clusters" else c["name"])[0]
        block = st.tier_block(self.spec, tier)
        provider = block["provider"] if block else None
        groups = [(cpath + ("controlPlane",), c["controlPlane"])] + \
                 [(cpath + ("workerPools", j), p) for j, p in enumerate(c.get("workerPools", []))]
        for gpath, g in groups:
            if "dataDiskGiB" not in g:
                continue
            dpath = gpath + ("dataDiskGiB",)
            if klass == "proxmox":
                self.error(dpath, str(g["dataDiskGiB"]),
                           "remove it: CAPMOX can't give a machine a second disk yet; use provider proxmox-csi")
            elif provider is None:
                what = "MGMT, which keeps no volumes" if tier == "mgmt" else \
                    "a workload cluster DCiaB gives no block storage"
                self.warn(dpath, f"{g['dataDiskGiB']}, on {what}",
                          f"remove it, or opt in with spec.storage.block.overrides.{tier} {{provider: longhorn, ...}}: "
                          "the data disk is only for Longhorn, so these machines don't get it")
            elif provider != "longhorn":
                self.warn(dpath, f"{g['dataDiskGiB']}, with block storage {provider}",
                          "remove it: the data disk is only for Longhorn, so these machines don't get it")
            elif g["dataDiskGiB"] == g["diskGiB"]:
                self.error(dpath, f"{g['dataDiskGiB']}, the same as diskGiB",
                           "give the data disk another size: the node finds it by its size")

    def check_resilience(self) -> None:
        for name in ("mgmt", "infra"):
            cp = self.spec["clusters"][name]["controlPlane"]
            if cp["replicas"] == 1:
                self.warn(("spec", "clusters", name, "controlPlane", "replicas"), "1",
                          "use 3 for production: one control plane node is a single point of failure")

    # -- failure domains (ADR 0010) -------------------------------------------------

    def check_failure_domains(self) -> None:
        fd = self.spec["failureDomains"]
        base = ("spec", "failureDomains")
        domains = fd["domains"]
        ptype = self.spec["platform"]["type"]
        names = self._unique(domains, "name", base + ("domains",))
        px_nodes = self.spec["platform"]["proxmox"]["nodes"] if ptype == "proxmox" else []
        node_owner: Dict[str, int] = {}
        for i, d in enumerate(domains):
            dp = base + ("domains", i)
            for other in ("proxmox", "vsphere"):
                if other in d and other != ptype:
                    self.error(dp + (other,), f"set on a {ptype} site", f"remove it: spec.platform.type is {ptype}")
            if "proxmox" in d and ptype == "proxmox":
                node = d["proxmox"]["node"]
                if node not in px_nodes:
                    self.error(dp + ("proxmox", "node"), node,
                               "use one of spec.platform.proxmox.nodes: " + ", ".join(px_nodes))
                if node in node_owner:
                    self.error(dp + ("proxmox", "node"), f"{node}, also in domains[{node_owner[node]}]",
                               "put each PVE node in one domain")
                node_owner.setdefault(node, i)
                if d["name"] != node:
                    self.error(dp + ("name",), d["name"],
                               f"name the domain {node}, after its PVE node: the Proxmox CSI driver reads the zone "
                               "label as the node name")

        # What counts is the domains MGMT and INFRA can use: Metal3 racks don't spread a
        # Proxmox control plane.
        n = min(len(usable_domains(self.spec, self.spec["clusters"][c], ptype)) for c in ("mgmt", "infra"))
        nha = fd.get("notHighlyAvailable")
        if n < 3 and not nha:
            self.error(base + ("notHighlyAvailable",), f"missing, with {n} failure domain(s) MGMT and INFRA can use",
                       "declare at least three domains for the platform, or add notHighlyAvailable: {reason: ...}: "
                       "with fewer, losing one can stop the site (ADR 0010)")
        if nha:
            usable = usable_domains(self.spec, self.spec["clusters"]["mgmt"], ptype)
            if n <= 1:
                what = (f"this site is one failure domain: losing {usable[0]['name'] if usable else 'it'} stops "
                        "MGMT, INFRA and every workload cluster")
            elif n == 2:
                what = ("this site has two failure domains: losing the one that holds two of three control plane "
                        "nodes loses etcd quorum")
            else:
                what = f"marked not highly available with {n} failure domains"
            self.warn(base + ("notHighlyAvailable",), nha["reason"],
                      f"{what}; restore is from backups (ADR 0009)")

        # Every reference names a declared domain its platform can use.
        if self.spec["baremetal"]["enabled"]:
            for i, h in enumerate(self.spec["baremetal"]["hosts"]):
                if "failureDomain" in h and h["failureDomain"] not in names:
                    self.error(("spec", "baremetal", "hosts", i, "failureDomain"), h["failureDomain"],
                               "use the name of a spec.failureDomains.domains entry" + self._one_of(names))
        multi_px = ptype == "proxmox" and sum("proxmox" in d for d in domains) > 1
        for cpath, c in self._clusters():
            klass = c.get("class", ptype)
            usable = [d["name"] for d in usable_domains(self.spec, {}, klass)]
            for ref_path, ref in [(cpath, c)] + [(cpath + ("workerPools", j), p)
                                                 for j, p in enumerate(c.get("workerPools", []))]:
                for k, name in enumerate(ref.get("failureDomains", [])):
                    if name not in usable:
                        self.error(ref_path + ("failureDomains", k), name,
                                   f"use a domain this {klass} cluster can be placed in" + self._one_of(usable))
            self._check_placement(cpath, c, klass)
        if multi_px:
            self.warn(base + ("domains",), "Proxmox with several failure domains",
                      "worker pools are spread, but the control plane isn't in r1 (CAPMOX v0.9 has no failure "
                      "domains): its VMs may share a PVE node; dciab status shows where each one runs")
        vs = self.spec["platform"].get("vsphere", {})
        if vs.get("clusterModules") is False:
            self.warn(("spec", "platform", "vsphere", "clusterModules"), "false",
                      "nothing keeps a cluster's VMs on separate hosts inside a compute cluster; use DRS and "
                      "turn cluster modules on when the site can")

    @staticmethod
    def _one_of(names: List[str]) -> str:
        return (": " + ", ".join(names)) if names else " (it has none)"

    def _check_placement(self, cpath: Path, c: dict, klass: str) -> None:
        domains = [d["name"] for d in usable_domains(self.spec, c, klass)]
        cp = c["controlPlane"]["replicas"]
        acknowledged = "notHighlyAvailable" in self.spec["failureDomains"]
        if 0 < len(domains) < cp and not acknowledged:
            self.warn(cpath + ("controlPlane", "replicas"), f"{cp} control plane nodes over {len(domains)} failure domain(s)",
                      "losing the busiest domain loses etcd quorum; give the cluster at least as many domains as "
                      "control plane nodes")
        pools = c.get("workerPools", [])
        # Every MachineDeployment name the pools turn into, generated or not, must be unique:
        # pool a over domain b-c and pool a-b over domain c are both a-b-c.
        owner: Dict[str, int] = {}
        for j, p in enumerate(pools):
            for placed in place_pools([p], domains):
                name = placed["name"]
                generated = name != p["name"]
                where = f"{name} (pool over {placed['failureDomain']})" if generated else name
                if generated and len(name) > MAX_MD_NAME:
                    self.error(cpath + ("workerPools", j, "name"), f"{where} is longer than {MAX_MD_NAME} characters",
                               "shorten the pool or domain name: each pool becomes <pool>-<domain> per failure domain")
                if name in owner and owner[name] != j:
                    self.error(cpath + ("workerPools", j, "name"),
                               f"{where} is also a MachineDeployment of workerPools[{owner[name]}]",
                               "rename a pool: each pool becomes <pool>-<domain> per failure domain, and the names must differ")
                owner.setdefault(name, j)
        if klass == "metal3" and domains:
            self._check_metal3_domain_hosts(cpath, c, domains)

    def _check_metal3_domain_hosts(self, cpath: Path, c: dict, domains: List[str]) -> None:
        hosts = self.spec["baremetal"]["hosts"]
        roles = [(cpath + ("controlPlane",), c["controlPlane"], None)] + [
            (cpath + ("workerPools", j), p, j) for j, p in enumerate(c["workerPools"])]
        for rpath, role, _ in roles:
            sel = role["hostSelector"]
            mine = [d for d in domains if not role.get("failureDomains") or d in role["failureDomains"]]
            if not mine:
                continue  # an undeclared domain: reported with the reference
            if rpath[-1] == "controlPlane":
                need = {d: -(-role["replicas"] // len(mine)) for d in mine}
            else:
                need = {pl["failureDomain"]: pl["replicas"] for pl in place_pools([role], mine)}
            for d, n in need.items():
                have = sum(1 for h in hosts if h.get("failureDomain") == d
                           and all(h["labels"].get(k) == v for k, v in sel.items()))
                if have < n:
                    self.warn(rpath + ("hostSelector",), f"{have} matching host(s) in {d}, for {n} machine(s) there",
                              f"label more hosts in {d}, or CAPM3 takes hosts from another domain")

    # -- storage networks -----------------------------------------------------------

    def check_storage_networks(self) -> None:
        nets = self.spec["network"].get("storage", [])
        base = ("spec", "network", "storage")
        ptype = self.spec["platform"]["type"]
        by_name = self._unique(nets, "name", base)
        parsed = {}
        for i, n in enumerate(nets):
            np_ = base + (i,)
            parsed[n["name"]] = self._parse_net(np_ + ("cidr",), n["cidr"])
            if ptype == "vsphere":
                if "portGroup" not in n:
                    self.error(np_ + ("portGroup",), "missing", "add the storage network's port group")
                for k in ("bridge", "vlan"):
                    if k in n:
                        self.error(np_ + (k,), f"set on a vsphere site", "remove it: the port group carries the VLAN")
            elif "portGroup" in n:
                self.error(np_ + ("portGroup",), "set on a proxmox site", "remove it; use bridge and vlan")
        claims: Dict[str, List[Claim]] = {name: [] for name in by_name}
        used = set()
        for cpath, c in self._clusters():
            for name, rng in (c.get("storageIPRanges") or {}).items():
                rp = cpath + ("storageIPRanges", name)
                if name not in by_name:
                    self.error(rp, name, "use the name of a spec.network.storage entry" + self._one_of(sorted(by_name)))
                    continue
                used.add(name)
                self._claim(claims[name], rp, rng, "range")
                try:
                    have = nu.size(nu.span_of_range(rng))
                except nu.NetError:
                    continue
                need = c["controlPlane"]["replicas"] + sum(p["replicas"] for p in c["workerPools"]) + 1
                if have < need:
                    self.error(rp, f"{rng} holds {have} addresses",
                               f"widen it to at least {need}: every node plus one spare for rolling updates")
        for name, items in claims.items():
            n = parsed.get(name)
            if n is None:
                continue
            usable = nu.usable_hosts(n)
            for cl in items:
                if not nu.within(cl.span, usable):
                    self.error(cl.path, f"{cl.text}, outside spec.network.storage {name} ({n})",
                               f"choose usable addresses inside {n}")
            for a_i, a in enumerate(items):
                for b in items[a_i + 1:]:
                    if nu.overlaps(a.span, b.span):
                        self.error(b.path, f"{b.text}, which overlaps {format_path(a.path)} ({a.text})",
                                   f"choose addresses in {n} that no other cluster uses")
        for name in sorted(set(by_name) - used):
            self.notes.append(f"spec.network.storage {name}: no cluster has storageIPRanges for it, so no node gets a NIC on it")

    def check_template_version(self) -> None:
        plat = self.spec["platform"]
        if plat["type"] != "vsphere":
            return
        template = plat["vsphere"]["template"]
        m = re.search(r"v1\.\d+\.\d+", template)
        want = self.spec["kubernetes"]["version"]
        if m and m.group(0) != want:
            self.warn(("spec", "platform", "vsphere", "template"), template,
                      f"the name suggests {m.group(0)} but kubernetes.version is {want}; use a matching template")

    def check_pki_intermediate(self) -> None:
        """An imported intermediate must be a CA that allows the CA chain DCiaB puts below it."""
        pki = self.spec.get("pki") or {}
        ref = pki.get("certificate")
        if pki.get("mode") != "import-intermediate" or not isinstance(ref, dict):
            return
        path = ("spec", "pki", "certificate")
        if "env" in ref:
            pem = os.environ.get(ref["env"], "")
        else:
            raw = ref["file"]
            target = FsPath(raw) if os.path.isabs(raw) else self.config_dir / raw
            if not target.is_file():
                return  # check_secrets reported it
            try:
                pem = target.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                self.notes.append(f"spec.pki.certificate could not be read ({exc.strerror}), "
                                  "so its CA path length was not checked")
                return
        if not pem.strip():
            return  # check_secrets reported it
        if shutil.which("openssl") is None:
            self.notes.append("openssl is not installed, so spec.pki.certificate's CA path length was not checked")
            return

        def openssl(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run(["openssl", "x509", "-noout", *args], input=pem, capture_output=True,
                                  text=True, timeout=30, env={**os.environ, "LC_ALL": "C"})

        try:
            self._check_intermediate_cert(path, openssl)
        except subprocess.TimeoutExpired:
            self.notes.append("openssl timed out reading spec.pki.certificate, so it was not checked")

    def _check_intermediate_cert(self, path: Path, openssl) -> None:
        text = openssl("-text")
        if text.returncode != 0:
            self.error(path, "is not a PEM certificate (openssl x509 can't read it)",
                       "point it at the site intermediate CA certificate, in PEM")
            return
        m = re.search(r"X509v3 Basic Constraints:[^\n]*\n\s*([^\n]*)", text.stdout)
        constraints = m.group(1) if m else ""
        if "CA:TRUE" not in constraints:
            self.error(path, "the certificate is not a CA (basic constraints lack CA:TRUE)",
                       "import the site's intermediate CA certificate, not a leaf certificate")
            return
        usage = re.search(r"X509v3 Key Usage:[^\n]*\n\s*([^\n]*)", text.stdout)
        if usage and "Certificate Sign" not in usage.group(1):
            self.error(path, "the certificate's key usage lacks keyCertSign, so it can't sign CAs below it",
                       "have the site issue an intermediate with keyUsage keyCertSign (and cRLSign)")
        pathlen = re.search(r"pathlen:(\d+)", constraints)
        if pathlen and int(pathlen.group(1)) < PKI_MIN_PATH_LEN:
            self.error(path, f"the intermediate's path length is {pathlen.group(1)}; DCiaB puts "
                             f"{PKI_MIN_PATH_LEN} CAs below it (OpenBao, SPIRE root, child SPIRE)",
                       f"have the site issue an intermediate with no path length limit or pathlen >= "
                       f"{PKI_MIN_PATH_LEN}, or use mode: generate-root")
        start = re.search(r"Not Before\s*:\s*(.+?)\s*$", text.stdout, re.M)
        try:
            not_before = (datetime.strptime(start.group(1), "%b %d %H:%M:%S %Y GMT").replace(tzinfo=timezone.utc)
                          if start else None)
        except ValueError:
            not_before = None
        if not_before and not_before > datetime.now(timezone.utc):
            self.error(path, f"the certificate is not valid until {start.group(1)}",
                       "import a certificate that is valid now, or check this host's clock")
        elif openssl("-checkend", "0").returncode != 0:
            self.error(path, "the certificate has expired", "import a current intermediate CA certificate")
        elif openssl("-checkend", str(ONE_YEAR_SECONDS)).returncode != 0:
            self.warn(path, "the certificate expires within a year",
                      "renew the intermediate with the site's CA before it expires; every platform CA chains to it")
    # -- identity (ADR 0008, decisions 2, 3 and 10) ------------------------------------

    def check_identity(self) -> None:
        ident = self.spec["identity"]
        ip = ("spec", "identity")
        consumers = idp.consumers(self.spec)
        seen = {ident["adminGroup"]: "adminGroup"}
        for role in ("operator", "viewer"):
            group = (ident.get("roles") or {}).get(role)
            if group is None:
                continue
            if group in seen:
                self.error(ip + ("roles", role), group,
                           f"give the {role} role a group of its own; {seen[group]} already uses {group}")
            else:
                seen[group] = f"roles.{role}"
        ptype = self.spec["platform"]["type"]
        for consumer, platform in (("proxmox", "proxmox"), ("vcenter", "vsphere")):
            if consumer in consumers and ptype != platform:
                self.warn(ip + ("consumers",), f"{consumer} is listed, but the site's platform is {ptype}",
                          f"remove {consumer}: DCiaB configures it only on a {platform} site")
        if idp.provider(self.spec) == "external":
            self._check_external(ip + ("external",), ident["external"], consumers)
        self._check_kubernetes_issuers()

    def _check_external(self, ep: Path, ext: dict, consumers: List[str]) -> None:
        if idp.infra_hosted(self.spec, ext["issuer"]):
            self.error(ep + ("issuer",), ext["issuer"],
                       "that is DCiaB's own Authentik (auth.<network.domain>); use provider: authentik, "
                       "or give the site's issuer")
        given = ext.get("clients") or {}
        for c in consumers:
            if c not in idp.OIDC_CONSUMERS:
                continue
            if c not in given:
                secret = "" if c in idp.PUBLIC_CLIENTS else ", clientSecret: {file: <path>}"
                self.error(ep + ("clients", c), "missing",
                           f"add the OIDC client the site's IdP team created for {c}: {{clientID: <id>{secret}}}. "
                           "python3 -m dciab_identity clients <config> lists every client and its redirect URIs")
            elif c not in idp.PUBLIC_CLIENTS and "clientSecret" not in given[c]:
                self.error(ep + ("clients", c, "clientSecret"), "missing",
                           f"add the {c} client's secret as {{file: <path>}} or {{env: <VARIABLE>}}")
        for c in given:
            if c not in consumers:
                self.warn(ep + ("clients", c), f"{c} is not in identity.consumers, so this client isn't used",
                          f"add {c} to identity.consumers, or remove the client")
        if "openvox" in consumers and "ldap" not in ext:
            self.warn(ep, "no ldap: hosts managed by OpenVox get only the break-glass user",
                      "add external.ldap (the site directory, for SSSD), or remove openvox from identity.consumers")
        if "vcenter" in consumers and "ldap" not in ext and not ext.get("vcenterFederation"):
            self.error(ep, "vcenter is in identity.consumers, but vCenter has no identity source",
                       "add external.ldap for vCenter's LDAP identity source, or set vcenterFederation: true "
                       "if the site federates vCenter to its IdP itself")
        if "caBundle" in ext:
            self._check_pem(ep + ("caBundle",), ext["caBundle"])

    def _check_kubernetes_issuers(self) -> None:
        issuers = idp.kubernetes_issuers(self.spec)
        names: Dict[str, Path] = {}
        urls: Dict[str, Path] = {}
        for i in issuers:
            extra = len(i["path"]) > 3   # spec.identity.kubernetes.issuers[n], not the provider's
            if i["name"] in names:
                self.error(i["path"] + (("name",) if extra else ()), i["name"],
                           f"choose another name: {format_path(names[i['name']])} already uses it, and each issuer's "
                           "users and groups carry its name as their prefix")
            names.setdefault(i["name"], i["path"])
            if i["url"] in urls:
                self.error(i["path"] + (("url",) if extra else ()), i["url"],
                           f"list each issuer once; {format_path(urls[i['url']])} already has it")
            urls.setdefault(i["url"], i["path"])
            if i["infraHosted"]:
                early = [t for t in i["tiers"] if t in ("mgmt", "infra")]
                if early:
                    self.error(i["path"] + (("tiers",) if extra else ()),
                               f"DCiaB's Authentik runs on INFRA, and this issuer would serve {' and '.join(early)}",
                               "trust it on workload clusters only (tiers: [workload]): MGMT's and INFRA's APIs "
                               "can't depend on INFRA (ADR 0008, decision 2; ADR 0004, decision 4)")
            if extra and i["caBundle"]:
                self._check_pem(i["path"] + ("caBundle",), i["caBundle"])
        for tier in idp.TIERS:
            mine = [i["name"] for i in issuers if tier in i["tiers"]]
            if len(mine) > MAX_TIER_ISSUERS:
                self.error(("spec", "identity", "kubernetes", "issuers"),
                           f"{tier} clusters would trust {len(mine)} issuers ({', '.join(mine)})",
                           f"keep it to {MAX_TIER_ISSUERS} per tier, the most the ClusterClasses take")
        if not any("mgmt" in i["tiers"] for i in issuers):
            self.notes.append("identity: MGMT's Kubernetes API trusts no OIDC issuer; it is reached with the "
                              "certificate kubeconfig only (ADR 0004, decision 4)")

    def _check_pem(self, path: Path, ref: dict) -> None:
        """A CA bundle reference holds at least one PEM certificate (check_secrets reports a
        missing or empty one)."""
        if "env" in ref:
            text = os.environ.get(ref["env"], "")
        else:
            raw = ref["file"]
            target = FsPath(raw) if os.path.isabs(raw) else self.config_dir / raw
            if not target.is_file():
                return
            try:
                text = target.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return
        if text.strip() and "-----BEGIN CERTIFICATE-----" not in text:
            self.error(path, "holds no PEM certificate", "point it at the issuer's CA certificate, in PEM")


def run(doc: dict, config_path: FsPath, root: FsPath, state: Optional[FsPath] = None,
        held_is_pending: bool = False) -> Tuple[List[Finding], List[str]]:
    """The semantic checks. state: the state folder whose install records say whether a bare
    site's Proxmox VE is installed yet (default: the step's default state folder).
    held_is_pending: see Checker (services and hypervisors only)."""
    return Checker(doc, config_path, root, state, held_is_pending).run()
