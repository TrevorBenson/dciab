"""dciab validate --live, against local fake servers. Nothing here touches a real network."""

import base64
import copy
import hashlib
import json
import shutil
import socket
import ssl
import struct
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from conftest import ROOT, errors, load_example, warnings
from dciab_validate import live, probes
from dciab_validate.probes import ProbeError

TOKEN = "not-a-real-token"      # what conftest's Site puts in DCIAB_PVE_TOKEN
FILE_SECRET = "not-a-real-secret"  # what conftest's Site writes into every secret file


# --- a self-signed certificate ------------------------------------------------------------

@pytest.fixture(scope="session")
def cert(tmp_path_factory):
    if not shutil.which("openssl"):
        pytest.skip("openssl is needed to make a test certificate")
    d = tmp_path_factory.mktemp("tls")
    key, crt = d / "key.pem", d / "cert.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
         "-subj", "/CN=localhost", "-keyout", str(key), "-out", str(crt),
         "-addext", "subjectAltName=IP:127.0.0.1,DNS:localhost",
         "-addext", "basicConstraints=critical,CA:TRUE",
         "-addext", "keyUsage=critical,digitalSignature,keyCertSign",
         "-addext", "extendedKeyUsage=serverAuth"],
        check=True, capture_output=True)
    der = ssl.PEM_cert_to_DER_cert(crt.read_text())
    sha256 = hashlib.sha256(der).hexdigest().upper()
    sha1 = hashlib.sha1(der).hexdigest().upper()
    pair = lambda h: ":".join(h[i:i + 2] for i in range(0, len(h), 2))  # noqa: E731
    return {"key": key, "crt": crt, "sha256": pair(sha256), "sha1": pair(sha1)}


WRONG_PIN = ":".join(["AB"] * 32)


# --- a fake HTTPS server: routes map (method, path) to (status, json) ------------------------------

class FakeHTTPS:
    def __init__(self, cert, routes, auth=None):
        self.routes = routes
        self.auth = auth          # header value every path except the open ones must carry
        self.open_paths = {"/redfish/v1/", "/api/session"}
        self.seen = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _serve(self):
                fake.seen.append((self.command, self.path, dict(self.headers)))
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    self.rfile.read(n)
                key = (self.command, self.path)
                if key not in fake.routes:
                    return self._send(404, {"error": "not found"})
                if fake.auth and self.path not in fake.open_paths:
                    got = self.headers.get("Authorization") or self.headers.get("vmware-api-session-id")
                    if got not in fake.auth:
                        return self._send(401, {"error": "unauthorized"})
                status, body = fake.routes[key]
                if callable(body):
                    status, body = body(self)
                self._send(status, body)

            def _send(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_DELETE = _serve

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(cert["crt"]), str(cert["key"]))
        self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def servers():
    made = []

    def make(cert, routes, auth=None):
        s = FakeHTTPS(cert, routes, auth)
        made.append(s)
        return s

    yield make
    for s in made:
        s.close()


# --- Proxmox -----------------------------------------------------------------------------------

def pve_routes(template=1, storage="local-lvm", bridge="vmbr0", status3="online"):
    routes = {
        ("GET", "/api2/json/version"): (200, {"data": {"version": "9.1.1"}}),
        ("GET", "/api2/json/nodes"): (200, {"data": [
            {"node": "pve01", "status": "online"}, {"node": "pve02", "status": "online"},
            {"node": "pve03", "status": status3}]}),
        ("GET", "/api2/json/nodes/pve01/qemu"): (200, {"data": [
            {"vmid": 9010, "template": template}, {"vmid": 100}]}),
    }
    for n in ("pve01", "pve02", "pve03"):
        routes[("GET", f"/api2/json/nodes/{n}/storage")] = (200, {"data": [{"storage": "local"}, {"storage": storage}]})
        routes[("GET", f"/api2/json/nodes/{n}/network")] = (200, {"data": [
            {"iface": "eno1", "type": "eth"}, {"iface": bridge, "type": "bridge"}]})
    add_permissions(routes, load_example("proxmox-bare")["spec"]["platform"]["proxmox"])
    return routes


def add_permissions(routes, px, drop=None, extra_root=None):
    """GET /access/permissions?path=... answers: exactly docs/PROXMOX.md's grants."""
    from urllib.parse import quote

    from dciab_validate.proxmox_privs import grants
    for g in grants(px):
        # As the API answers: each held privilege maps to the propagate flag (0 when the grant
        # does not propagate), so a 0 must still count as held.
        privs = {p: int(g.propagate) for p in g.privileges if p != drop}
        routes[("GET", f"/api2/json/access/permissions?path={quote(g.path, safe='')}")] = (200, {"data": {g.path: privs}})
    routes[("GET", "/api2/json/access/permissions?path=%2F")] = (200, {"data": {"/": extra_root or {}}})


PVE_AUTH = {f"PVEAPIToken=dciab@pve!capmox={TOKEN}"}
CSI_TOKEN = "not-a-real-csi-token"   # tests/conftest.py's DCIAB_PVE_CSI_TOKEN


def add_csi_permissions(routes, csi, drop=None, shared=0):
    """Add the Proxmox CSI token's grants to the permission answers (one server answers both
    tokens, so the privileges of a shared path are merged), and GET /storage/<id>. Proxmox
    leaves shared out for node-local storage."""
    from urllib.parse import quote
    conf = {"storage": csi["storage"], "type": "rbd" if shared else "lvmthin"}
    if shared:
        conf["shared"] = 1
    routes[("GET", f"/api2/json/storage/{quote(csi['storage'])}")] = (200, {"data": conf})

    from dciab_validate.proxmox_privs import csi_grants
    for g in csi_grants(csi):
        key = ("GET", f"/api2/json/access/permissions?path={quote(g.path, safe='')}")
        privs = dict(routes.get(key, (200, {"data": {g.path: {}}}))[1]["data"][g.path])
        privs.update({p: int(g.propagate) for p in g.privileges if p != drop})
        routes[key] = (200, {"data": {g.path: privs}})


def with_proxmox_csi(spec):
    """proxmox-bare with the Proxmox CSI plugin on local-lvm, under its own token."""
    spec["storage"]["block"] = {"provider": "proxmox-csi", "proxmoxCSI": {
        "storage": "local-lvm", "shared": False,
        "credentials": {"tokenID": "csi@pve!dciab", "tokenSecret": {"env": "DCIAB_PVE_CSI_TOKEN"}}}}
    return spec


def proxmox_spec(port, pin):
    spec = copy.deepcopy(load_example("proxmox-bare")["spec"])
    # The live Proxmox checks run against a three-node cluster (pve_routes); the example
    # lists only pve01 because its hosts aren't clustered.
    spec["platform"]["proxmox"]["nodes"] = ["pve01", "pve02", "pve03"]
    spec["platform"]["proxmox"]["url"] = f"https://127.0.0.1:{port}"
    spec["platform"]["proxmox"]["tlsFingerprint"] = pin
    spec["platform"]["proxmox"]["credentials"]["tokenSecret"] = {"env": "DCIAB_PVE_TOKEN"}
    return spec


def test_proxmox_all_good(cert, servers, monkeypatch, tmp_path):
    monkeypatch.setenv("DCIAB_PVE_TOKEN", TOKEN + "\n")
    srv = servers(cert, pve_routes(), PVE_AUTH)
    r = live.check_proxmox(proxmox_spec(srv.port, cert["sha256"]), tmp_path, 3)
    assert r.findings == []
    assert any("Proxmox VE 9.1.1" in n and "dciab@pve!capmox" in n for n in r.notes)


def test_proxmox_sha1_pin_works(cert, servers, monkeypatch, tmp_path):
    monkeypatch.setenv("DCIAB_PVE_TOKEN", TOKEN)
    srv = servers(cert, pve_routes(), PVE_AUTH)
    assert live.check_proxmox(proxmox_spec(srv.port, cert["sha1"]), tmp_path, 3).findings == []


def test_proxmox_wrong_pin_sends_no_token(cert, servers, monkeypatch, tmp_path):
    monkeypatch.setenv("DCIAB_PVE_TOKEN", TOKEN)
    srv = servers(cert, pve_routes(), PVE_AUTH)
    r = live.check_proxmox(proxmox_spec(srv.port, WRONG_PIN), tmp_path, 3)
    [f] = r.findings
    assert f.path == ("spec", "platform", "proxmox", "url")
    assert "not the pinned one" in f.found and cert["sha256"] in f.found
    assert srv.seen == []  # the token never left this host


def test_proxmox_bad_token(cert, servers, monkeypatch, tmp_path):
    monkeypatch.setenv("DCIAB_PVE_TOKEN", "wrong-token-SECRET")
    srv = servers(cert, pve_routes(), PVE_AUTH)
    r = live.check_proxmox(proxmox_spec(srv.port, cert["sha256"]), tmp_path, 3)
    [f] = r.findings
    assert f.path[-2:] == ("credentials", "tokenID") and "HTTP 401" in f.found
    assert "SECRET" not in f.found + f.fix and "env DCIAB_PVE_TOKEN" in f.fix


