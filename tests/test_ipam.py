"""Day 0 IPAM (spec.ipam, ADR 0012): the dciab-ipam pod, its unit, its secrets, the seed against a
fake NetBox API, and validate."""

import copy
import ipaddress
import os
import re
import stat

import pytest
import yaml

from conftest import ROOT, errors, load_example

from dciab_services import cli, ipam, lifecycle, render, units

IMAGES = {"coredns": "example/coredns@sha256:aa", "caddy": "example/caddy@sha256:bb",
          "chrony": "example/day0-chrony:4.6-x@sha256:dd", "kea": "example/kea-dhcp4:3.0@sha256:ee",
          "netbox": "example/netbox:v4.7@sha256:11", "postgres": "example/postgres:18@sha256:22",
          "valkey": "example/valkey:9.1@sha256:33"}


def with_ipam(port=None, dhcp=True):
    doc = copy.deepcopy(load_example("proxmox-bare"))
    doc["spec"]["ipam"] = {"provider": "netbox", "netbox": {"mode": "dciab", **({"port": port} if port else {})}}
    if not dhcp:
        doc["spec"].pop("dhcp")
    return doc


def files_for(doc):
    return render.render(doc, IMAGES, "localhost/dciab/day0-chrony:x", "/state/services",
                         "/state/isos", "/state/host-isos")


# -- render ----------------------------------------------------------------------------------------

def test_no_ipam_without_spec_ipam():
    doc = load_example("proxmox-bare")
    assert render.ipam(doc) is None
    files = files_for(doc)
    assert not any(render.is_ipam(f) for f in files)
    assert not any(p.endswith("/tcp") and p not in ("53/tcp", "80/tcp") for p in render.ports(doc))
    assert "ipam" not in [n for n, _, _ in render.records(doc)]
    assert render.network(doc)["ipam"] is False


def test_ipam_needs_the_full_services():
    doc = copy.deepcopy(load_example("proxmox"))
    doc["spec"]["ipam"] = {"provider": "netbox", "netbox": {"mode": "dciab"}}
    assert render.ipam(doc) is None   # DNS only: seed's pod is unchanged
    assert not any(render.is_ipam(f) for f in files_for(doc))


def test_ipam_pod_files_port_and_dns_name():
    doc = with_ipam()
    files = files_for(doc)
    assert {"ipam/pod.yaml", "ipam/netbox.py"} <= set(files)
    assert "8000/tcp" in render.ports(doc)
    assert "8123/tcp" in render.ports(with_ipam(8123))
    assert ("ipam", "10.30.110.5", False) in render.records(doc)
    assert "ipam IN A 10.30.110.5" in files["coredns/zones/db.dc3.example.com"]
    assert render.ipam_url(doc) == "http://10.30.110.5:8000"


