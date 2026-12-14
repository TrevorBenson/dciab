"""Day 0 IPAM: NetBox's secrets, its readiness, and filling it from dciab.yaml (ADR 0012).

dciab services runs NetBox in the dciab-ipam pod (render.ipam_pod) with spec.ipam provider netbox,
mode dciab. This module:

- ensure_secrets: the secrets NetBox reads from /run/secrets, generated once under
  <state>/services/ipam-secrets (dir 700, files 600, root's): Django's secret key, the
  database password, the API token pepper, the superuser's password (spec.ipam.netbox.adminPassword,
  or generated) and the superuser's API token, which this module uses. netbox-docker creates
  the superuser and the token when NetBox first starts; later starts leave them as they are.
- wait: NetBox's API answers /api/status/ with that token (the first start runs every
  migration: minutes).
- seed: the config's networks and addresses in NetBox, through its REST API (urllib, no
  client library), each object tagged dciab:

    site           metadata.name
    VLANs          network.nodes.vlan, each storage network's vlan
    prefixes       the node network, the storage networks, each cluster's pod and service
                   networks, each relayed DHCP scope's subnet
    IP ranges      each cluster's node range and load balancer pool, each DHCP range
    IP addresses   the node gateway, the bootstrap address, the DNS service IPs, each cluster's
                   API VIP, the hypervisor hosts, their BMCs (given by IP), the DHCP reservations

  Objects are matched on natural keys: a site by slug, a VLAN by site and ID, a prefix, range or
  address by its addresses in the global table (no VRF). The config is authoritative at Day 0:
  a dciab-tagged object that differs is updated, and one the config no longer has is deleted.
  An object without the tag is never changed or deleted (it is someone else's): a match without
  the tag is reported and left alone. A rerun with the same config changes nothing.
"""

from __future__ import annotations

import ipaddress
import json
import os
import secrets
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import dciab_dns

from . import render

TAG = "dciab"
# name: length. Letters and digits only: netbox-docker reads each file's first line, stripped.
SECRETS = {
    "secret_key": 64,            # Django's SECRET_KEY: at least 50 characters
    "db_password": 32,
    "api_token_pepper_1": 64,    # API_TOKEN_PEPPERS: v2 tokens need one, at least 50 characters
    "superuser_password": 24,
    "superuser_api_key": 12,     # a v2 token's key (users.constants.TOKEN_KEY_LENGTH)
    "superuser_api_token": 40,   # and its secret (TOKEN_DEFAULT_LENGTH)
}
CHARSET = string.ascii_letters + string.digits

Say = Callable[[str], None]


class IpamError(Exception):
    """NetBox can't be reached, refuses the token, or refuses a change."""


def _say(msg: str) -> None:
    print(msg, flush=True)


# -- secrets -------------------------------------------------------------------------------------

def _write_secret(path: Path, value: str) -> None:
    tmp = path.with_name("." + path.name + ".tmp")
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(value + "\n")
    os.replace(tmp, path)


def ensure_secrets(conf: Path, doc: dict, config_dir: Path) -> List[str]:
    """Generate the secrets that don't exist yet; the superuser's password comes from
    spec.ipam.netbox.adminPassword when it is set. Returns the names written. A secret is never
    regenerated or replaced: NetBox's database and users depend on them, and NetBox sets the
    superuser's password on its first start only, so the file keeps the password NetBox has even
    when adminPassword is added or changed later."""
    d = conf / render.IPAM_SECRETS
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    ref = (render.ipam(doc) or {}).get("adminPassword")
    written = []
    for name, length in SECRETS.items():
        path = d / name
        if path.is_file() and path.read_text().strip():
            continue
        if name == "superuser_password" and ref:
            from dciab_seed.plan import SeedError, resolve_secret
            try:
                value = resolve_secret(ref, config_dir).strip()
            except (OSError, SeedError) as exc:
                raise IpamError(f"spec.ipam.netbox.adminPassword: {exc}") from None
            if not value or "\n" in value:
                raise IpamError("spec.ipam.netbox.adminPassword: the secret must be one non-empty line")
        else:
            value = "".join(secrets.choice(CHARSET) for _ in range(length))
        _write_secret(path, value)
        written.append(name)
    return written