def test_proxmox_missing_things(cert, servers, monkeypatch, tmp_path):
    monkeypatch.setenv("DCIAB_PVE_TOKEN", TOKEN)
    srv = servers(cert, pve_routes(template=0, storage="ceph", bridge="vmbr1", status3="offline"), PVE_AUTH)
    spec = proxmox_spec(srv.port, cert["sha256"])
    spec["platform"]["proxmox"]["nodes"].append("pve09")
    r = live.check_proxmox(spec, tmp_path, 3)
    by = {f.path[-1]: f for f in r.findings}
    assert "not a template" in by["templateID"].found
    assert "local-lvm: no such storage" in by["storage"].found
    assert "vmbr0: no such bridge" in by["bridge"].found and "vmbr1" in by["bridge"].fix
    assert "not a node" in by[3].found
    assert [f for f in r.findings if f.severity == "warning" and "offline" in f.found]


def test_proxmox_unreadable_storage_is_an_error(cert, servers, monkeypatch, tmp_path):
    monkeypatch.setenv("DCIAB_PVE_TOKEN", TOKEN)
    routes = pve_routes()
    routes[("GET", "/api2/json/nodes/pve02/storage")] = (403, {"data": None})
    srv = servers(cert, routes, PVE_AUTH)
    [f] = live.check_proxmox(proxmox_spec(srv.port, cert["sha256"]), tmp_path, 3).findings
    assert "can't read /nodes/pve02/storage (HTTP 403)" in f.found


def test_proxmox_template_id_missing(cert, servers, monkeypatch, tmp_path):
    monkeypatch.setenv("DCIAB_PVE_TOKEN", TOKEN)
    srv = servers(cert, pve_routes(), PVE_AUTH)
    spec = proxmox_spec(srv.port, cert["sha256"])
    spec["platform"]["proxmox"]["templateID"] = 9999
    [f] = live.check_proxmox(spec, tmp_path, 3).findings
    assert "9999: no VM with this ID on pve01" in f.found


def test_proxmox_template_node_not_online_is_a_note(cert, servers, monkeypatch, tmp_path):
    """#285: a fresh install can report its node as unknown; the template check says it was skipped."""
    monkeypatch.setenv("DCIAB_PVE_TOKEN", TOKEN)
    routes = pve_routes()
    routes[("GET", "/api2/json/nodes")] = (200, {"data": [
        {"node": "pve01", "status": "unknown"}, {"node": "pve02", "status": "online"},
        {"node": "pve03", "status": "online"}]})
    srv = servers(cert, routes, PVE_AUTH)
    r = live.check_proxmox(proxmox_spec(srv.port, cert["sha256"]), tmp_path, 3)
    assert [f.path[-1] for f in r.findings] == [0] and "pve01 is unknown" in r.findings[0].found
    assert any("node template check skipped: templateNode pve01 is unknown, not online, so templateID 9010 "
               "wasn't checked" in n for n in r.notes)
    assert not any(p.startswith("/api2/json/nodes/pve01/qemu") for _, p, _ in srv.seen)


def test_proxmox_node_status_is_cleaned_in_the_not_online_warning(cert, servers, monkeypatch, tmp_path):
    """#388: the node's status comes from the server; printed through clean() like the #285 note."""
    monkeypatch.setenv("DCIAB_PVE_TOKEN", TOKEN)
    routes = pve_routes()
    routes[("GET", "/api2/json/nodes")] = (200, {"data": [
        {"node": "pve01", "status": "online"}, {"node": "pve02", "status": "gone\x1b[2J\n" + "x" * 300},
        {"node": "pve03", "status": "online"}]})
    srv = servers(cert, routes, PVE_AUTH)
    r = live.check_proxmox(proxmox_spec(srv.port, cert["sha256"]), tmp_path, 3)
    [f] = [f for f in r.findings if f.severity == "warning" and f.found.startswith("pve02 is ")]
    assert f.found == "pve02 is " + live.clean("gone\x1b[2J\n" + "x" * 300)
    assert "\x1b" not in f.found and "\n" not in f.found


def test_proxmox_online_template_node_gives_no_skip_note(cert, servers, monkeypatch, tmp_path):
    monkeypatch.setenv("DCIAB_PVE_TOKEN", TOKEN)
    srv = servers(cert, pve_routes(), PVE_AUTH)
    r = live.check_proxmox(proxmox_spec(srv.port, cert["sha256"]), tmp_path, 3)
    assert not any("template check skipped" in n for n in r.notes)


SHA_NOW = "a" * 64      # the disk bundle.lock pins
SHA_OLD = "b" * 64      # another node disk


def with_template_config(routes, description, name="dciab-node-x", status=200):
    routes[("GET", "/api2/json/nodes/pve01/qemu/9010/config")] = (
        status, {"data": {"name": name, "template": 1, "scsi0": "local-lvm:base-9010-disk-0",
                          "description": description} if status == 200 else None})
    return routes


def test_proxmox_template_of_this_disk_passes(cert, servers, monkeypatch, tmp_path):
    from dciab_templates.publish import description
    monkeypatch.setenv("DCIAB_PVE_TOKEN", TOKEN)
    srv = servers(cert, with_template_config(pve_routes(), description(SHA_NOW, "ref")), PVE_AUTH)
    r = live.check_proxmox(proxmox_spec(srv.port, cert["sha256"]), tmp_path, 3, disk_sha=SHA_NOW)
    assert r.findings == [] and not any("node disk" in n for n in r.notes)


def test_proxmox_template_of_another_disk_is_a_warning(cert, servers, monkeypatch, tmp_path):
    """#286: dciab templates writes the disk's sha256 into the description; another one warns."""
    from dciab_templates.publish import description
    monkeypatch.setenv("DCIAB_PVE_TOKEN", TOKEN)
    routes = with_template_config(pve_routes(), description(SHA_OLD, "ref"), name="dciab-node-bbbbbbbbbbbb")
    srv = servers(cert, routes, PVE_AUTH)
    [f] = live.check_proxmox(proxmox_spec(srv.port, cert["sha256"]), tmp_path, 3, disk_sha=SHA_NOW).findings
    assert f.severity == "warning" and f.path == ("spec", "platform", "proxmox", "templateID")
    assert "template 9010 (dciab-node-bbbbbbbbbbbb) on pve01 holds another node disk" in f.found
    assert "dciab-node-aaaaaaaaaaaa" in f.found and "dciab templates" in f.fix


@pytest.mark.parametrize("desc", ["", "Rocky 10 built by hand", "sha256: " + SHA_OLD])
def test_proxmox_template_dciab_didnt_make_is_a_note(cert, servers, monkeypatch, tmp_path, desc):
    monkeypatch.setenv("DCIAB_PVE_TOKEN", TOKEN)
    srv = servers(cert, with_template_config(pve_routes(), desc, name="rocky10"), PVE_AUTH)
    r = live.check_proxmox(proxmox_spec(srv.port, cert["sha256"]), tmp_path, 3, disk_sha=SHA_NOW)
    assert r.findings == []
    assert any("template 9010 (rocky10) wasn't made by dciab templates" in n for n in r.notes)


def test_proxmox_template_config_unreadable_is_a_note(cert, servers, monkeypatch, tmp_path):
    monkeypatch.setenv("DCIAB_PVE_TOKEN", TOKEN)
    srv = servers(cert, with_template_config(pve_routes(), "", status=403), PVE_AUTH)
    r = live.check_proxmox(proxmox_spec(srv.port, cert["sha256"]), tmp_path, 3, disk_sha=SHA_NOW)
    assert r.findings == [] and any("couldn't read template 9010's config (HTTP 403)" in n for n in r.notes)


def test_template_disk_config_timeout_is_a_note_and_stays_local():
    """A failed config read (timeout, refused) is a note from the disk check alone: it must not
    reach check_proxmox's handler, which would skip the storage, bridge and token checks."""
    from dciab_validate.probes import ProbeError

    def get(path):
        raise ProbeError("timed out")
    r = live.Results()
    live.check_template_disk({"templateNode": "pve01", "templateID": 9010}, get, r,
                             ("spec", "platform", "proxmox"), SHA_NOW)
    assert r.findings == []
    assert any("couldn't read template 9010's config (timed out)" in n for n in r.notes)


def test_proxmox_no_disk_pinned_skips_the_disk_check(cert, servers, monkeypatch, tmp_path):
    monkeypatch.setenv("DCIAB_PVE_TOKEN", TOKEN)
    srv = servers(cert, pve_routes(), PVE_AUTH)
    r = live.check_proxmox(proxmox_spec(srv.port, cert["sha256"]), tmp_path, 3)
    assert r.findings == [] and not any("node disk" in n for n in r.notes)
    assert not any(p.endswith("/qemu/9010/config") for _, p, _ in srv.seen)