def test_ipam_pod_runs_netbox_worker_postgres_and_valkey():
    pod = yaml.safe_load(files_for(with_ipam(8123))["ipam/pod.yaml"])
    assert pod["metadata"]["name"] == "dciab-ipam"
    spec = pod["spec"]
    assert spec["hostNetwork"] is True and spec["restartPolicy"] == "Always"
    by = {c["name"]: c for c in spec["containers"]}
    assert list(by) == ["postgres", "valkey", "netbox", "worker"]
    assert by["netbox"]["image"] == by["worker"]["image"] == IMAGES["netbox"]
    assert by["postgres"]["image"] == IMAGES["postgres"] and by["valkey"]["image"] == IMAGES["valkey"]
    # PostgreSQL and Valkey listen on sockets only: no TCP port besides NetBox's.
    assert by["postgres"]["args"] == ["postgres", "-c", "listen_addresses="]
    assert by["valkey"]["args"][:3] == ["valkey-server", "--port", "0"]
    assert "--save" in by["valkey"]["args"]
    # NetBox answers on the bootstrap address only, on spec.ipam.port.
    cmd = by["netbox"]["command"]
    assert cmd[:3] == ["/usr/bin/tini", "--", "/opt/netbox/docker-entrypoint.sh"]
    assert cmd[-1] == "10.30.110.5" and 'GRANIAN_EXTRA_ARGS=(--host "$0")' in cmd[-2]
    env = {e["name"]: e["value"] for e in by["netbox"]["env"]}
    assert env["GRANIAN_PORT"] == "8123" and env["DB_HOST"] == render.PG_SOCKETS
    assert env["SUPERUSER_NAME"] == "admin" and env["SUPERUSER_EMAIL"] == "admin@dc3.example.com"
    # The worker waits for the first start's migrations.
    assert "migrate --check" in by["worker"]["command"][-1] and by["worker"]["command"][-1].endswith("rqworker")
    # The postgres image's VOLUME is a hostPath, so podman makes no anonymous volume.
    mounts = {m["mountPath"]: m["name"] for m in by["postgres"]["volumeMounts"]}
    assert mounts["/var/lib/postgresql"] == "postgres"
    vols = {v["name"]: v["hostPath"] for v in spec["volumes"]}
    assert vols["postgres"]["path"] == "/state/services/ipam-data/postgres"
    assert vols["media"]["path"] == "/state/services/ipam-data/media"
    assert vols["secrets"]["path"] == "/state/services/ipam-secrets"
    assert vols["db-password"] == {"path": "/state/services/ipam-secrets/db_password", "type": "File"}
    # PostgreSQL sees only its own password, not NetBox's other secrets.
    assert "/run/secrets" not in mounts


def test_netbox_settings_reach_nothing_off_the_host():
    conf = render.netbox_conf()
    for line in ("CENSUS_REPORTING_ENABLED = False", "RELEASE_CHECK_URL = None", "ISOLATED_DEPLOYMENT = True",
                 "COPILOT_ENABLED = False", "PLUGINS = []"):
        assert line in conf
    assert f"unix://{render.VALKEY_SOCKET}?db=0" in conf and f"unix://{render.VALKEY_SOCKET}?db=1" in conf


def test_each_pod_has_its_own_fingerprint():
    a, b = files_for(with_ipam(8000)), files_for(with_ipam(8123))
    assert render.fingerprint(a) == render.fingerprint(b)                  # the services pod stays
    assert render.fingerprint(a, ipam_files=True) != render.fingerprint(b, ipam_files=True)
    plain = files_for(load_example("proxmox-bare"))
    assert render.fingerprint(plain) == render.fingerprint({k: v for k, v in plain.items()})


def test_ipam_dns_name_is_reserved():
    doc = with_ipam()
    doc["spec"]["dhcp"]["reservations"][0]["name"] = "ipam"
    with pytest.raises(render.ServicesError):
        render.records(doc)


def test_units_add_the_ipam_kube(tmp_path):
    got = units.render(tmp_path / "services", "eth0", 24, ["10.30.110.53"], systemd_dir=tmp_path / "sd",
                       quadlet_dir=tmp_path / "q", ipam=True, storage=[tmp_path / "storage"], backoff=False)
    unit = got[tmp_path / "q" / units.IPAM_KUBE]
    assert f"Yaml={tmp_path / 'services' / 'ipam' / 'pod.yaml'}" in unit
    assert f"RequiresMountsFor={tmp_path / 'services'} {tmp_path / 'storage'}" in unit
    assert "WantedBy=multi-user.target" in unit
    assert units.IPAM_KUBE not in {p.name for p in units.render(
        tmp_path / "services", "eth0", 24, [], systemd_dir=tmp_path / "sd", quadlet_dir=tmp_path / "q",
        backoff=False)}


def test_pod_images_add_netbox_postgres_and_valkey():
    refs = cli.pod_images(with_ipam(), IMAGES)
    assert refs[-3:] == [IMAGES["netbox"], IMAGES["postgres"], IMAGES["valkey"]]
    assert IMAGES["netbox"] not in cli.pod_images(load_example("proxmox-bare"), IMAGES)