def token(conf: Path) -> str:
    """The superuser's v2 API token, as NetBox's Authorization header wants it after Bearer."""
    d = conf / render.IPAM_SECRETS
    try:
        key = (d / "superuser_api_key").read_text().strip()
        secret = (d / "superuser_api_token").read_text().strip()
    except OSError as exc:
        raise IpamError(f"NetBox's API token isn't in {d} ({exc.strerror}); run dciab services again") from None
    return f"nbt_{key}.{secret}"


# -- the API -------------------------------------------------------------------------------------

class NetBox:
    """NetBox's REST API, straight to the bootstrap host (never through a proxy from the
    environment)."""

    def __init__(self, url: str, token_value: str, timeout: float = 30.0, opener=None):
        self.url = url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token_value}", "Accept": "application/json",
                        "Content-Type": "application/json"}
        self.timeout = timeout
        self.opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(self, method: str, path: str, body: Optional[dict] = None):
        """(status, decoded JSON or None). HTTP errors return their status; a connection
        failure raises IpamError."""
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method, headers=self.headers)
        try:
            with self.opener.open(req, timeout=self.timeout) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as exc:
            raw = exc.read() if hasattr(exc, "read") else b""
            try:
                return exc.code, json.loads(raw) if raw else None
            except ValueError:
                return exc.code, raw.decode(errors="replace")[:300]
        except (OSError, ValueError) as exc:
            raise IpamError(f"{method} {self.url}{path}: {getattr(exc, 'reason', exc)}") from None

    def call(self, method: str, path: str, body: Optional[dict] = None, ok=(200, 201, 204)):
        status, data = self.request(method, path, body)
        if status in (401, 403):
            raise IpamError(f"NetBox refused DCiaB's API token ({status}): it lives in "
                            f"<state>/services/{render.IPAM_SECRETS} and was created on NetBox's first start; "
                            "a token deleted in NetBox isn't created again")
        if status not in ok:
            raise IpamError(f"{method} {path}: {status} {_message(data)}")
        return data

    def all(self, path: str) -> List[dict]:
        """Every object of a list endpoint, page by page."""
        out, offset = [], 0
        while True:
            sep = "&" if "?" in path else "?"
            page = self.call("GET", f"{path}{sep}limit=500&offset={offset}")
            results = (page or {}).get("results") or []
            out += results
            if not page or not page.get("next") or not results:
                return out
            offset += len(results)


def _message(data) -> str:
    if isinstance(data, dict):
        return "; ".join(f"{k}: {' '.join(map(str, v)) if isinstance(v, list) else v}" for k, v in data.items())
    return str(data)


def wait(api: NetBox, timeout: float, say: Say = _say, interval: float = 5.0,
         clock=time.monotonic, sleep=time.sleep) -> dict:
    """NetBox's /api/status/, once it answers with this token; IpamError after timeout."""
    deadline = clock() + timeout
    last, told = "no answer yet", clock()
    while True:
        try:
            status, data = api.request("GET", "/api/status/")
            if status == 200 and isinstance(data, dict) and data.get("netbox-version"):
                return data
            if status in (401, 403):
                last = f"it refuses DCiaB's API token ({status})"
            else:
                last = f"{status} {_message(data)}"[:200]
        except IpamError as exc:
            last = str(exc)
        if clock() >= deadline:
            raise IpamError(f"NetBox didn't answer {api.url}/api/status/ within {int(timeout)}s: {last}")
        if clock() - told >= 30:
            say(f"waiting for NetBox ({last}; its first start runs every migration, which takes minutes)")
            told = clock()
        sleep(interval)


# -- what the config says ------------------------------------------------------------------------

def _ip_host(text: str) -> Optional[str]:
    try:
        return str(ipaddress.IPv4Address(text))
    except ValueError:
        return None


def service_addresses(spec: dict) -> List[Tuple[str, str, str]]:
    """(address, description, DNS name) for each DNS service IP. With the site's DNS they serve
    only NTP, and DCiaB names nothing."""
    domain = spec["network"]["domain"].rstrip(".")
    if dciab_dns.site_dns(spec):
        if spec["time"]["servedBy"] != "dciab":
            return []   # nothing serves on them (validate warns)
        return [(ip, "Day 0 NTP service IP", "") for ip in spec["network"].get("dnsServiceIPs", [])]
    return [(ip, "Day 0 DNS service IP", f"dns{i}.{domain}")
            for i, ip in enumerate(spec["network"]["dnsServiceIPs"], start=1)]