def test_node_disk_sha_reads_the_bundle_lock_pin(tmp_path):
    import yaml
    assert live.node_disk_sha(None) is None
    assert live.node_disk_sha(tmp_path) is None                       # no bundle.lock
    lock = yaml.safe_load((ROOT / "bundle.lock").read_text())
    for sha, want in (("", None), ("XYZ", None), ("A" * 64, None), (SHA_NOW, SHA_NOW)):
        lock["nodeImages"]["published"]["disks"]["proxmox"]["sha256"] = sha
        (tmp_path / "bundle.lock").write_text(yaml.safe_dump(lock))
        assert live.node_disk_sha(tmp_path) == want


def test_run_passes_the_pinned_disk_to_the_proxmox_check(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(live, "node_disk_sha", lambda root: f"sha-of-{root}")
    monkeypatch.setattr(live, "tasks", lambda spec, d, t, state, disk_sha: seen.setdefault("sha", disk_sha) and [])
    doc = load_example("proxmox")
    doc["spec"]["network"]["upstreamResolvers"] = ["10.0.0.1"]
    live.run(doc, tmp_path / "dciab.yaml", 1, tmp_path, root=tmp_path)
    assert seen["sha"] == f"sha-of-{tmp_path}"


def test_proxmox_unreachable(cert, monkeypatch, tmp_path):
    monkeypatch.setenv("DCIAB_PVE_TOKEN", TOKEN)
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    [f] = live.check_proxmox(proxmox_spec(port, cert["sha256"]), tmp_path, 1).findings
    assert "cannot connect" in f.found


# --- vSphere -----------------------------------------------------------------------------------

SESSION = "sess-123"


def vsphere_routes(template=True, datastore=True):
    q = "&datacenters=datacenter-1"
    return {
        ("POST", "/api/session"): (0, lambda h: (201, SESSION) if h.headers.get("Authorization") ==
                                   "Basic " + base64.b64encode(f"dciab@vsphere.local:{FILE_SECRET}".encode()).decode()
                                   else (401, {"error": "bad"})),
        ("DELETE", "/api/session"): (204, None),
        ("GET", "/api/vcenter/datacenter?names=DC1"): (200, [{"datacenter": "datacenter-1", "name": "DC1"}]),
        ("GET", "/api/vcenter/cluster?names=Cluster1" + q): (200, [{"cluster": "domain-c1"}]),
        ("GET", "/api/vcenter/resource-pool?names=dciab&clusters=domain-c1"): (200, [{"resource_pool": "rp-1"}]),
        ("GET", "/api/vcenter/datastore?names=vsanDatastore" + q): (200, [{"datastore": "ds-1"}] if datastore else []),
        ("GET", "/api/vcenter/network?names=dciab-nodes-110" + q): (200, [{"network": "net-1"}]),
        ("GET", "/api/vcenter/folder?names=dciab" + q + "&type=VIRTUAL_MACHINE"): (200, [{"folder": "group-v1"}]),
        ("GET", "/api/vcenter/vm?names=dciab-node-v1.36.6" + q): (200, [{"vm": "vm-1"}] if template else []),
    }


@pytest.fixture
def vsphere_spec(site, monkeypatch, cert):
    spec = copy.deepcopy(load_example("vsphere")["spec"])
    vs = spec["platform"]["vsphere"]
    vs.update({"server": "localhost", "thumbprint": cert["sha256"], "datacenter": "DC1", "cluster": "Cluster1",
               "datastore": "vsanDatastore", "folder": "/DC1/vm/dciab", "resourcePool": "/DC1/host/Cluster1/Resources/dciab",
               "network": "dciab-nodes-110", "template": "dciab-node-v1.36.6"})
    vs["credentials"] = {"username": "dciab@vsphere.local", "password": {"file": "./secrets/vsphere.pw"}}
    return spec


def test_vsphere_all_good(cert, servers, site, vsphere_spec, monkeypatch):
    srv = servers(cert, vsphere_routes(), {SESSION})
    monkeypatch.setattr(live, "VSPHERE_PORT", srv.port)
    r = live.check_vsphere(vsphere_spec, site.dir, 3)
    assert r.findings == [], r.findings
    assert ("DELETE", "/api/session") in [(m, p) for m, p, _ in srv.seen]


def test_vsphere_missing_datastore_and_template(cert, servers, site, vsphere_spec, monkeypatch):
    srv = servers(cert, vsphere_routes(template=False, datastore=False), {SESSION})
    monkeypatch.setattr(live, "VSPHERE_PORT", srv.port)
    r = live.check_vsphere(vsphere_spec, site.dir, 3)
    assert [f.path[-1] for f in r.findings if f.severity == "error"] == ["datastore"]
    assert [f.path[-1] for f in r.findings if f.severity == "warning"] == ["template"]


def test_vsphere_bad_password(cert, servers, site, vsphere_spec, monkeypatch):
    (site.dir / "secrets" / "vsphere.pw").write_text("wrong-SECRET\n")
    srv = servers(cert, vsphere_routes(), {SESSION})
    monkeypatch.setattr(live, "VSPHERE_PORT", srv.port)
    [f] = live.check_vsphere(vsphere_spec, site.dir, 3).findings
    assert "rejected dciab@vsphere.local" in f.found and "SECRET" not in f.found + f.fix


def test_vsphere_unknown_datacenter(cert, servers, site, vsphere_spec, monkeypatch):
    vsphere_spec["platform"]["vsphere"]["datacenter"] = "DC9"
    routes = vsphere_routes()
    routes[("GET", "/api/vcenter/datacenter?names=DC9")] = (200, [])
    srv = servers(cert, routes, {SESSION})
    monkeypatch.setattr(live, "VSPHERE_PORT", srv.port)
    [f] = live.check_vsphere(vsphere_spec, site.dir, 3).findings
    assert f.path[-1] == "datacenter"


# --- Redfish ------------------------------------------------------------------------------------

BMC_AUTH = {"Basic " + base64.b64encode(f"dciab:{FILE_SECRET}".encode()).decode()}
SYS = "/redfish/v1/Systems/System.Embedded.1"


def redfish_routes(media="system", types=("CD", "USBStick")):
    routes = {
        ("GET", "/redfish/v1/"): (200, {"RedfishVersion": "1.17.0"}),
        ("GET", "/redfish/v1/Systems"): (200, {"Members": [{"@odata.id": SYS}]}),
        ("GET", "/redfish/v1/Managers/iDRAC.Embedded.1"): (200, {"VirtualMedia": {"@odata.id": "/redfish/v1/Managers/iDRAC.Embedded.1/VirtualMedia"}}),
        ("GET", "/redfish/v1/Managers/iDRAC.Embedded.1/VirtualMedia"): (200, {"Members": [{"@odata.id": "/vm/1"}]}),
        ("GET", SYS + "/VirtualMedia"): (200, {"Members": [{"@odata.id": "/vm/1"}]}),
        ("GET", "/vm/1"): (200, {"MediaTypes": list(types)}),
    }
    system = {"Links": {"ManagedBy": [{"@odata.id": "/redfish/v1/Managers/iDRAC.Embedded.1"}]}}
    if media == "system":
        system["VirtualMedia"] = {"@odata.id": SYS + "/VirtualMedia"}
    elif media == "none":
        system["Links"] = {}
    routes[("GET", SYS)] = (200, system)
    return routes


def bmc_host(port, cert, trust="pin"):
    h = {"name": "pve01", "bmc": {"address": f"redfish-virtualmedia+https://127.0.0.1:{port}{SYS}",
                                  "credentials": {"username": "dciab", "password": {"file": "./secrets/bmc/pve01"}}}}
    if trust == "pin":
        h["bmc"]["tlsFingerprint"] = cert["sha256"]
    else:
        h["bmc"]["caBundle"] = {"file": str(cert["crt"])}
    return h


P = ("spec", "hypervisors", "hosts", 0, "bmc")


@pytest.mark.parametrize("media", ["system", "manager"])
def test_redfish_all_good(cert, servers, site, media):
    srv = servers(cert, redfish_routes(media), BMC_AUTH)
    r = live.check_redfish(P, bmc_host(srv.port, cert), site.dir, 3)
    assert r.findings == [] and any("virtual media /vm/1" in n for n in r.notes)


def test_redfish_root_that_needs_credentials(cert, servers, site):
    srv = servers(cert, redfish_routes(), BMC_AUTH)
    srv.open_paths = set()
    assert live.check_redfish(P, bmc_host(srv.port, cert), site.dir, 3).findings == []


def test_redfish_ca_bundle(cert, servers, site):
    srv = servers(cert, redfish_routes(), BMC_AUTH)
    assert live.check_redfish(P, bmc_host(srv.port, cert, trust="ca"), site.dir, 3).findings == []


def test_redfish_untrusted_certificate(cert, servers, site, tmp_path):
    other = tmp_path / "other-ca.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=other",
                    "-keyout", str(tmp_path / "k"), "-out", str(other)], check=True, capture_output=True)
    srv = servers(cert, redfish_routes(), BMC_AUTH)
    h = bmc_host(srv.port, cert, trust="ca")
    h["bmc"]["caBundle"]["file"] = str(other)
    [f] = live.check_redfish(P, h, site.dir, 3).findings
    assert "not trusted" in f.found and srv.seen == []