def test_ipam_files_are_rendered_and_removed_but_data_stays(tmp_path):
    conf = tmp_path / "services"
    files = files_for(with_ipam())
    (conf / "ipam-data" / "postgres").mkdir(parents=True)
    (conf / "ipam-data" / "postgres" / "PG_VERSION").write_text("18\n")
    (conf / "ipam-secrets").mkdir()
    (conf / "ipam-secrets" / "secret_key").write_text("x\n")
    cli.apply_files(files, conf)
    assert (conf / "ipam" / "pod.yaml").is_file()
    changed = cli.apply_files(files_for(load_example("proxmox-bare")), conf)
    assert "ipam/pod.yaml (removed)" in changed and not (conf / "ipam" / "pod.yaml").exists()
    assert (conf / "ipam-data" / "postgres" / "PG_VERSION").is_file()
    assert (conf / "ipam-secrets" / "secret_key").is_file()


def test_retire_ipam_stops_the_unit_then_the_pod(tmp_path, monkeypatch):
    conf = tmp_path / "services"
    conf.mkdir()
    lines = ["address eth0 10.30.110.53/24", "unit /etc/containers/systemd/dciab-services.kube",
             "unit /etc/containers/systemd/dciab-ipam.kube", "pod dciab-services", "pod dciab-ipam"]
    (conf / "created").write_text("\n".join(lines) + "\n")
    (conf / "ipam-applied").write_text("f\n")
    undone = []
    monkeypatch.setattr(lifecycle, "undo", lambda entry, *a, **k: undone.append(" ".join(entry)))
    monkeypatch.setenv("DCIAB_SERVICES_LOCK", str(tmp_path / "lock"))
    assert cli.retire_ipam(conf) == []
    assert undone == ["unit /etc/containers/systemd/dciab-ipam.kube", "pod dciab-ipam"]
    assert (conf / "created").read_text().split("\n")[:3] == lines[:2] + ["pod dciab-services"]
    assert not (conf / "ipam-applied").exists()
    assert cli.retire_ipam(conf) == [] and len(undone) == 2   # nothing left to retire


def test_retiring_ipam_says_ipam_so_the_services_pod_stays(tmp_path, monkeypatch, capsys):
    """services.sh restarts the services pod for unprefixed change lines only: the IPAM pod's
    retirement is said with "ipam: " (m2 on #432)."""
    conf = tmp_path / "services"
    conf.mkdir()
    (conf / "created").write_text("unit /etc/containers/systemd/dciab-ipam.kube\npod dciab-ipam\n")
    monkeypatch.setattr(lifecycle, "undo", lambda entry, say, *a, **k: say(f"removed {' '.join(entry)}"))
    monkeypatch.setenv("DCIAB_SERVICES_LOCK", str(tmp_path / "lock"))
    assert cli.retire_ipam(conf) == []
    lines = [line for line in capsys.readouterr().out.splitlines() if line]
    assert lines and all(line.startswith("ipam: ") for line in lines), lines
    assert not [line for line in lines if re.match(r"(wrote|removed|stopped|no longer wanted|re-added|closed) ", line)]


def test_down_forgets_the_ipam_fingerprint(tmp_path, monkeypatch):
    conf = tmp_path / "services"
    conf.mkdir()
    (conf / "created").write_text("pod dciab-ipam\n")
    for name in ("applied", "ipam-applied"):
        (conf / name).write_text("f\n")
    monkeypatch.setattr(lifecycle, "undo", lambda *a, **k: None)
    monkeypatch.setenv("DCIAB_SERVICES_LOCK", str(tmp_path / "lock"))
    assert lifecycle.down(conf, say=lambda m: None) == []
    assert not (conf / "applied").exists() and not (conf / "ipam-applied").exists()


# -- secrets ---------------------------------------------------------------------------------------