def desired(doc: dict) -> Dict[str, list]:
    """{kind: [object]}: what NetBox should hold for this config. Each object has a natural key,
    a label and its fields; references (site, VLAN) are by key, resolved to IDs when applied."""
    spec = doc["spec"]
    net = spec["network"]
    domain = net["domain"].rstrip(".")
    site = doc["metadata"]["name"]
    out: Dict[str, list] = {"site": [], "vlan": [], "prefix": [], "range": [], "address": []}
    out["site"].append({"key": site, "label": f"site {site}",
                        "fields": {"name": site, "slug": site, "status": "active",
                                   "description": "DCiaB site (metadata.name)"}})

    vlans: Dict[int, dict] = {}

    def vlan(vid: Optional[int], name: str, what: str) -> Optional[int]:
        if not vid:
            return None
        if vid not in vlans:
            vlans[vid] = {"key": (site, vid), "label": f"VLAN {vid} ({name})",
                          "fields": {"vid": vid, "name": name, "status": "active", "description": what},
                          "refs": {"site": site}}
            out["vlan"].append(vlans[vid])
        return vid

    prefixes: Dict[str, dict] = {}

    def prefix(cidr: str, what: str, vid: Optional[int] = None) -> None:
        n = str(ipaddress.ip_network(cidr, strict=False))
        if n in prefixes:
            return
        # No VLAN: an explicit null, so a VLAN the config no longer gives the prefix is cleared.
        prefixes[n] = {"key": n, "label": f"prefix {n} ({what})",
                       "fields": {"prefix": n, "scope_type": "dcim.site", "status": "active", "description": what,
                                  **({} if vid else {"vlan": None})},
                       "refs": {"scope_id": site, **({"vlan": (site, vid)} if vid else {})}}
        out["prefix"].append(prefixes[n])

    prefix(net["nodes"]["cidr"], "node network", vlan(net["nodes"]["vlan"], "nodes", "node network"))
    for s in net.get("storage", []):
        prefix(s["cidr"], f"storage network {s['name']}", vlan(s.get("vlan"), f"storage-{s['name']}",
                                                               f"storage network {s['name']}"))
    clusters = [(n, c) for n, c in (spec.get("clusters") or {}).items() if isinstance(c, dict)]
    for name, c in clusters:
        for field, what in (("podCIDR", "pod network"), ("serviceCIDR", "service network")):
            if c.get(field):
                prefix(c[field], f"{name} {what}")
    dhcp = render.dhcp(doc) or {}
    for sc in dhcp.get("scopes", []):
        prefix(sc["subnet"], "DHCP scope")

    nets = sorted((ipaddress.ip_network(p) for p in prefixes), key=lambda n: -n.prefixlen)

    def masked(ip: str) -> str:
        a = ipaddress.ip_address(ip)
        return f"{ip}/{next((n.prefixlen for n in nets if a in n), 32)}"

    for name, c in clusters:
        for field, what in (("nodeIPRange", "node addresses"), ("lbPool", "load balancer pool")):
            if c.get(field):
                _range(out, masked, c[field], f"{name} {what}")
    for sc in dhcp.get("scopes", []):
        _range(out, masked, sc["range"], f"DHCP range in {sc['subnet']}")

    addrs: Dict[str, dict] = {}

    def address(ip: Optional[str], what: str, dns: str = "", role: str = "") -> None:
        if not ip:
            return
        if ip in addrs:   # one address, two uses (a reservation for a hypervisor host): merged
            f = addrs[ip]["fields"]
            if what not in f["description"].split("; "):
                f["description"] = f"{f['description']}; {what}"[:200]
            f["dns_name"] = f["dns_name"] or dns
            f["role"] = f["role"] or role
            return
        addrs[ip] = {"key": ip, "label": f"IP address {masked(ip)} ({dns or what})",
                     "fields": {"address": masked(ip), "status": "active", "dns_name": dns,
                                "description": what, "role": role}}
        out["address"].append(addrs[ip])

    boot = spec["bootstrap"]["address"]
    address(net["nodes"]["gateway"], "node network gateway")
    address(boot, "bootstrap host (Day 0 HTTP, DHCP, IPAM, seed registry)", f"bootstrap.{domain}")
    for ip, what, name in service_addresses(spec):
        address(ip, what, name)
    for name, c in clusters:
        if c.get("apiVIP"):
            address(c["apiVIP"], f"{name} Kubernetes API VIP", role="vip")
    for h in (spec.get("hypervisors") or {}).get("hosts", []):
        address(h["address"], f"hypervisor {h['name']}", f"{h['name']}.{domain}")
    for h in (spec.get("hypervisors") or {}).get("hosts", []):
        bmc = _ip_host(urlsplit(h["bmc"]["address"].split("+", 1)[-1]).hostname or "")
        address(bmc, f"BMC of {h['name']}")
    for r in dhcp.get("reservations", []):
        address(r["address"], f"DHCP reservation for {r['mac'].lower()}", f"{r['name']}.{domain}")
    return out