def test_redfish_bad_password(cert, servers, site):
    (site.dir / "secrets" / "bmc" / "pve01").write_text("wrong-SECRET\n")
    srv = servers(cert, redfish_routes(), BMC_AUTH)
    [f] = live.check_redfish(P, bmc_host(srv.port, cert), site.dir, 3).findings
    assert f.path == P + ("credentials", "username") and "SECRET" not in f.found + f.fix


def test_redfish_wrong_system(cert, servers, site):
    srv = servers(cert, redfish_routes(), BMC_AUTH)
    h = bmc_host(srv.port, cert)
    h["bmc"]["address"] = h["bmc"]["address"].replace("System.Embedded.1", "System.9")
    [f] = live.check_redfish(P, h, site.dir, 3).findings
    assert "no system /redfish/v1/Systems/System.9" in f.found and SYS in f.fix


def test_redfish_no_virtual_media(cert, servers, site):
    srv = servers(cert, redfish_routes("none"), BMC_AUTH)
    [f] = live.check_redfish(P, bmc_host(srv.port, cert), site.dir, 3).findings
    assert "no virtual media" in f.found


def test_redfish_virtual_media_without_cd(cert, servers, site):
    srv = servers(cert, redfish_routes(types=("USBStick",)), BMC_AUTH)
    [f] = live.check_redfish(P, bmc_host(srv.port, cert), site.dir, 3).findings
    assert "no CD or DVD" in f.found


# --- NTP and DNS fakes ------------------------------------------------------------------------------

class FakeUDP:
    def __init__(self, reply):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.reply = reply
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        while True:
            try:
                data, addr = self.sock.recvfrom(4096)
            except OSError:
                return
            out = self.reply(data)
            if out is not None:
                self.sock.sendto(out, addr)

    def close(self):
        self.sock.close()


@pytest.fixture
def udp():
    made = []

    def make(reply):
        s = FakeUDP(reply)
        made.append(s)
        return s

    yield make
    for s in made:
        s.close()


def ntp_reply(skew=0.0, stratum=2, mode=4, leap=0):
    def reply(data):
        now = time.time() + skew
        ts = probes._to_ntp(now)
        return bytes([(leap << 6) | 0x20 | mode, stratum, 6, 0xEC]) + b"\0" * 8 + b"LOCL" + ts + data[40:48] + ts + ts
    return reply


def test_ntp_offset_reported(udp, monkeypatch):
    srv = udp(ntp_reply(skew=0.0))
    monkeypatch.setattr(probes, "NTP_PORT", srv.port)
    r = live.check_ntp(("spec", "network", "ntpServers", 0), "127.0.0.1", 2)
    assert r.findings == [] and any("stratum 2" in n and "offset" in n for n in r.notes)


def test_ntp_big_offset_is_a_warning(udp, monkeypatch):
    srv = udp(ntp_reply(skew=30.0))
    monkeypatch.setattr(probes, "NTP_PORT", srv.port)
    [f] = live.check_ntp(("spec", "network", "ntpServers", 0), "127.0.0.1", 2).findings
    # The fake server stamps its own clock: the measured offset is 30 s minus half the round trip,
    # which a loaded machine (pytest -n) can stretch past a millisecond, so compare numerically.
    import re
    m = re.search(r"is ([+-][0-9.]+)s from", f.found)
    assert f.severity == "warning" and m and abs(float(m.group(1)) - 30.0) < 1.0, f.found


@pytest.mark.parametrize("kwargs,text", [({"stratum": 0}, "kiss-o'-death"), ({"stratum": 16}, "not synchronized"),
                                         ({"mode": 3}, "mode 3"), ({"leap": 3}, "leap indicator 3")])
def test_ntp_bad_answers(udp, monkeypatch, kwargs, text):
    srv = udp(ntp_reply(**kwargs))
    monkeypatch.setattr(probes, "NTP_PORT", srv.port)
    with pytest.raises(ProbeError, match=text):
        probes.sntp_offset("127.0.0.1", 2)


def test_ntp_unreachable_is_an_error(udp, monkeypatch):
    srv = udp(lambda data: None)
    monkeypatch.setattr(probes, "NTP_PORT", srv.port)
    [f] = live.check_ntp(("spec", "network", "ntpServers", 0), "127.0.0.1", 0.3).findings
    assert f.severity == "error" and "no NTP answer" in f.found


def test_ntp_targets_follow_who_serves_time():
    bare = load_example("proxmox-bare")["spec"]
    assert live.ntp_targets(bare) == []  # isolated: upstream is empty, the servers are DCiaB's own
    bare["time"]["upstream"] = ["ntp.example.org"]
    assert live.ntp_targets(bare) == [(("spec", "time", "upstream", 0), "ntp.example.org")]
    plain = load_example("vsphere")["spec"]
    assert [p[1] for p in live.ntp_targets(plain)] == plain["time"]["servers"]


def dns_reply(rcode=0, answers=(1,), ra=True):
    """Answers with one record per entry in `answers` (its type: 1 = A, 5 = CNAME)."""
    def reply(data):
        qid, question = data[:2], data[12:]
        flags = 0x8100 | (0x80 if ra else 0) | rcode
        records = b""
        for rtype in answers:
            rdata = b"\x0a\x00\x00\x01" if rtype == 1 else b"\x02vc\xc0\x0c"
            records += b"\xc0\x0c" + struct.pack("!HHIH", rtype, 1, 300, len(rdata)) + rdata
        return qid + struct.pack("!HHHHH", flags, 1, len(answers), 0, 0) + question + records
    return reply


def test_dns_query_packet():
    q = probes.build_query("vc.example.net", probes.TYPE_A, 0x1234)
    assert q[:12] == bytes.fromhex("123401000001000000000000")
    assert q[12:] == b"\x02vc\x07example\x03net\x00\x00\x01\x00\x01"


def test_dns_answers(udp, monkeypatch):
    srv = udp(dns_reply())
    monkeypatch.setattr(probes, "DNS_PORT", srv.port)
    r = live.check_dns(("spec", "network", "upstreamResolvers", 0), "127.0.0.1", ["vc.example.net"], 2)
    assert r.findings == [] and any("vc.example.net" in n for n in r.notes)


def test_dns_nxdomain_is_a_warning(udp, monkeypatch):
    srv = udp(dns_reply(rcode=3, answers=()))
    monkeypatch.setattr(probes, "DNS_PORT", srv.port)
    [f] = live.check_dns(("spec", "network", "upstreamResolvers", 0), "127.0.0.1", ["vc.example.net"], 2).findings
    assert f.severity == "warning" and "NXDOMAIN" in f.found


def test_dns_cname_only_is_a_warning(udp, monkeypatch):
    srv = udp(dns_reply(answers=(5,)))
    monkeypatch.setattr(probes, "DNS_PORT", srv.port)
    [f] = live.check_dns(("spec", "network", "upstreamResolvers", 0), "127.0.0.1", ["vc.example.net"], 2).findings
    assert f.severity == "warning" and "no address for vc.example.net" in f.found


def test_dns_cname_then_a_counts(udp, monkeypatch):
    srv = udp(dns_reply(answers=(5, 1)))
    monkeypatch.setattr(probes, "DNS_PORT", srv.port)
    assert probes.dns_query("127.0.0.1", "vc.example.net", probes.TYPE_A, 2) == ("NOERROR", 1)


def test_dns_without_recursion_is_an_error(udp, monkeypatch):
    srv = udp(dns_reply(ra=False))
    monkeypatch.setattr(probes, "DNS_PORT", srv.port)
    [f] = live.check_dns(("spec", "network", "upstreamResolvers", 0), "127.0.0.1", ["vc.example.net"], 2).findings
    assert f.severity == "error" and "without recursion" in f.found


def test_dns_refused_is_an_error(udp, monkeypatch):
    srv = udp(dns_reply(rcode=5, answers=()))
    monkeypatch.setattr(probes, "DNS_PORT", srv.port)
    [f] = live.check_dns(("spec", "network", "upstreamResolvers", 0), "127.0.0.1", [], 2).findings
    assert f.severity == "error" and "refused" in f.found