def test_secrets_are_generated_once_root_only(tmp_path):
    conf = tmp_path / "services"
    made = ipam.ensure_secrets(conf, with_ipam(), tmp_path)
    assert made == list(ipam.SECRETS)
    d = conf / "ipam-secrets"
    assert stat.S_IMODE(d.stat().st_mode) == 0o700
    for name, length in ipam.SECRETS.items():
        assert stat.S_IMODE((d / name).stat().st_mode) == 0o600
        assert re.fullmatch(rf"[A-Za-z0-9]{{{length}}}\n", (d / name).read_text())
    before = {n: (d / n).read_text() for n in ipam.SECRETS}
    assert ipam.ensure_secrets(conf, with_ipam(), tmp_path) == []
    assert before == {n: (d / n).read_text() for n in ipam.SECRETS}
    key, secret = before["superuser_api_key"].strip(), before["superuser_api_token"].strip()
    assert ipam.token(conf) == f"nbt_{key}.{secret}"


def test_admin_password_comes_from_the_config(tmp_path):
    (tmp_path / "admin").write_text("s3cret-Pass\n")
    doc = with_ipam()
    doc["spec"]["ipam"]["netbox"]["adminPassword"] = {"file": "admin"}
    conf = tmp_path / "services"
    assert "superuser_password" in ipam.ensure_secrets(conf, doc, tmp_path)
    assert (conf / "ipam-secrets" / "superuser_password").read_text() == "s3cret-Pass\n"
    assert ipam.ensure_secrets(conf, doc, tmp_path) == []
    (conf / "ipam-secrets" / "superuser_password").unlink()
    (tmp_path / "admin").write_text("")
    with pytest.raises(ipam.IpamError, match="non-empty line"):
        ipam.ensure_secrets(conf, doc, tmp_path)


def test_an_existing_admin_password_is_kept_like_netbox_keeps_it(tmp_path):
    # NetBox sets the superuser's password on its first start only: the file keeps that one.
    conf = tmp_path / "services"
    ipam.ensure_secrets(conf, with_ipam(), tmp_path)
    pw = conf / "ipam-secrets" / "superuser_password"
    first = pw.read_text()
    (tmp_path / "admin").write_text("later-Pass\n")
    doc = with_ipam()
    doc["spec"]["ipam"]["netbox"]["adminPassword"] = {"file": "admin"}
    assert ipam.ensure_secrets(conf, doc, tmp_path) == []
    assert pw.read_text() == first
    (tmp_path / "admin").write_text("")   # not even read once the file exists
    assert ipam.ensure_secrets(conf, doc, tmp_path) == []
    assert ipam.ensure_secrets(conf, with_ipam(), tmp_path) == []
    assert pw.read_text() == first


# -- what the config puts in NetBox ---------------------------------------------------------------

def test_desired_objects_for_the_example():
    want = ipam.desired(with_ipam())
    assert [o["key"] for o in want["site"]] == ["dc3"]
    assert [o["key"] for o in want["vlan"]] == [("dc3", 110)]
    assert [o["key"] for o in want["prefix"]] == ["10.30.110.0/24", "10.240.0.0/16", "10.241.0.0/16",
                                                  "10.242.0.0/16", "10.243.0.0/16"]
    nodes = want["prefix"][0]
    assert nodes["refs"] == {"scope_id": "dc3", "vlan": ("dc3", 110)}
    assert [o["key"] for o in want["range"]] == [("10.30.110.20", "10.30.110.29"),
                                                 ("10.30.110.200", "10.30.110.209"),
                                                 ("10.30.110.30", "10.30.110.49"),
                                                 ("10.30.110.210", "10.30.110.239"),
                                                 ("10.30.110.100", "10.30.110.149")]
    assert want["range"][0]["fields"]["start_address"] == "10.30.110.20/24"
    by = {o["key"]: o["fields"] for o in want["address"]}
    assert by["10.30.110.5"]["dns_name"] == "bootstrap.dc3.example.com"
    assert by["10.30.110.5"]["address"] == "10.30.110.5/24"
    assert by["10.30.110.53"]["dns_name"] == "dns1.dc3.example.com"
    assert by["10.30.110.10"]["role"] == "vip"
    assert by["10.30.110.6"]["dns_name"] == "pve01.dc3.example.com"
    assert by["10.30.0.21"] == {"address": "10.30.0.21/32", "status": "active", "dns_name": "",
                                "description": "BMC of pve01", "role": ""}
    assert by["10.30.110.60"]["dns_name"] == "console01.dc3.example.com"
    assert "b8:ca:3a:02:00:01" in by["10.30.110.60"]["description"]