def _range(out: Dict[str, list], masked, text: str, what: str) -> None:
    first, last = (t.strip() for t in text.split("-", 1))
    out["range"].append({"key": (first, last), "label": f"IP range {first}-{last} ({what})",
                         "fields": {"start_address": masked(first), "end_address": masked(last),
                                    "status": "active", "description": what}})


# -- what NetBox holds ---------------------------------------------------------------------------

ENDPOINTS = {"site": "/api/dcim/sites/", "vlan": "/api/ipam/vlans/", "prefix": "/api/ipam/prefixes/",
             "range": "/api/ipam/ip-ranges/", "address": "/api/ipam/ip-addresses/"}
NOUNS = {"site": "site", "vlan": "VLAN", "prefix": "prefix", "range": "IP range", "address": "IP address"}
# Created and updated in this order, deleted in the reverse (stale IP ranges first: seed).
ORDER = ("site", "vlan", "prefix", "range", "address")


def _host(addr: str) -> str:
    return addr.split("/", 1)[0]


def key_of(kind: str, obj: dict):
    """An object's natural key, or None when it can't be DCiaB's kind of object (a VLAN in a
    group or without a site, anything in a VRF)."""
    if kind == "site":
        return obj.get("slug")
    if kind == "vlan":
        if obj.get("group") or not obj.get("site"):
            return None
        return (obj["site"].get("slug"), obj.get("vid"))
    if obj.get("vrf"):
        return None
    if kind == "prefix":
        return str(ipaddress.ip_network(obj["prefix"], strict=False))
    if kind == "range":
        return (_host(obj["start_address"]), _host(obj["end_address"]))
    return _host(obj["address"])


def _norm(value):
    """A field as NetBox returns it, in the form DCiaB sends it: a choice's value, a related
    object's ID, an empty string for no choice."""
    if isinstance(value, dict):
        if "value" in value:
            return value["value"] or ""
        if "id" in value:
            return value["id"]
    return "" if value is None else value


def tagged(obj: dict) -> bool:
    return any((t.get("slug") if isinstance(t, dict) else t) == TAG for t in obj.get("tags") or [])


def ensure_tag(api: NetBox, say: Say) -> Tuple[int, bool]:
    """The dciab tag's ID, created when NetBox has none; (id, created)."""
    found = api.call("GET", f"/api/extras/tags/?slug={TAG}")
    for t in (found or {}).get("results") or []:
        if t.get("slug") == TAG:
            return t["id"], False
    t = api.call("POST", "/api/extras/tags/", {"name": TAG, "slug": TAG, "color": "2196f3",
                                               "description": "Managed by DCiaB from dciab.yaml"})
    say(f"ipam: created tag {TAG}")
    return t["id"], True