def test_dns_silent_is_an_error(udp, monkeypatch):
    srv = udp(lambda data: None)
    monkeypatch.setattr(probes, "DNS_PORT", srv.port)
    [f] = live.check_dns(("spec", "network", "upstreamResolvers", 0), "127.0.0.1", [], 0.3).findings
    assert "no DNS answer" in f.found


def test_dns_names_skip_the_site_domain_and_addresses():
    spec = load_example("vsphere")["spec"]
    names = live.dns_names(spec)
    assert spec["platform"]["vsphere"]["server"] in names or spec["platform"]["vsphere"]["server"].endswith(
        "." + spec["network"]["domain"])
    assert all(not n.endswith("." + spec["network"]["domain"]) for n in names)
    assert not any(n[0].isdigit() and n.replace(".", "").isdigit() for n in names)


# --- unused-address probes --------------------------------------------------------------------------

def test_address_probes_skipped_without_the_interface(monkeypatch):
    monkeypatch.setattr(probes, "find_interface", lambda want: None)
    r = live.check_addresses(load_example("proxmox")["spec"], 1)
    assert r.findings == [] and any("skipped" in n for n in r.notes)


def test_find_interface_by_name_and_mac(tmp_path):
    (tmp_path / "eno1").mkdir()
    (tmp_path / "eno1" / "address").write_text("B8:CA:3A:00:00:05\n")
    assert probes.find_interface("eno1", str(tmp_path)) == "eno1"
    assert probes.find_interface("b8:ca:3a:00:00:05", str(tmp_path)) == "eno1"
    assert probes.find_interface("eno2", str(tmp_path)) is None
    assert probes.find_interface("b8:ca:3a:00:00:06", str(tmp_path)) is None


@pytest.fixture
def fake_cmds(monkeypatch):
    """Fake arping/ping/ip: addresses in `used` answer, everything else stays quiet."""
    state = {"used": set(), "gateway_up": True, "calls": [], "tools": {"arping", "ping", "ip"}, "local": "10.30.110.5",
             "arping_version": "arping from iputils 20240905"}

    def which(name):
        return f"/usr/bin/{name}" if name in state["tools"] else None

    def run_cmd(argv, timeout):
        state["calls"].append(list(argv))
        if argv[0] == "ip":
            return 0, state.get("ip") or f"2: eno1    inet {state['local']}/24 brd 10.30.110.255 scope global eno1\n"
        if argv[:2] == ["arping", "-V"]:
            return 0, state["arping_version"]
        addr = argv[-1]
        if addr == "10.30.110.1" and state["gateway_up"]:
            return (1 if argv[0] == "arping" else 0), ""
        if argv[0] == "arping":
            return (1 if addr in state["used"] else 0), ""
        return (0 if addr in state["used"] else 1), ""

    monkeypatch.setattr(probes.shutil, "which", which)
    monkeypatch.setattr(probes, "run_cmd", run_cmd)
    monkeypatch.setattr(probes, "find_interface", lambda want: "eno1" if ":" in want else state.get("sub"))
    monkeypatch.setattr(probes, "interface_up", lambda iface: True)
    return state


def test_arping_finds_a_conflict(fake_cmds):
    spec = load_example("proxmox-bare")["spec"]
    fake_cmds["used"] = {"10.30.110.25", "10.30.110.11"}
    r = live.check_addresses(spec, 1)
    paths = sorted(".".join(map(str, f.path)) for f in r.findings)
    assert paths == ["spec.clusters.infra.apiVIP", "spec.clusters.mgmt.nodeIPRange"]
    assert all("answers ARP on eno1" in f.found for f in r.findings)
    assert any("arping -D" in n for n in r.notes)
    probed = [c[-1] for c in fake_cmds["calls"] if c[0] == "arping" and c[1] == "-D"]
    assert "10.30.110.5" not in probed  # the bootstrap address is already on this host
    assert "10.30.110.53" in probed and "10.30.110.20" in probed and "10.30.110.49" in probed
    assert all("-I" in c and "eno1" in c for c in fake_cmds["calls"] if c[0] == "arping" and c[1] == "-D")


IP_TAGGED = ("1: lo    inet 127.0.0.1/8 scope host lo\n"
             "2: eno1    inet 192.168.1.9/24 brd 192.168.1.255 scope global eno1\n"
             "5: vlan110@eno1    inet 10.30.110.5/24 brd 10.30.110.255 scope global noprefixroute vlan110\n")


def test_probes_use_the_interface_that_holds_the_address_when_tagged(fake_cmds):
    """With a tagged management VLAN the appliance puts spec.bootstrap.address on vlan<id>
    (dciab_bootstrap_host.setup), not on <nic>.<vlan>: probe where the address is (#412)."""
    fake_cmds["ip"] = IP_TAGGED
    spec = load_example("proxmox-bare")["spec"]
    spec["bootstrap"]["managementVLAN"] = "tagged"
    r = live.check_addresses(spec, 1)
    assert r.findings == [] and any("on vlan110 " in n for n in r.notes)
    assert live.probe_interface(spec) == "vlan110"
    assert probes.address_interfaces("10.30.110.5") == ["vlan110"]
    assert probes.address_interfaces("10.30.110.") == []          # whole addresses only
    # Untagged: the NIC itself, wherever the address is.
    spec["bootstrap"]["managementVLAN"] = "untagged"
    assert live.probe_interface(spec) == "eno1"


def test_tagged_probes_fall_back_to_the_appliances_vlan_name(fake_cmds, monkeypatch):
    """Before the address is configured: vlan<network.nodes.vlan>, as the appliance names it;
    never <nic>.<vlan>. With neither, the NIC itself (the gateway check then says so)."""
    spec = load_example("proxmox-bare")["spec"]
    spec["bootstrap"]["managementVLAN"] = "tagged"
    fake_cmds["ip"] = "2: eno1    inet 192.168.1.9/24 scope global eno1\n"
    looked = []
    found = {"vlan110"}
    monkeypatch.setattr(probes, "find_interface",
                        lambda want: looked.append(want) or ("eno1" if ":" in want else (want if want in found else None)))
    assert live.probe_interface(spec) == "vlan110"
    assert "eno1.110" not in looked
    found.clear()
    assert live.probe_interface(spec) == "eno1"
    # The address on two interfaces: not one to choose, so the appliance's name, then the NIC.
    fake_cmds["ip"] = IP_TAGGED + "7: eth3    inet 10.30.110.5/32 scope global eth3\n"
    assert live.probe_interface(spec) == "eno1"


def test_silent_gateway_skips_the_probes(fake_cmds):
    fake_cmds["gateway_up"] = False
    r = live.check_addresses(load_example("proxmox-bare")["spec"], 1)
    [f] = r.findings
    assert f.severity == "warning" and "gateway 10.30.110.1 doesn't answer ARP" in f.found
    assert len([c for c in fake_cmds["calls"] if c[0] == "arping" and c[1] == "-D"]) == 1


def test_unknown_local_addresses_skip_the_bootstrap_address(fake_cmds):
    fake_cmds["tools"] = {"arping", "ping"}
    r = live.check_addresses(load_example("proxmox-bare")["spec"], 1)
    probed = [c[-1] for c in fake_cmds["calls"] if c[0] == "arping" and c[1] == "-D"]
    assert "10.30.110.5" not in probed and any("bootstrap address was not probed" in n for n in r.notes)


def test_large_ranges_are_capped(monkeypatch):
    monkeypatch.setattr(live, "MAX_PROBES_PER_RANGE", 4)
    spec = load_example("proxmox-bare")["spec"]
    claimed, notes = live.claimed_addresses(spec)
    assert len([p for p, _ in claimed if p == ("spec", "clusters", "infra", "nodeIPRange")]) == 4
    assert any("only the first 4" in n for n in notes)


def test_ping_fallback_without_iputils_arping(fake_cmds):
    fake_cmds["arping_version"] = "ARPing 2.21, by Thomas Habets"
    fake_cmds["used"] = {"10.30.110.10"}
    r = live.check_addresses(load_example("proxmox-bare")["spec"], 1)
    [f] = r.findings
    assert f.path == ("spec", "clusters", "mgmt", "apiVIP") and "answers ping" in f.found
    assert any("ping (ICMP" in n for n in r.notes)


def test_no_probe_tool(fake_cmds):
    fake_cmds["tools"] = {"ip"}
    r = live.check_addresses(load_example("proxmox-bare")["spec"], 1)
    assert r.findings == [] and any("neither arping" in n for n in r.notes)


def test_arping_without_permission_is_counted(fake_cmds, monkeypatch):
    real = probes.run_cmd
    monkeypatch.setattr(probes, "run_cmd", lambda argv, timeout: (2, "permission")
                        if argv[:2] == ["arping", "-D"] and argv[-1] != "10.30.110.1" else real(argv, timeout))
    r = live.check_addresses(load_example("proxmox-bare")["spec"], 1)
    [f] = r.findings
    assert f.severity == "warning" and "failed to run" in f.found and "root" in f.fix