def test_a_reservation_for_a_hypervisor_host_is_one_address():
    doc = with_ipam()
    host = doc["spec"]["hypervisors"]["hosts"][0]
    doc["spec"]["dhcp"]["reservations"].append({"mac": host["bootMACAddress"], "name": host["name"],
                                                "address": host["address"]})
    found = [o for o in ipam.desired(doc)["address"] if o["key"] == host["address"]]
    assert len(found) == 1
    assert found[0]["fields"]["description"].startswith("hypervisor pve01; DHCP reservation for")


def test_relayed_scope_and_storage_network_get_prefixes_and_vlans():
    doc = with_ipam()
    doc["spec"]["network"]["storage"] = [{"name": "san-a", "cidr": "10.50.0.0/24", "vlan": 500}]
    doc["spec"]["dhcp"]["scopes"].append({"subnet": "10.31.0.0/24", "range": "10.31.0.100-10.31.0.200",
                                          "router": "10.31.0.1"})
    want = ipam.desired(doc)
    assert ("dc3", 500) in [o["key"] for o in want["vlan"]]
    assert {"10.50.0.0/24", "10.31.0.0/24"} <= {o["key"] for o in want["prefix"]}
    rng = next(o for o in want["range"] if o["key"][0] == "10.31.0.100")
    assert rng["fields"]["end_address"] == "10.31.0.200/24"


# -- the seed against a fake NetBox ----------------------------------------------------------------

class FakeNetBox:
    """Enough of NetBox's REST API: list, create, update and delete, with nested related
    objects and choice fields as NetBox returns them."""

    PATHS = {"/api/extras/tags/": "tag", **{v: k for k, v in ipam.ENDPOINTS.items()}}

    def __init__(self):
        self.url = "http://netbox.test"
        self.objects = {k: {} for k in ["tag", *ipam.ENDPOINTS]}
        self.next_id = 1
        self.calls = []
        self.refuse_delete = set()

    def _out(self, kind, obj):
        o = dict(obj)
        for f in ("status", "role"):
            if f in o:
                o[f] = {"value": o[f], "label": o[f]} if o[f] else None
        if kind == "vlan" and o.get("site"):
            o["site"] = {"id": o["site"], "slug": self.objects["site"][o["site"]]["slug"]}
        if o.get("vlan"):
            o["vlan"] = {"id": o["vlan"]}
        o["tags"] = [{"id": t, "slug": self.objects["tag"][t]["slug"]} for t in o.get("tags", [])]
        o.setdefault("vrf", None)
        o.setdefault("group", None)
        o["display"] = str(o.get("address") or o.get("prefix") or o.get("name") or o["id"])
        return o

    def _overlaps(self, rng, oid=None):
        """NetBox refuses an IP range that overlaps another in the same VRF (here: none)."""
        def span(r):
            return tuple(ipaddress.ip_address(ipam._host(r[f])) for f in ("start_address", "end_address"))
        lo, hi = span(rng)
        return any(o["id"] != oid and not o.get("vrf") and span(o)[0] <= hi and lo <= span(o)[1]
                   for o in self.objects["range"].values())

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        base, _, query = path.partition("?")
        m = re.match(r"^(/api/[a-z-]+/[a-z-]+/)(\d+)/$", base)
        kind = self.PATHS[m.group(1) if m else base]
        if method == "GET":
            objs = [self._out(kind, o) for o in self.objects[kind].values()]
            q = dict(p.split("=", 1) for p in query.split("&") if p)
            if "slug" in q:
                objs = [o for o in objs if o.get("slug") == q["slug"]]
            off, lim = int(q.get("offset", 0)), int(q.get("limit", 50))
            page = objs[off:off + lim]
            return 200, {"count": len(objs), "next": "more" if off + lim < len(objs) else None, "results": page}
        if method == "POST":
            if kind == "range" and self._overlaps(body):
                return 400, {"__all__": ["Defined addresses overlap with range in VRF None"]}
            oid, self.next_id = self.next_id, self.next_id + 1
            self.objects[kind][oid] = {"id": oid, **body}
            return 201, self._out(kind, self.objects[kind][oid])
        oid = int(m.group(2))
        if method == "PATCH":
            if kind == "range" and self._overlaps({**self.objects[kind][oid], **body}, oid):
                return 400, {"__all__": ["Defined addresses overlap with range in VRF None"]}
            self.objects[kind][oid].update(body)
            return 200, self._out(kind, self.objects[kind][oid])
        if method == "DELETE":
            if oid in self.refuse_delete:
                return 409, {"detail": "protected"}
            del self.objects[kind][oid]
            return 204, None
        raise AssertionError(method)

    call = ipam.NetBox.call
    all = ipam.NetBox.all