def seed(api: NetBox, doc: dict, say: Say = _say) -> dict:
    """Make NetBox hold what desired(doc) says. Returns counts: created, updated, deleted,
    unchanged, kept (matches without the dciab tag, left alone) and failed (changes NetBox
    refused, each reported)."""
    want = desired(doc)
    counts = dict.fromkeys(("created", "updated", "deleted", "unchanged", "kept", "failed"), 0)
    tag_id, made = ensure_tag(api, say)
    counts["created"] += made
    ids: Dict[str, Dict[object, int]] = {k: {} for k in ORDER}
    stale: Dict[str, List[dict]] = {}
    for kind in ORDER:
        have: Dict[object, dict] = {}
        ours_left: Dict[object, dict] = {}
        for obj in api.all(ENDPOINTS[kind]):
            k = key_of(kind, obj)
            if k is None:
                continue
            have.setdefault(k, obj)
            if tagged(obj):
                ours_left[k] = obj
        if kind == "range":
            # NetBox refuses a range that overlaps another in its VRF, and a changed range (its
            # start or end moved) has a new key: delete the stale ones before creating any.
            # Nothing refers to a range, so nothing has to go first.
            wanted = {w["key"] for w in want[kind]}
            for k in [k for k in ours_left if k not in wanted]:
                _delete(api, kind, ours_left.pop(k), say, counts)
                have.pop(k, None)
        for w in want[kind]:
            body = dict(w["fields"])
            missing = False
            for field, ref in (w.get("refs") or {}).items():
                ref_kind = "site" if field in ("site", "scope_id") else "vlan"
                if ref not in ids[ref_kind]:
                    missing = True
                    break
                body[field] = ids[ref_kind][ref]
            if missing:
                say(f"ipam: skipped {w['label']}: what it refers to isn't in NetBox (see above)")
                counts["failed"] += 1
                continue
            cur = have.get(w["key"])
            ours_left.pop(w["key"], None)
            if cur is None:
                status, data = api.request("POST", ENDPOINTS[kind], {**body, "tags": [tag_id]})
                if status in (401, 403):
                    raise IpamError(f"NetBox refused DCiaB's API token ({status}) creating {w['label']}")
                if status != 201:
                    say(f"ipam: couldn't create {w['label']}: NetBox said {status} {_message(data)}")
                    counts["failed"] += 1
                    continue
                ids[kind][w["key"]] = data["id"]
                say(f"ipam: created {w['label']}")
                counts["created"] += 1
                continue
            ids[kind][w["key"]] = cur["id"]
            if not tagged(cur):
                say(f"ipam: left {w['label']} alone: NetBox has it without the {TAG} tag (not DCiaB's)")
                counts["kept"] += 1
                continue
            diff = {f: v for f, v in body.items() if _norm(cur.get(f)) != _norm(v)}
            if not diff:
                counts["unchanged"] += 1
                continue
            status, data = api.request("PATCH", f"{ENDPOINTS[kind]}{cur['id']}/", diff)
            if status != 200:
                say(f"ipam: couldn't update {w['label']}: NetBox said {status} {_message(data)}")
                counts["failed"] += 1
                continue
            say(f"ipam: updated {w['label']} ({', '.join(sorted(diff))})")
            counts["updated"] += 1
        stale[kind] = list(ours_left.values())
    # The config's own objects no longer in it: dependents first (addresses before prefixes,
    # prefixes before VLANs, VLANs before the site). Stale ranges went before any was created.
    for kind in reversed(ORDER):
        for obj in stale[kind]:
            _delete(api, kind, obj, say, counts)
    return counts


def _delete(api: NetBox, kind: str, obj: dict, say: Say, counts: dict) -> None:
    """Delete a dciab-tagged object dciab.yaml no longer has; a refusal is reported and counted
    as a failure, so the ipam step exits 1 (the object stays, and a rerun tries again)."""
    label = f"{NOUNS[kind]} {obj.get('display') or obj['id']}"
    status, data = api.request("DELETE", f"{ENDPOINTS[kind]}{obj['id']}/")
    if status == 204:
        say(f"ipam: deleted {label} (tagged {TAG}, no longer in dciab.yaml)")
        counts["deleted"] += 1
    else:
        # A site that still holds someone else's objects, say: left, said and failed.
        say(f"ipam: couldn't delete {label} (no longer in dciab.yaml): NetBox said {status} {_message(data)}")
        counts["failed"] += 1


def main_seed(doc: dict, conf: Path, timeout: float, say: Say = _say) -> int:
    """The ipam step: NetBox ready, then the seed. Exit code: 0 done, 1 not ready or a change
    NetBox refused."""
    api = NetBox(render.ipam_url(doc), token(conf))
    try:
        status = wait(api, timeout, say)
        say(f"ready: IPAM (NetBox {status.get('netbox-version')} on {api.url})")
        counts = seed(api, doc, say)
    except IpamError as exc:
        print(f"dciab services: ipam: {exc} (podman logs {render.IPAM_POD}-netbox)", file=sys.stderr)
        return 1
    changed = counts["created"] + counts["updated"] + counts["deleted"]
    if changed:
        say(f"ipam: NetBox seeded from dciab.yaml: {counts['created']} created, {counts['updated']} updated, "
            f"{counts['deleted']} deleted, {counts['unchanged']} unchanged")
    else:
        say(f"ipam: NetBox unchanged ({counts['unchanged']} objects match dciab.yaml)")
    if counts["kept"]:
        say(f"ipam: {counts['kept']} objects match the config but aren't tagged {TAG}: left as they are")
    if counts["failed"]:
        print(f"dciab services: ipam: NetBox refused {counts['failed']} changes (above)", file=sys.stderr)
        return 1
    return 0