def test_claimed_addresses_skip_metal3_clusters():
    spec = load_example("metal3-cluster")["spec"]
    paths = {p for p, _ in live.claimed_addresses(spec)[0]}
    assert not any(p[0:2] == ("spec", "workloadClusters") and
                   spec["workloadClusters"][p[2]]["class"] == "metal3" for p in paths)


# --- the CLI ---------------------------------------------------------------------------------------

def test_cli_without_live_says_so(site):
    _, report = site.validate(load_example("proxmox"))
    assert any("were not run" in n and "--live" in n for n in report["notes"])


def _validate_live(site, doc, *extra):
    import yaml
    from dciab_validate import cli
    path = site.dir / "dciab.yaml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False))
    code = cli.main([str(path), "--root", str(Path(__file__).resolve().parent.parent), "--output", "json",
                     "--live", "--timeout", "3", *extra])
    out = site.capsys.readouterr().out
    return code, json.loads(out), out


def test_cli_live_end_to_end(cert, servers, site, monkeypatch):
    monkeypatch.setattr(probes, "find_interface", lambda want: None)
    routes = pve_routes()
    # A Proxmox CSI token (its own, on local-lvm) answers from the same server.
    add_csi_permissions(routes, {"storage": "local-lvm"})
    pve = servers(cert, routes, PVE_AUTH | {f"PVEAPIToken=csi@pve!dciab={CSI_TOKEN}"})
    doc = copy.deepcopy(load_example("proxmox-bare"))
    with_proxmox_csi(doc["spec"])
    doc["spec"]["platform"]["proxmox"].update(url=f"https://127.0.0.1:{pve.port}", tlsFingerprint=cert["sha256"],
                                              credentials={"tokenID": "dciab@pve!capmox",
                                                           "tokenSecret": {"env": "DCIAB_PVE_TOKEN"}})
    for h in doc["spec"]["hypervisors"]["hosts"]:
        bmc = servers(cert, redfish_routes(), BMC_AUTH)
        h["bmc"]["address"] = f"redfish-virtualmedia+https://127.0.0.1:{bmc.port}{SYS}"
        h["bmc"].pop("caBundle", None)
        h["bmc"]["tlsFingerprint"] = cert["sha256"]
    code, report, out = _validate_live(site, doc)
    assert code == 0, report
    # Only the example's own acknowledgements (tests/test_validate.py EXPECTED_WARNINGS).
    assert errors(report) == [] and {w["path"] for w in warnings(report)} == {
        "spec.failureDomains.notHighlyAvailable", "spec.time.serveLocalClock"}
    notes = report["notes"]
    assert not any("were not run" in n for n in notes)
    assert sum("virtual media" in n for n in notes) == 3
    assert any("unused-address probes skipped" in n for n in notes)
    assert TOKEN not in out and FILE_SECRET not in out


def test_cli_live_reports_problems_with_lines(cert, servers, site, monkeypatch):
    monkeypatch.setattr(probes, "find_interface", lambda want: None)
    pve = servers(cert, pve_routes(bridge="vmbr9"), PVE_AUTH)
    doc = copy.deepcopy(load_example("proxmox"))
    doc["spec"]["platform"]["proxmox"].update(url=f"https://127.0.0.1:{pve.port}", tlsFingerprint=cert["sha256"])
    doc["spec"]["network"]["upstreamResolvers"] = []
    monkeypatch.setattr(live, "ntp_targets", lambda spec: [])
    code, report, _ = _validate_live(site, doc)
    assert code == 1
    [f] = errors(report, "spec.platform.proxmox.bridge")
    assert f["line"] is not None


def test_cli_live_waits_for_offline_errors(site, monkeypatch):
    called = []
    monkeypatch.setattr(live, "run", lambda *a: called.append(a) or ([], []))
    doc = load_example("proxmox")
    doc["spec"]["bundleVersion"] = "9.0.0"
    code, report, _ = _validate_live(site, doc)
    assert code == 1 and called == []
    assert any("live checks run once the errors above are fixed" in n for n in report["notes"])


def test_cli_live_passes_its_root_to_the_live_checks(site, monkeypatch, tmp_path_factory):
    """--root reaches live.run: its bundle.lock pins the node disk the template should hold."""
    import yaml
    from dciab_validate import cli
    root = tmp_path_factory.mktemp("archive")
    for entry in ROOT.iterdir():         # an archive at another path than this checkout
        if not entry.name.startswith("."):
            (root / entry.name).symlink_to(entry)
    got = []
    monkeypatch.setattr(live, "run", lambda doc, path, timeout, state, root=None: got.append(root) or ([], []))
    path = site.dir / "dciab.yaml"
    path.write_text(yaml.safe_dump(load_example("proxmox"), sort_keys=False))
    assert cli.main([str(path), "--live", "--root", str(root), "--output", "json"]) == 0
    site.capsys.readouterr()
    assert got == [root]


def test_cli_live_survives_a_crashing_check(site, monkeypatch):
    def boom(*a):
        raise RuntimeError("secret-ish details")
    monkeypatch.setattr(live, "check_proxmox", boom)
    monkeypatch.setattr(live, "check_redfish", lambda *a: live.Results())
    monkeypatch.setattr(live, "check_addresses", lambda *a: live.Results())
    monkeypatch.setattr(live, "ntp_targets", lambda spec: [])
    doc = load_example("proxmox")
    doc["spec"]["network"]["upstreamResolvers"] = []
    code, report, out = _validate_live(site, doc)
    assert code == 1 and "secret-ish" not in out
    assert any("Proxmox API check could not finish (RuntimeError)" in n for n in report["notes"])


def test_cli_rejects_a_bad_timeout(site):
    with pytest.raises(SystemExit):
        _validate_live(site, load_example("proxmox"), "--timeout", "0")


def test_server_values_are_cleaned_before_printing():
    assert live.clean("9.1\x1b[2J\n") == "9.1?[2J?"
    assert len(live.clean("x" * 500)) == 120


def test_proxmox_token_privileges(cert, servers, monkeypatch, tmp_path):
    monkeypatch.setenv("DCIAB_PVE_TOKEN", TOKEN)
    px_example = load_example("proxmox-bare")["spec"]["platform"]["proxmox"]
    routes = pve_routes()
    add_permissions(routes, px_example, drop="VM.Clone", extra_root={"Permissions.Modify": 1})
    srv = servers(cert, routes, PVE_AUTH)
    spec = proxmox_spec(srv.port, cert["sha256"])
    r = live.check_proxmox(spec, tmp_path, 5)
    found = " | ".join(f.found for f in r.findings)
    assert "the token lacks /vms: VM.Clone" in found
    assert "can do more than DCiaB needs: /: Permissions.Modify" in found


def test_pveum_commands_match_the_grants():
    from dciab_validate import proxmox_privs
    px = {"storage": "ceph-vm", "bridge": "vmbr0", "vlanTag": 110}
    cmds = proxmox_privs.pveum_commands(px, "capmox@pve", "dciab")
    assert "pveum user token add capmox@pve dciab --privsep 1" in cmds
    assert any(c.startswith("pveum acl modify /sdn/zones/localnetwork/vmbr0/110 ") for c in cmds)
    assert any("/storage/local " in c and "DCiaBBootstrapISO" in c for c in cmds)
    one = {"storage": "local", "bridge": "vmbr1"}
    assert [g.path for g in proxmox_privs.grants(one)] == ["/nodes", "/vms", "/storage/local",
                                                            "/sdn/zones/localnetwork/vmbr1"]


def test_sdn_zone_moves_the_network_grant():
    from dciab_validate import proxmox_privs
    px = {"storage": "local-lvm", "bridge": "dcoff", "sdnZone": "dciab"}
    assert proxmox_privs.grants(px)[-1].path == "/sdn/zones/dciab/dcoff"
    assert proxmox_privs.grants(dict(px, sdnZone="localnetwork"))[-1].path == "/sdn/zones/localnetwork/dcoff"
    assert proxmox_privs.grants(dict(px, vlanTag=7))[-1].path == "/sdn/zones/dciab/dcoff/7"
    cmds = proxmox_privs.pveum_commands(px, "capmox@pve", "dciab")
    assert any(c.startswith("pveum acl modify /sdn/zones/dciab/dcoff ") and "DCiaBNetwork" in c for c in cmds)