def seeded(doc, api=None):
    api = api or FakeNetBox()
    said = []
    counts = ipam.seed(api, doc, said.append)
    return api, counts, said


def test_seed_creates_everything_tagged_then_a_rerun_changes_nothing():
    doc = with_ipam()
    api, counts, said = seeded(doc)
    want = ipam.desired(doc)
    total = sum(len(v) for v in want.values())
    assert counts["created"] == total + 1   # and the tag
    assert counts["failed"] == 0 and counts["deleted"] == 0
    tag = next(iter(api.objects["tag"]))
    for kind in ipam.ENDPOINTS:
        assert all(o["tags"] == [tag] for o in api.objects[kind].values())
    # References resolved: the node prefix is in the site and on VLAN 110.
    site_id = next(iter(api.objects["site"]))
    vlan_id = next(iter(api.objects["vlan"]))
    node = next(o for o in api.objects["prefix"].values() if o["prefix"] == "10.30.110.0/24")
    assert node["scope_id"] == site_id and node["scope_type"] == "dcim.site" and node["vlan"] == vlan_id
    api.calls.clear()
    _, again, said = seeded(doc, api)
    assert again["created"] == again["updated"] == again["deleted"] == 0
    assert again["unchanged"] == total
    assert not [c for c in api.calls if c[0] != "GET"]


def test_seed_updates_deletes_and_leaves_untagged_objects_alone():
    doc = with_ipam()
    api, _, _ = seeded(doc)
    # Someone else's address, where the config now reserves one; a hand edit of a DCiaB object.
    api.objects["address"][999] = {"id": 999, "address": "10.30.110.61/24", "status": "active",
                                   "dns_name": "", "description": "the operator's", "role": ""}
    gw = next(o for o in api.objects["address"].values() if o["address"] == "10.30.110.1/24")
    gw["description"] = "edited by hand"
    doc["spec"]["dhcp"]["reservations"].append({"mac": "b8:ca:3a:02:00:02", "name": "console02",
                                                "address": "10.30.110.61"})
    doc["spec"]["hypervisors"]["hosts"].pop()   # pve03 and its BMC leave the config
    _, counts, said = seeded(doc, api)
    assert counts["updated"] == 1 and counts["deleted"] == 2 and counts["kept"] == 1
    assert gw["description"] == "node network gateway"
    assert api.objects["address"][999]["description"] == "the operator's"
    assert any("left IP address 10.30.110.61/24" in s for s in said)
    left = {o["address"] for o in api.objects["address"].values()}
    assert "10.30.110.8/24" not in left and "10.30.0.23/32" not in left
    assert sum("deleted IP address" in s for s in said) == 2


def test_untagged_objects_are_never_deleted_and_refusals_are_reported():
    doc = with_ipam()
    api, _, _ = seeded(doc)
    api.objects["prefix"][500] = {"id": 500, "prefix": "192.0.2.0/24", "status": "active", "description": "x"}
    old_vlan = next(iter(api.objects["vlan"]))
    api.refuse_delete.add(old_vlan)
    doc["spec"]["network"]["nodes"]["vlan"] = 120
    _, counts, said = seeded(doc, api)
    assert 500 in api.objects["prefix"]
    assert old_vlan in api.objects["vlan"]   # NetBox refused: reported, and a failure
    assert any("couldn't delete VLAN" in s for s in said)
    node = next(o for o in api.objects["prefix"].values() if o["prefix"] == "10.30.110.0/24")
    assert api.objects["vlan"][node["vlan"]]["vid"] == 120
    assert counts["failed"] == 1