def test_proxmox_bridge_may_be_an_sdn_vnet(cert, servers, monkeypatch, tmp_path):
    """A VNet is listed (type vnet) only with type=any_bridge: validate asks for that when
    sdnZone is set, and takes the VNet as the bridge."""
    monkeypatch.setenv("DCIAB_PVE_TOKEN", TOKEN)
    routes = pve_routes()
    spec = proxmox_spec(0, cert["sha256"])
    px = spec["platform"]["proxmox"]
    px.update(bridge="dcoff", sdnZone="dciab")
    for n in ("pve01", "pve02", "pve03"):
        routes[("GET", f"/api2/json/nodes/{n}/network?type=any_bridge")] = (200, {"data": [
            {"iface": "vmbr0", "type": "bridge"}, {"iface": "dcoff", "type": "vnet"}]})
    add_permissions(routes, px)
    srv = servers(cert, routes, PVE_AUTH)
    px["url"] = f"https://127.0.0.1:{srv.port}"
    r = live.check_proxmox(spec, tmp_path, 3)
    assert r.findings == [], [f.found for f in r.findings]
    # Without sdnZone a VNet's name isn't a bridge: the plain list has no dcoff.
    px.pop("sdnZone")
    r = live.check_proxmox(spec, tmp_path, 3)
    assert any("dcoff: no such bridge" in f.found and "sdnZone" in f.fix for f in r.findings)
    # With sdnZone, a plain bridge of that name isn't the VNet.
    px.update(bridge="vmbr0", sdnZone="dciab")
    add_permissions(routes, px)
    r = live.check_proxmox(spec, tmp_path, 3)
    assert any("vmbr0: no such SDN VNet (sdnZone dciab)" in f.found and "dcoff" in f.fix for f in r.findings), \
        [f.found for f in r.findings]


def test_sdn_zone_is_a_proxmox_zone_id(site):
    for zone, ok in [("dciab", True), ("localnetwork", True), ("z1234567", True), ("z12345678", False),
                     ("Dciab", False), ("dc-off", False)]:
        doc = load_example("proxmox")
        doc["spec"]["platform"]["proxmox"]["sdnZone"] = zone
        _, report = site.validate(doc)
        bad = [f for f in report["findings"] if f["path"] == "spec.platform.proxmox.sdnZone" and f["severity"] == "error"]
        assert (not bad) is ok, (zone, bad)


def test_sdn_zone_is_refused_with_hypervisors(site):
    doc = load_example("proxmox-bare")
    doc["spec"]["platform"]["proxmox"]["sdnZone"] = "dciab"
    code, report = site.validate(doc)
    assert code == 1 and any(f["path"] == "spec.platform.proxmox.sdnZone" and f["severity"] == "error" for f in report["findings"]), report


def test_proxmox_doc_matches_the_grants():
    from dciab_validate.proxmox_privs import grants
    doc = (ROOT / "docs" / "PROXMOX.md").read_text()
    px = {"storage": "<storage>", "bridge": "<bridge>", "vlanTag": "<vlanTag>", "sdnZone": "<sdnZone>"}
    for g in grants(px):
        row = f"| `{g.role}` | `{g.path}` | {'yes' if g.propagate else 'no'} | " + \
              ", ".join(f"`{p}`" for p in g.privileges)
        assert row in doc, f"docs/PROXMOX.md is out of date for {g.role}"


def test_compare_counts_non_propagated_privileges_as_held():
    # The API reports a held privilege as 0 when its ACL does not propagate (issue #110).
    from dciab_validate.proxmox_privs import Grant, compare
    want = [Grant("R", "/storage/x", False, ("Datastore.Audit",), "")]
    have = {"/storage/x": {"Datastore.Audit": 0, "Sys.Modify": 0}}
    assert compare(want, have) == ([], ["/storage/x: Sys.Modify"])
    assert compare(want, {"/storage/x": {}})[0] == ["/storage/x: Datastore.Audit"]


# --- the Proxmox CSI plugin's token ----------------------------------------------------------

CSI_AUTH = {f"PVEAPIToken=csi@pve!dciab={CSI_TOKEN}"}
CSI_BLOCK = ("spec", "storage", "block", "proxmoxCSI")


def csi_routes(storage="local-lvm", drop=None, csi_storage="local-lvm", shared=0):
    routes = pve_routes(storage=storage)
    for key in [k for k in routes if "access/permissions" in k[1]]:
        del routes[key]
    add_csi_permissions(routes, {"storage": csi_storage}, drop=drop, shared=shared)
    routes[("GET", "/api2/json/access/permissions?path=%2F")] = (200, {"data": {"/": {}}})
    return routes


def csi_spec(port, pin):
    spec = with_proxmox_csi(proxmox_spec(port, pin))
    return spec, spec["storage"]["block"]["proxmoxCSI"]


def test_proxmox_csi_token_all_good(cert, servers, monkeypatch, tmp_path):
    monkeypatch.setenv("DCIAB_PVE_CSI_TOKEN", CSI_TOKEN)
    srv = servers(cert, csi_routes(), CSI_AUTH)
    spec, csi = csi_spec(srv.port, cert["sha256"])
    r = live.check_proxmox_csi(spec, CSI_BLOCK, csi, tmp_path, 3)
    assert r.findings == []
    assert any("csi@pve!dciab has every privilege" in n for n in r.notes)


def test_proxmox_csi_token_missing_a_privilege(cert, servers, monkeypatch, tmp_path):
    monkeypatch.setenv("DCIAB_PVE_CSI_TOKEN", CSI_TOKEN)
    srv = servers(cert, csi_routes(drop="VM.Config.Disk"), CSI_AUTH)
    spec, csi = csi_spec(srv.port, cert["sha256"])
    [f] = live.check_proxmox_csi(spec, CSI_BLOCK, csi, tmp_path, 3).findings
    assert f.path == CSI_BLOCK + ("credentials", "tokenID")
    assert "/vms: VM.Config.Disk" in f.found and "Proxmox CSI" in f.fix


def test_proxmox_csi_token_rejected_and_storage_missing(cert, servers, monkeypatch, tmp_path):
    monkeypatch.setenv("DCIAB_PVE_CSI_TOKEN", "wrong")
    srv = servers(cert, csi_routes(), CSI_AUTH)
    spec, csi = csi_spec(srv.port, cert["sha256"])
    [f] = live.check_proxmox_csi(spec, CSI_BLOCK, csi, tmp_path, 3).findings
    assert "HTTP 401" in f.found and "DCIAB_PVE_CSI_TOKEN" in f.fix
    monkeypatch.setenv("DCIAB_PVE_CSI_TOKEN", CSI_TOKEN)
    srv = servers(cert, csi_routes(storage="ceph", csi_storage="ceph-vm"), CSI_AUTH)
    spec, csi = csi_spec(srv.port, cert["sha256"])
    csi["storage"] = "ceph-vm"
    found = [f.found for f in live.check_proxmox_csi(spec, CSI_BLOCK, csi, tmp_path, 3).findings]
    assert any("ceph-vm: no such storage" in x for x in found)


def test_proxmox_csi_shared_must_match_the_storage(cert, servers, monkeypatch, tmp_path):
    monkeypatch.setenv("DCIAB_PVE_CSI_TOKEN", CSI_TOKEN)
    srv = servers(cert, csi_routes(shared=1), CSI_AUTH)   # Proxmox has local-lvm as shared
    spec, csi = csi_spec(srv.port, cert["sha256"])         # the config says shared: false
    [f] = live.check_proxmox_csi(spec, CSI_BLOCK, csi, tmp_path, 3).findings
    assert f.path == CSI_BLOCK + ("shared",) and f.severity == "error"
    assert "set shared: true" in f.fix
    csi["shared"] = True
    assert live.check_proxmox_csi(spec, CSI_BLOCK, csi, tmp_path, 3).findings == []
    srv = servers(cert, csi_routes(shared=0), CSI_AUTH)
    spec, csi = csi_spec(srv.port, cert["sha256"])
    csi["shared"] = True
    [f] = live.check_proxmox_csi(spec, CSI_BLOCK, csi, tmp_path, 3).findings
    assert "not shared (node-local)" in f.found and "set shared: false" in f.fix


def test_live_tasks_check_each_proxmox_csi_token():
    spec = with_proxmox_csi(copy.deepcopy(load_example("proxmox")["spec"]))
    names = [n for n, _ in live.tasks(spec, Path("."), 1)]
    assert "Proxmox CSI token csi@pve!dciab" in names
    spec["storage"]["block"] = {"provider": "longhorn", "longhorn": {"replicaCount": 2, "backupTarget": "nfs://n:/x"}}
    assert not any("CSI" in n for n, _ in live.tasks(spec, Path("."), 1))


def test_proxmox_doc_matches_the_csi_grants():
    from dciab_validate.proxmox_privs import csi_grants
    doc = (ROOT / "docs" / "PROXMOX.md").read_text()
    for g in csi_grants({"storage": "<csi storage>"}):
        row = f"| `{g.role}` | `{g.path}` | {'yes' if g.propagate else 'no'} | " + \
              ", ".join(f"`{p}`" for p in g.privileges)
        assert row in doc, f"docs/PROXMOX.md is out of date for {g.role}"
    for p in ("VM.Allocate", "VM.PowerMgmt", "VM.Clone"):
        assert all(p not in g.privileges for g in csi_grants({"storage": "x"}))