def test_a_refused_stale_delete_fails_the_ipam_step(tmp_path, monkeypatch):
    doc = with_ipam()
    api, _, _ = seeded(doc)
    api.refuse_delete.add(next(iter(api.objects["vlan"])))
    doc["spec"]["network"]["nodes"]["vlan"] = 120
    monkeypatch.setattr(ipam, "NetBox", lambda url, tok: api)
    monkeypatch.setattr(ipam, "token", lambda conf: "t")
    monkeypatch.setattr(ipam, "wait", lambda *a, **k: {"netbox-version": "4"})
    assert ipam.main_seed(doc, tmp_path, 1, lambda s: None) == 1


def test_removing_a_storage_networks_vlan_clears_it_and_a_rerun_changes_nothing():
    doc = with_ipam()
    doc["spec"]["network"]["storage"] = [{"name": "san-a", "cidr": "10.50.0.0/24", "vlan": 500}]
    api, _, _ = seeded(doc)
    san = next(o for o in api.objects["prefix"].values() if o["prefix"] == "10.50.0.0/24")
    assert api.objects["vlan"][san["vlan"]]["vid"] == 500
    del doc["spec"]["network"]["storage"][0]["vlan"]
    _, counts, said = seeded(doc, api)
    assert san["vlan"] is None
    assert any("updated prefix 10.50.0.0/24" in s and "vlan" in s for s in said)
    assert counts["failed"] == 0
    api.calls.clear()
    _, again, _ = seeded(doc, api)
    assert again["created"] == again["updated"] == again["deleted"] == again["failed"] == 0
    assert not [c for c in api.calls if c[0] != "GET"]


def test_a_changed_range_replaces_the_old_one_in_one_run():
    """A range's key is its start and end: one that moves is a new range, which NetBox refuses
    while the old one overlaps it. The stale range goes first, so one run converges."""
    doc = with_ipam()
    api, _, _ = seeded(doc)
    pools = doc["spec"]["clusters"]
    name = next(n for n, c in pools.items() if isinstance(c, dict) and c.get("nodeIPRange"))
    first, last = (t.strip() for t in pools[name]["nodeIPRange"].split("-", 1))
    pools[name]["nodeIPRange"] = f"{first}-{last.rsplit('.', 1)[0]}.{int(last.rsplit('.', 1)[1]) - 2}"
    api.calls.clear()
    _, counts, said = seeded(doc, api)
    assert counts["failed"] == 0, said
    assert counts["created"] == 1 and counts["deleted"] == 1
    writes = [c[0] for c in api.calls if c[0] != "GET"]
    assert writes == ["DELETE", "POST"]
    keys = {ipam.key_of("range", o) for o in api.objects["range"].values()}
    assert keys == {o["key"] for o in ipam.desired(doc)["range"]}
    _, again, _ = seeded(doc, api)
    assert again["created"] == again["updated"] == again["deleted"] == again["failed"] == 0


def test_the_fake_refuses_overlapping_ranges_like_netbox():
    api, _, _ = seeded(with_ipam())
    status, data = api.request("POST", ipam.ENDPOINTS["range"], {"start_address": "10.30.110.25/24",
                                                                 "end_address": "10.30.110.27/24"})
    assert status == 400 and "overlap" in str(data)


def test_a_refused_create_is_a_failure(monkeypatch):
    api = FakeNetBox()
    real = api.request

    def request(method, path, body=None):
        if method == "POST" and path == ipam.ENDPOINTS["range"]:
            return 400, {"start_address": ["overlaps"]}
        return real(method, path, body)
    api.request = request
    _, counts, said = seeded(with_ipam(), api)
    assert counts["failed"] == len(ipam.desired(with_ipam())["range"])
    assert any("couldn't create IP range" in s and "overlaps" in s for s in said)