def test_dns_names_take_backup_hosts_from_spec_backup_and_tolerate_longhorn_without_a_target():
    """The first lab run crashed here: Longhorn settings without backupTarget (the new form keeps
    the site target in spec.backup) raised KeyError in validate --live."""
    spec = copy.deepcopy(load_example("proxmox")["spec"])
    spec["storage"]["block"] = {"provider": "longhorn", "longhorn": {}}
    spec["backup"]["targets"] = {"site": {"url": "s3://dciab@s3.site.example.org/backups"},
                                 "offsite": {"mode": "copy", "url": "nfs://nas.dr.example.org:/dciab"}}
    names = live.dns_names(spec)
    assert "s3.site.example.org" in names and "nas.dr.example.org" in names
    assert live.tasks(spec, Path("examples"), 1)


def test_dns_names_still_read_a_tier_longhorn_backup_target():
    spec = copy.deepcopy(load_example("proxmox")["spec"])
    spec["storage"]["block"] = {"provider": "longhorn",
                                "longhorn": {"backupTarget": "s3://lh@minio.tier.example.org:9000/x"}}
    assert "minio.tier.example.org" in live.dns_names(spec)


@pytest.mark.parametrize("target", [None, "s3://lh@minio.legacy.example.org/b"])
def test_dns_names_in_the_old_form_without_spec_backup(target):
    spec = copy.deepcopy(load_example("proxmox")["spec"])
    del spec["backup"]
    spec["storage"]["block"] = {"provider": "longhorn",
                                "longhorn": {"backupTarget": target} if target else {}}
    names = live.dns_names(spec)
    assert ("minio.legacy.example.org" in names) is bool(target)
    assert names.count("minio.legacy.example.org") <= 1


@pytest.mark.parametrize("url,host", [
    ("nfs://nas.dr.example.org:/exports/team@archive", "nas.dr.example.org"),
    ("nfs://192.168.186.1:/exports/longhorn", "192.168.186.1"),
    ("s3://bucket@s3.example.org:9000/a@b/c", "s3.example.org"),
    ("s3://bucket@s3.example.org", "s3.example.org"),
])
def test_target_host_ignores_at_signs_in_paths(url, host):
    assert live._target_host(url) == host


# --- a bare site before dciab hypervisors (#276) -------------------------------------------------

def _bare_live_doc(cert, servers):
    doc = copy.deepcopy(load_example("proxmox-bare"))
    for h in doc["spec"]["hypervisors"]["hosts"]:
        bmc = servers(cert, redfish_routes(), BMC_AUTH)
        h["bmc"]["address"] = f"redfish-virtualmedia+https://127.0.0.1:{bmc.port}{SYS}"
        h["bmc"].pop("caBundle", None)
        h["bmc"]["tlsFingerprint"] = cert["sha256"]
    return doc


def test_cli_live_on_a_bare_site_before_install_reports_proxmox_as_pending(cert, servers, site, monkeypatch):
    # The URL names pve01, which dciab hypervisors hasn't installed: no token, no pin, nothing
    # answers there. Every other live check still runs; the Proxmox ones are a note.
    monkeypatch.setattr(probes, "find_interface", lambda want: None)
    monkeypatch.setattr(live, "check_proxmox", lambda *a, **k: pytest.fail("the Proxmox API was asked"))
    code, report, _ = _validate_live(site, _bare_live_doc(cert, servers))
    assert code == 0, report
    assert errors(report) == []
    assert not [f for f in report["findings"] if f["path"].startswith("spec.platform.proxmox")]
    notes = report["notes"]
    assert any("Proxmox API checks pending: pve01 isn't set up by dciab hypervisors yet" in n
               and "the CAPMOX token and the API certificate's pin" in n for n in notes)
    assert sum("virtual media" in n for n in notes) == 3                 # the BMC checks ran


def test_live_after_post_trusts_the_install_records_pin(cert, servers, monkeypatch, tmp_path):
    # No tlsFingerprint: the pin post recorded is what the API is checked against.
    import json
    srv = servers(cert, pve_routes(), PVE_AUTH)
    spec = proxmox_spec(srv.port, cert["sha256"])
    del spec["platform"]["proxmox"]["tlsFingerprint"]
    spec["hypervisors"]["hosts"][0]["address"] = "127.0.0.1"           # the URL names pve01
    monkeypatch.setenv("DCIAB_PVE_TOKEN", TOKEN)
    state = tmp_path / "state"
    (state / "installs").mkdir(parents=True)
    rec = {"outcome": "installed", "iso": "x", "post": "done", "api_fingerprint": cert["sha256"]}
    (state / "installs" / "pve01.json").write_text(json.dumps(rec))
    pin, why = live.proxmox_pending(spec, tmp_path, state)
    assert (pin, why) == (cert["sha256"], None)
    jobs = dict(live.tasks(spec, tmp_path, 3, state))
    assert jobs["Proxmox API"]().findings == []
    # A wrong pin in the record: refused before the token is sent.
    rec["api_fingerprint"] = ":".join(["AB"] * 32)
    (state / "installs" / "pve01.json").write_text(json.dumps(rec))
    [f] = dict(live.tasks(spec, tmp_path, 3, state))["Proxmox API"]().findings
    assert "not the pinned one" in f.found


def test_live_with_no_pin_and_no_fingerprint_is_an_error_not_a_keyerror(monkeypatch, tmp_path):
    # #281: post done, no api_fingerprint, no tlsFingerprint: live reported "could not finish (KeyError)".
    import json
    spec = proxmox_spec(0, "x")
    del spec["platform"]["proxmox"]["tlsFingerprint"]
    spec["platform"]["proxmox"]["templateImport"] = {"credentials": {"tokenID": "template@pve!dciab",
                                                                     "tokenSecret": {"env": "DCIAB_TEMPLATE_TOKEN"}}}
    spec["hypervisors"]["hosts"][0]["address"] = "127.0.0.1"           # the URL names pve01
    monkeypatch.setenv("DCIAB_PVE_TOKEN", TOKEN)
    state = tmp_path / "state"
    (state / "installs").mkdir(parents=True)
    (state / "installs" / "pve01.json").write_text(json.dumps({"outcome": "installed", "iso": "x", "post": "done"}))
    assert live.proxmox_pending(spec, tmp_path, state) == (None, None)
    jobs = dict(live.tasks(spec, tmp_path, 3, state))
    assert "node template token" not in jobs and not any("CSI" in n for n in jobs)
    [f] = jobs["Proxmox API"]().findings
    assert f.severity == "error" and f.path == ("spec", "platform", "proxmox", "tlsFingerprint")
    assert "dciab hypervisors" in f.fix


# --- the node template's token (dciab templates) -------------------------------------------------

def test_template_import_token_is_checked(cert, servers, monkeypatch, tmp_path):
    from urllib.parse import quote

    from dciab_validate.proxmox_privs import template_grants
    monkeypatch.setenv("DCIAB_TEMPLATE_TOKEN", "tpl")
    spec = proxmox_spec(0, cert["sha256"])
    px = spec["platform"]["proxmox"]
    px["templateImport"] = {"credentials": {"tokenID": "template@pve!dciab",
                                            "tokenSecret": {"env": "DCIAB_TEMPLATE_TOKEN"}}}

    def routes(drop=None):
        r = {("GET", "/api2/json/version"): (200, {"data": {"version": "9.1.1"}}),
             ("GET", "/api2/json/access/permissions?path=%2F"): (200, {"data": {"/": {}}})}
        for g in template_grants(px):
            r[("GET", f"/api2/json/access/permissions?path={quote(g.path, safe='')}")] = \
                (200, {"data": {g.path: {p: int(g.propagate) for p in g.privileges if p != drop}}})
        return r
    srv = servers(cert, routes(), {"PVEAPIToken=template@pve!dciab=tpl"})
    px["url"] = f"https://127.0.0.1:{srv.port}"
    r = live.check_template_import(spec, tmp_path, 3)
    assert r.findings == [] and any("template@pve!dciab has every privilege" in n for n in r.notes)
    srv = servers(cert, routes(drop="VM.Config.Disk"), {"PVEAPIToken=template@pve!dciab=tpl"})
    px["url"] = f"https://127.0.0.1:{srv.port}"
    [f] = live.check_template_import(spec, tmp_path, 3).findings
    assert f.path == ("spec", "platform", "proxmox", "templateImport", "credentials", "tokenID")
    assert "/vms/9010: VM.Config.Disk" in f.found and "node template" in f.fix
    assert "node template token" in [n for n, _ in live.tasks(spec, tmp_path, 3)]