def test_paging_reads_every_object():
    api = FakeNetBox()
    for i in range(1203):
        api.objects["address"][i + 10] = {"id": i + 10, "address": f"10.99.{i // 250}.{i % 250 + 1}/16"}
    assert len(ipam.NetBox.all(api, ipam.ENDPOINTS["address"])) == 1203


def test_wait_times_out_naming_the_last_answer():
    class Api:
        url = "http://netbox.test"

        def request(self, *a):
            return 502, "bad gateway"
    t = [0.0]
    said = []
    with pytest.raises(ipam.IpamError, match="within 60s: 502"):
        ipam.wait(Api(), 60, said.append, clock=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + s))
    assert said and "first start" in said[0]


def test_wait_returns_the_status_once_netbox_answers():
    answers = iter([(403, {"detail": "x"}), (200, {"netbox-version": "4.7.6"})])

    class Api:
        url = "http://netbox.test"

        def request(self, *a):
            return next(answers)
    assert ipam.wait(Api(), 60, lambda m: None, sleep=lambda s: None)["netbox-version"] == "4.7.6"


def test_netbox_client_skips_the_environments_proxy(monkeypatch):
    monkeypatch.setenv("http_proxy", "http://proxy.test:3128")
    api = ipam.NetBox("http://10.30.110.5:8000/", "nbt_k.t")
    assert api.url == "http://10.30.110.5:8000"
    assert api.headers["Authorization"] == "Bearer nbt_k.t"
    assert not any(getattr(h, "proxies", None) for h in api.opener.handlers)


# -- validate ------------------------------------------------------------------------------------

def test_validate_accepts_ipam(site):
    code, report = site.validate(with_ipam())
    assert not errors(report), errors(report)


def test_validate_refuses_ipam_without_hypervisors(site):
    doc = copy.deepcopy(load_example("proxmox"))
    doc["spec"]["ipam"] = {"provider": "netbox", "netbox": {"mode": "dciab"}}
    _, report = site.validate(doc)
    [f] = errors(report, "spec.ipam.provider")
    assert "without spec.hypervisors" in f["found"]


@pytest.mark.parametrize("port", [22, 53, 80, 443])
def test_validate_refuses_a_port_another_service_holds(site, port):
    _, report = site.validate(with_ipam(port))
    assert errors(report, "spec.ipam.netbox.port")


def test_validate_refuses_the_ipam_name(site):
    doc = with_ipam()
    doc["spec"]["hypervisors"]["hosts"][0]["name"] = "ipam"
    doc["spec"]["dhcp"]["reservations"][0]["name"] = "ipam"
    _, report = site.validate(doc)
    assert errors(report, "spec.hypervisors.hosts[0].name")
    assert errors(report, "spec.dhcp.reservations[0].name")


def test_the_examples_commented_ipam_block_is_valid(site):
    """examples/proxmox-bare.yaml ships spec.ipam commented out (the services-ipam CI job and the
    lab's services workflow uncomment it); uncommented, it validates."""
    text = (ROOT / "examples" / "proxmox-bare.yaml").read_text()
    m = re.search(r"^  # ipam:\n((?:  #   .*\n)+)", text, re.M)
    assert m, "the commented ipam block is missing"
    block = "  ipam:\n" + "".join(line.replace("  #   ", "    ", 1) + "\n" for line in m.group(1).splitlines())
    doc = yaml.safe_load(text + "\n" + block)
    assert doc["spec"]["ipam"]["netbox"]["mode"] == "dciab"
    (site.dir / "secrets" / "ipam").mkdir(parents=True)
    (site.dir / "secrets" / "ipam" / "admin").write_text("pw\n")
    os.chmod(site.dir / "secrets" / "ipam" / "admin", 0o600)
    _, report = site.validate(doc)
    assert not errors(report), errors(report)
    assert "ipam" not in load_example("proxmox-bare")["spec"]
