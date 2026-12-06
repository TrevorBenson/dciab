"""dciab services: rendered DNS zones, chrony and Caddy configs, the pod, and the CLI plan."""

import copy
import os
import struct
import subprocess

import pytest
import yaml

from conftest import ROOT, load_example

from dciab_services import cli, probe, render

IMAGES = {"coredns": "example/coredns@sha256:aa", "caddy": "example/caddy@sha256:bb",
          "chronyBase": "example/rocky@sha256:cc", "chrony": "example/day0-chrony:4.6-x@sha256:dd",
          "kea": "example/kea-dhcp4:3.0@sha256:ee"}


def bare():
    """proxmox-bare without its DHCP block: the DNS, NTP and HTTP tests below predate it."""
    doc = copy.deepcopy(load_example("proxmox-bare"))
    doc["spec"].pop("dhcp")
    return doc


def with_dhcp():
    """proxmox-bare as it ships, Day 0 DHCP included."""
    return copy.deepcopy(load_example("proxmox-bare"))


def files_for(doc):
    return render.render(doc, IMAGES, "localhost/dciab/day0-chrony:x", "/state/services",
                         "/state/isos", "/state/host-isos")


def zone_lines(text):
    return [line for line in text.splitlines() if not line.startswith(("$", "@"))]


def test_only_sites_with_hypervisors_run_full_services():
    assert render.wanted(bare()) and not render.dns_only(bare())
    assert not render.wanted(load_example("proxmox"))
    assert render.dns_only(load_example("proxmox"))


def existing():
    """A site whose hypervisors exist already, with NTP set: still DNS only."""
    doc = copy.deepcopy(load_example("proxmox"))
    doc["spec"]["time"] = {"servedBy": "dciab", "upstream": [], "serveLocalClock": True}
    return doc


def test_dns_only_pod_is_coredns_alone():
    files = files_for(existing())
    assert sorted(files) == ["coredns/Corefile", "coredns/zones/db.110.30.10.in-addr.arpa",
                             "coredns/zones/db.dc3.example.com", "pod.yaml"]
    spec = yaml.safe_load(files["pod.yaml"])["spec"]
    assert [c["name"] for c in spec["containers"]] == ["coredns"]
    assert spec["containers"][0]["image"] == IMAGES["coredns"]
    assert [v["name"] for v in spec["volumes"]] == ["coredns"]
    assert "bind 10.30.110.53 10.30.110.54" in files["coredns/Corefile"]
    net = render.network(existing())
    assert net["dnsOnly"] and not net["ntp"]


def test_dns_only_zone_has_the_registry_name():
    z = render.zones(existing())["dc3.example.com"]
    assert zone_lines(z) == ["dns1 IN A 10.30.110.53", "dns2 IN A 10.30.110.54",
                             "bootstrap IN A 10.30.110.5", "registry IN A 10.30.110.5"]


def test_full_mode_needs_coredns_caddy_and_the_pinned_chrony_image(monkeypatch):
    monkeypatch.delenv("DCIAB_CHRONY_IMAGE", raising=False)
    assert cli.pod_images(bare(), IMAGES) == [IMAGES["coredns"], IMAGES["caddy"], IMAGES["chrony"]]
    no_ntp = bare()
    no_ntp["spec"]["time"] = {"servedBy": "site", "servers": ["10.30.0.123"]}
    assert cli.pod_images(no_ntp, IMAGES) == [IMAGES["coredns"], IMAGES["caddy"]]
    assert cli.pod_images(existing(), IMAGES) == [IMAGES["coredns"]]
    # A local image (building and testing DCiaB) is neither loaded nor pulled.
    monkeypatch.setenv("DCIAB_CHRONY_IMAGE", "localhost/dciab/day0-chrony:test")
    assert cli.pod_images(bare(), IMAGES) == [IMAGES["coredns"], IMAGES["caddy"]]


def test_layout_names_come_from_the_payload(tmp_path):
    d = "sha256:" + "a" * 64
    (tmp_path / "images").mkdir()
    (tmp_path / "images.yaml").write_text(yaml.safe_dump({"images": [
        {"image": f"docker.io/coredns/coredns:1.14.6@{d}", "name": "docker.io_coredns_coredns_1.14.6_aaaa"}]}))
    assert cli.layout_names(tmp_path, [f"docker.io/coredns/coredns:1.14.6@{d}"]) == \
        ["docker.io_coredns_coredns_1.14.6_aaaa"]
    from dciab_seed.plan import SeedError
    with pytest.raises(SeedError, match="not in the payload"):
        cli.layout_names(tmp_path, ["docker.io/library/caddy:2@" + d])


def test_readiness_checks_the_registry_name_and_skips_http_in_dns_only(monkeypatch):
    answers = {}
    for ip in ("10.30.110.53", "10.30.110.54"):
        answers[(ip, "bootstrap.dc3.example.com", "A")] = ["10.30.110.5"]
        answers[(ip, "5.110.30.10.in-addr.arpa", "PTR")] = ["bootstrap.dc3.example.com"]
    queries = []

    def fake_dns(ip, name, qtype):
        queries.append((ip, name, qtype))
        return answers.get((ip, name, qtype), [])
    monkeypatch.setattr(probe, "dns", fake_dns)
    monkeypatch.setattr(probe, "http", lambda url: pytest.fail("no HTTP in DNS-only mode"))
    failed = cli.check(existing(), timeout=0)
    assert failed == [f"DNS on {ip}: registry.dc3.example.com doesn't resolve to 10.30.110.5"
                      for ip in ("10.30.110.53", "10.30.110.54")]
    assert queries == [q for ip in ("10.30.110.53", "10.30.110.54") for q in (
        (ip, "bootstrap.dc3.example.com", "A"), (ip, "5.110.30.10.in-addr.arpa", "PTR"),
        (ip, "registry.dc3.example.com", "A"))]
    answers[("10.30.110.53", "registry.dc3.example.com", "A")] = ["10.30.110.5"]
    assert len(cli.check(existing(), timeout=0)) == 1
    answers[("10.30.110.54", "registry.dc3.example.com", "A")] = ["10.30.110.5"]
    assert cli.check(existing(), timeout=0) == []


def test_readiness_retries_with_backoff_and_gives_up_at_the_deadline(monkeypatch):
    clock = [0.0]
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        clock[0] += s
    monkeypatch.setattr("time.monotonic", lambda: clock[0])
    monkeypatch.setattr("time.sleep", sleep)
    monkeypatch.setattr(probe, "dns", lambda ip, name, qtype: None)   # no answer at all
    failed = cli.check(existing(), timeout=10)
    assert len(failed) == 6
    assert sleeps == [0.5, 1.0, 2.0, 4.0, 2.5]   # the last sleep stops at the deadline
    assert clock[0] == 10


def test_forward_zone_has_every_host():
    z = render.zones(bare())["dc3.example.com"]
    assert zone_lines(z) == [
        "dns1 IN A 10.30.110.53", "dns2 IN A 10.30.110.54",
        "bootstrap IN A 10.30.110.5", "registry IN A 10.30.110.5",
        "pve01 IN A 10.30.110.6", "pve02 IN A 10.30.110.7", "pve03 IN A 10.30.110.8",
    ]
    assert "@ IN NS dns1.dc3.example.com." in z


def test_reverse_zone_matches_forward_and_registry_has_no_ptr():
    z = render.zones(bare())["110.30.10.in-addr.arpa"]
    ptrs = zone_lines(z)
    assert "5 IN PTR bootstrap.dc3.example.com." in ptrs
    assert "6 IN PTR pve01.dc3.example.com." in ptrs
    assert not any("registry" in p for p in ptrs)
    assert len(ptrs) == 6


@pytest.mark.parametrize("cidr,zones", [
    ("10.30.110.0/24", ["110.30.10.in-addr.arpa"]),
    ("10.30.110.128/25", ["110.30.10.in-addr.arpa"]),
    ("10.30.108.0/22", [f"{i}.30.10.in-addr.arpa" for i in (108, 109, 110, 111)]),
    ("10.30.0.0/16", ["30.10.in-addr.arpa"]),
])
def test_reverse_zones_on_octet_boundaries(cidr, zones):
    assert [render.zone_name(n) for n in render.reverse_zones(cidr)] == zones


def test_wide_network_ptr_names_are_relative_to_the_zone():
    doc = bare()
    doc["spec"]["network"]["nodes"]["cidr"] = "10.30.0.0/16"
    z = render.zones(doc)["30.10.in-addr.arpa"]
    assert "6.110 IN PTR pve01.dc3.example.com." in z


def test_hypervisor_name_may_not_be_reserved():
    doc = bare()
    doc["spec"]["hypervisors"]["hosts"][0]["name"] = "registry"
    with pytest.raises(render.ServicesError, match="reserved"):
        render.records(doc)


def test_empty_upstream_means_authoritative_only():
    cf = render.corefile(bare())
    assert "forward" not in cf
    assert "\n. {" not in cf
    assert cf.count("bind 10.30.110.53 10.30.110.54") == 2


def test_upstream_resolvers_are_forwarded():
    doc = bare()
    doc["spec"]["network"]["upstreamResolvers"] = ["192.0.2.1", "192.0.2.2"]
    cf = render.corefile(doc)
    assert "forward . 192.0.2.1 192.0.2.2" in cf
    assert cf.count("bind 10.30.110.53 10.30.110.54") == 3


def test_chrony_one_server_per_service_ip_with_local_clock():
    confs = render.chrony_confs(bare())
    assert list(confs) == ["10.30.110.53", "10.30.110.54"]
    c = confs["10.30.110.53"]
    assert "bindaddress 10.30.110.53" in c
    assert "allow 10.30.110.0/24" in c
    assert "local stratum 10" in c
    assert "server" not in c


def test_chrony_follows_bootstrap_upstream():
    doc = bare()
    doc["spec"]["time"] = {"servedBy": "dciab", "upstream": ["ntp1.example.org"], "serveLocalClock": False}
    c = render.chrony_confs(doc)["10.30.110.54"]
    assert "server ntp1.example.org iburst" in c
    assert "local" not in c


def test_no_chrony_when_the_site_has_ntp():
    doc = bare()
    doc["spec"]["time"] = {"servedBy": "site", "servers": ["10.30.0.123"]}
    files = files_for(doc)
    assert not any(f.startswith("chrony") for f in files)
    pod = yaml.safe_load(files["pod.yaml"])
    assert [c["name"] for c in pod["spec"]["containers"]] == ["coredns", "caddy"]


def test_caddy_listens_on_the_bootstrap_address_only():
    c = render.caddyfile(bare())
    assert "http://10.30.110.5:80 {" in c
    assert "bind 10.30.110.5" in c
    assert "admin off" in c


def test_host_isos_only_for_each_hosts_bmc():
    c = render.caddyfile(bare())
    assert "path /host-isos /host-isos/*" in c
    assert "not remote_ip 10.30.0.21 10.30.0.22 10.30.0.23" in c          # BMCs, not the hosts
    assert "respond @hostisos_denied 403" in c
    # each BMC reads only its own host's ISO (answer file and root hash inside)
    assert "\t@hostiso_pve01 {\n\t\tpath /host-isos/pve01.iso\n\t\tnot remote_ip 10.30.0.21\n\t}" in c
    assert "respond @hostiso_pve03 403" in c
    assert "/answers" not in c


def test_invalid_upstream_resolver_is_rejected():
    doc = bare()
    doc["spec"]["network"]["upstreamResolvers"] = ["999.1.1.1"]
    with pytest.raises(render.ServicesError, match="not an IPv4 address"):
        render.corefile(doc)


def test_pod_uses_pinned_images_and_host_network():
    pod = yaml.safe_load(files_for(bare())["pod.yaml"])
    spec = pod["spec"]
    assert spec["hostNetwork"] is True
    images = {c["name"]: c["image"] for c in spec["containers"]}
    assert images == {"coredns": IMAGES["coredns"], "chrony-1": "localhost/dciab/day0-chrony:x",
                      "chrony-2": "localhost/dciab/day0-chrony:x", "caddy": IMAGES["caddy"]}
    paths = {v["name"]: v["hostPath"]["path"] for v in spec["volumes"]}
    assert paths["isos"] == "/state/isos" and paths["host-isos"] == "/state/host-isos"
    assert "&id" not in files_for(bare())["pod.yaml"]


def test_chrony_image_is_the_pinned_one_and_never_built(monkeypatch):
    monkeypatch.delenv("DCIAB_CHRONY_IMAGE", raising=False)
    assert cli.chrony_image(bare(), IMAGES) == IMAGES["chrony"]
    assert cli.chrony_image(existing(), IMAGES) is None
    for unpinned in ("", "example/day0-chrony:4.6-x"):
        with pytest.raises(render.ServicesError, match="day0.images.chrony isn't pinned by digest"):
            cli.chrony_image(bare(), {**IMAGES, "chrony": unpinned})
    monkeypatch.setenv("DCIAB_CHRONY_IMAGE", "localhost/dciab/day0-chrony:test")
    assert cli.chrony_image(bare(), {**IMAGES, "chrony": ""}) == "localhost/dciab/day0-chrony:test"


def test_services_step_never_builds_or_pulls_chrony_from_the_internet():
    """The chrony image is built at archive build time (images/day0-chrony, CI); the step only
    loads the pinned image like the others (issue #67)."""
    step = (ROOT / "lib" / "steps" / "services.sh").read_text()
    code = "\n".join(line for line in step.splitlines() if not line.lstrip().startswith("#"))
    for banned in ("podman build", "buildah", "microdnf", "dnf ", "images/day0-chrony", "CHRONY_BASE"):
        assert banned not in code, banned
    # The only pull is the generic one for the pinned images, when there is no payload.
    assert code.count("podman pull") == 2
    assert 'podman pull -q "oci:$payload/images:' in code
    assert "dciab services doesn't build it" in code
    helper = (ROOT / "lib" / "dciab_services" / "cli.py").read_text()
    assert "chronyBase" not in helper and "Containerfile" not in helper


def test_rendering_is_idempotent_and_changes_follow_config(tmp_path):
    files = files_for(bare())
    assert files == files_for(bare())
    conf = tmp_path / "services"
    assert cli.write(files, conf)
    assert cli.write(files, conf) == []
    for p in conf.rglob("*"):
        assert (p.stat().st_mode & 0o777) == (0o700 if p.is_dir() else 0o600)
    doc = bare()
    doc["spec"]["hypervisors"]["hosts"].pop()
    changed = files_for(doc)
    assert render.fingerprint(changed) != render.fingerprint(files)
    assert cli.write(changed, conf) == ["Caddyfile", "coredns/zones/db.110.30.10.in-addr.arpa",
                                        "coredns/zones/db.dc3.example.com"]


def test_relative_state_and_isos_become_absolute(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    paths = cli.Paths(bare(), cli.Path("st"), "isos")
    assert paths.conf == tmp_path / "st" / "services"
    assert paths.isos == tmp_path / "isos"


def test_dropped_ntp_removes_chrony_configs(tmp_path):
    conf = tmp_path / "services"
    cli.write(files_for(bare()), conf)
    doc = bare()
    doc["spec"]["time"] = {"servedBy": "site", "servers": ["10.30.0.123"]}
    changed = cli.write(files_for(doc), conf)
    assert "chrony-1.conf (removed)" in changed
    assert not (conf / "chrony-1.conf").exists()


def test_dns_answer_parsing():
    name = probe._qname("pve01.dc3.example.com")
    header = struct.pack("!6H", 1, 0x8180, 1, 2, 0, 0)
    question = name + struct.pack("!HH", 1, 1)
    a = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 300, 4) + bytes([10, 30, 110, 6])
    ptr_target = probe._qname("pve01.dc3.example.com")
    ptr = b"\xc0\x0c" + struct.pack("!HHIH", 12, 1, 300, len(ptr_target)) + ptr_target
    msg = header + question + a + ptr
    assert probe.parse_answers(msg, 1) == ["10.30.110.6"]
    assert probe.parse_answers(msg, 12) == ["pve01.dc3.example.com"]
    refused = struct.pack("!6H", 1, 0x8185, 1, 0, 0, 0) + question
    assert probe.parse_answers(refused, 1) == []
    assert probe.reverse_name("10.30.110.6") == "6.110.30.10.in-addr.arpa"


# CLI


def bare_site(tmp_path):
    from conftest import SECRET_FILES, intermediate_pem
    for rel in SECRET_FILES:
        p = tmp_path / "secrets" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(intermediate_pem() if rel == "pki/intermediate.crt" else "x\n")
        p.chmod(0o600)
    cfg = tmp_path / "dciab.yaml"
    cfg.write_text((ROOT / "examples" / "proxmox-bare.yaml").read_text())
    return cfg


CHRONY_LOCAL = "localhost/dciab/day0-chrony:test"


def run(*args, env_extra=None):
    env = {**os.environ, "DCIAB_PVE_TOKEN": "x", "DCIAB_PVE_CSI_TOKEN": "y", "DCIAB_CHRONY_IMAGE": CHRONY_LOCAL, **(env_extra or {})}
    env = {k: v for k, v in env.items() if v is not None}
    return subprocess.run([str(ROOT / "dciab"), "services", *map(str, args)],
                          capture_output=True, text=True, env=env)


def test_print_shows_the_plan_and_changes_nothing(tmp_path):
    cfg = bare_site(tmp_path)
    r = run(cfg, "--print")
    assert r.returncode == 0, r.stderr
    assert "address:     10.30.110.53/24 (DNS, NTP)" in r.stdout
    assert "http://10.30.110.5:80" in r.stdout
    assert "--- " + str(tmp_path / ".dciab/state/services/coredns/Corefile") in r.stdout
    assert "6 IN PTR pve01.dc3.example.com." in r.stdout
    assert f"chrony:      {CHRONY_LOCAL} (DCIAB_CHRONY_IMAGE: a local image, not the pinned one)" in r.stdout
    assert "warning: DCIAB_CHRONY_IMAGE is set" in r.stderr
    assert not (tmp_path / ".dciab").exists()


def test_print_uses_the_pinned_chrony_image_or_refuses_an_unpinned_one(tmp_path):
    cfg = bare_site(tmp_path)
    r = run(cfg, "--print", env_extra={"DCIAB_CHRONY_IMAGE": None})
    pinned = yaml.safe_load((ROOT / "bundle.lock").read_text())["day0"]["images"].get("chrony") or ""
    assert "DCIAB_CHRONY_IMAGE" not in r.stderr
    if "@sha256:" in pinned:
        assert r.returncode == 0, r.stderr
        assert f"chrony:      {pinned}" in r.stdout
        assert pinned in r.stdout.split("images:", 1)[1].splitlines()[0]
    else:
        assert r.returncode == 1
        assert "day0.images.chrony isn't pinned by digest yet" in r.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="runs as root")
def test_services_needs_root(tmp_path):
    r = run(bare_site(tmp_path))
    assert r.returncode == 1
    assert "must run as root" in r.stderr


def test_site_without_hypervisors_gets_dns_only(tmp_path):
    bare_site(tmp_path)
    cfg = tmp_path / "proxmox.yaml"
    cfg.write_text((ROOT / "examples" / "proxmox.yaml").read_text())
    r = run(cfg, "--print")
    assert r.returncode == 0, r.stderr
    assert "mode:        DNS only" in r.stdout
    assert "address:     10.30.110.53/24 (DNS)" in r.stdout
    assert "HTTP:" not in r.stdout and "Caddyfile" not in r.stdout
    assert "registry IN A 10.30.110.5" in r.stdout
    assert not (tmp_path / ".dciab").exists()


def test_payload_must_hold_the_pinned_image(tmp_path):
    bare_site(tmp_path)
    cfg = tmp_path / "proxmox.yaml"
    cfg.write_text((ROOT / "examples" / "proxmox.yaml").read_text())
    payload = tmp_path / "payload"
    (payload / "images").mkdir(parents=True)
    (payload / "images.yaml").write_text(yaml.safe_dump({"images": [
        {"image": "docker.io/library/other:1@sha256:" + "b" * 64, "name": "other"}]}))
    r = run(cfg, "--print", "--payload", payload)
    assert r.returncode == 1
    assert "is not in the payload" in r.stderr
    r = run(cfg, "--print", env_extra={"DCIAB_PAYLOAD": str(tmp_path / "nope")})
    assert r.returncode == 1 and "not an archive payload" in r.stderr


def test_invalid_config_stops_before_anything(tmp_path):
    cfg = bare_site(tmp_path)
    doc = yaml.safe_load(cfg.read_text())
    doc["spec"]["network"]["dnsServiceIPs"] = ["10.30.110.53"]
    cfg.write_text(yaml.safe_dump(doc))
    r = run(cfg, "--print")
    assert r.returncode == 1
    assert "is not valid" in r.stderr


def test_unknown_step_is_rejected(tmp_path):
    r = run(bare_site(tmp_path), "--until", "nope")
    assert r.returncode == 1
    assert "--until must be one of" in r.stderr


def test_chrony_image_is_built_by_ci_from_the_pinned_base():
    """images/day0-chrony/build.sh: a recipe id from the pinned base and the Containerfile;
    CI publishes the image once per version, checking while logged in (issue #67)."""
    build = ROOT / "images" / "day0-chrony" / "build.sh"
    r = subprocess.run([str(build), "--recipe-id"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    import hashlib
    base = yaml.safe_load((ROOT / "bundle.lock").read_text())["day0"]["images"]["chronyBase"]
    containerfile = (build.parent / "Containerfile").read_text()
    assert r.stdout.strip() == hashlib.sha256(f"{base}\n{containerfile}".encode()).hexdigest()[:12]
    ci = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())
    job = yaml.safe_dump(ci["jobs"]["day0-chrony"])
    assert "images/day0-chrony/build.sh" in job and "image-day0-chrony" in job
    # Publishing (log in, check, push) is the publish job's: tests/test_ci_publish.py.
    assert {"image": "day0-chrony", "pin": "day0.images.chrony"} in ci["jobs"]["publish"]["strategy"]["matrix"]["include"]


@pytest.mark.pin_lag
def test_pinned_chrony_image_is_built_from_this_recipe():
    """A recipe or base change needs the image CI publishes on main pinned again."""
    pinned = yaml.safe_load((ROOT / "bundle.lock").read_text())["day0"]["images"]["chrony"]
    assert "@sha256:" in pinned
    r = subprocess.run([str(ROOT / "images" / "day0-chrony" / "build.sh"), "--recipe-id"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert pinned.split("@", 1)[0].endswith("-" + r.stdout.strip()), \
        "images/day0-chrony changed: pin the image CI publishes on main as day0.images.chrony"


def test_services_records_what_it_adds_to_the_host(tmp_path):
    """dciab seed --remove undoes only what <state>/services/created lists."""
    step = (ROOT / "lib" / "steps" / "services.sh").read_text()
    record = step[step.index("record() {"):]
    record = record[:record.index("\n}\n") + 3]
    script = (f'set -euo pipefail\nCONF_DIR="{tmp_path}"\n{record}'
              'record address eth0 10.0.0.53/24\nrecord port public 53/udp\nrecord address eth0 10.0.0.53/24\n')
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    created = tmp_path / "created"
    assert created.read_text() == "address eth0 10.0.0.53/24\nport public 53/udp\n"
    assert created.stat().st_mode & 0o777 == 0o600
    for call in ('record address "$nic" "$want"', 'record port "$zone" "$p"', 'record pod "$POD"'):
        assert call in step


@pytest.mark.parametrize("kind", ["held", "foreign"])
def test_print_gets_past_the_config_check_with_a_held_host(tmp_path, kind):
    # PR #384 review B1: a held host (or one set up before DCiaB) has no token or tlsFingerprint
    # yet; services, which hypervisors --reinstall needs, goes on with a note.
    import json
    cfg = bare_site(tmp_path)
    installs = tmp_path / ".dciab" / "state" / "installs"
    installs.mkdir(parents=True)
    if kind == "held":
        (installs / "pve01.held").write_text(json.dumps({"outcome": "held", "why": "10.30.110.6:22 answered"}))
    else:
        (installs / "pve01.json").write_text(json.dumps({"outcome": "installed", "started": "x"}))
    r = run(cfg, "--print")
    assert r.returncode == 0, r.stderr
    assert "is not valid" not in r.stderr and r.stderr.count("note: proxmox: deferred: ") == 1
    assert "6 IN PTR pve01.dc3.example.com." in r.stdout
    v = subprocess.run([str(ROOT / "dciab"), "validate", str(cfg)], capture_output=True, text=True)
    assert v.returncode == 1                       # validate still refuses it


# Day 0 DHCP (spec.dhcp, ADR 0001 amendment 3): Kea in the pod


def kea(doc=None, nic="eth0"):
    import json
    return json.loads(render.kea_conf(doc or with_dhcp(), nic))["Dhcp4"]


def test_dhcp_is_off_unless_spec_dhcp_is_set():
    assert render.dhcp(bare()) is None
    assert render.dhcp(with_dhcp())["mode"] == "server"
    files = files_for(bare())
    assert not any(f.startswith("kea") for f in files)
    assert "67/udp" not in render.ports(bare())
    assert render.network(bare())["dhcp"] is False
    # DNS-only sites never run it (validate refuses spec.dhcp without spec.hypervisors).
    doc = existing()
    doc["spec"]["dhcp"] = with_dhcp()["spec"]["dhcp"]
    assert render.dhcp(doc) is None


def test_proxy_mode_is_refused_by_the_renderer_too():
    doc = with_dhcp()
    doc["spec"]["dhcp"] = {"mode": "proxy", "proxy": {"subnets": ["10.30.110.0/24"]}}
    with pytest.raises(render.ServicesError, match="isn't built yet"):
        render.dhcp(doc)


def test_kea_serves_the_node_scope_with_the_config_defaults():
    d = kea()
    assert d["interfaces-config"]["interfaces"] == ["eth0/10.30.110.5"]
    assert d["interfaces-config"]["dhcp-socket-type"] == "raw"
    assert d["authoritative"] is True
    assert d["lease-database"] == {"type": "memfile", "persist": True, "name": "/var/lib/kea/kea-leases4.csv",
                                   "lfc-interval": 3600}
    [subnet] = d["subnet4"]
    assert subnet["subnet"] == "10.30.110.0/24"
    assert subnet["pools"] == [{"pool": "10.30.110.100 - 10.30.110.149"}]
    assert subnet["valid-lifetime"] == 3600
    options = {o["name"]: o["data"] for o in subnet["option-data"]}
    assert options == {"routers": "10.30.110.1", "domain-name-servers": "10.30.110.53, 10.30.110.54",
                       "domain-name": "dc3.example.com"}
    assert subnet["reservations"] == [{"hw-address": "b8:ca:3a:02:00:01", "ip-address": "10.30.110.60",
                                       "hostname": "console01"}]


def test_kea_scope_overrides_and_a_relayed_scope():
    doc = with_dhcp()
    d = doc["spec"]["dhcp"]
    d["scopes"][0].update(dnsServers=["10.30.0.53"], domain="boot.example.com", leaseTime=600)
    d["scopes"].append({"subnet": "10.30.0.0/24", "range": "10.30.0.100-10.30.0.199", "router": "10.30.0.1"})
    d["reservations"].append({"mac": "B8:CA:3A:02:00:02", "name": "bmc-spare", "address": "10.30.0.50"})
    node, remote = kea(doc)["subnet4"]
    assert {o["name"]: o["data"] for o in node["option-data"]} == {
        "routers": "10.30.110.1", "domain-name-servers": "10.30.0.53", "domain-name": "boot.example.com"}
    assert node["valid-lifetime"] == 600
    assert [r["hostname"] for r in node["reservations"]] == ["console01"]
    assert {o["name"]: o["data"] for o in remote["option-data"]}["routers"] == "10.30.0.1"
    assert remote["reservations"] == [{"hw-address": "b8:ca:3a:02:00:02", "ip-address": "10.30.0.50",
                                       "hostname": "bmc-spare"}]
    # Subnet IDs follow the subnet, not its place in the list: leases name them.
    d["scopes"].reverse()
    assert {s["subnet"]: s["id"] for s in kea(doc)["subnet4"]} == {
        node["subnet"]: node["id"], remote["subnet"]: remote["id"]}


def _step_funcs(*names):
    """These functions' text from services.sh (one-liners or blocks ending in a lone "}")."""
    lines = (ROOT / "lib" / "steps" / "services.sh").read_text().splitlines()
    out = []
    for name in names:
        i = next(n for n, line in enumerate(lines) if line.startswith(f"{name}() "))
        j = i if lines[i].rstrip().endswith("}") else next(n for n in range(i, len(lines)) if lines[n] == "}")
        out.append("\n".join(lines[i:j + 1]))
    return "\n".join(out) + "\n"


def _fake(tmp_path, name, body):
    fake = tmp_path / "bin"
    fake.mkdir(parents=True, exist_ok=True)
    (fake / name).write_text("#!/bin/sh\n" + body)
    (fake / name).chmod(0o755)
    return fake


IP_TAGGED = """1: lo    inet 127.0.0.1/8 scope host lo
2: eth1    inet 10.30.110.53/24 scope global eth1
5: vlan110@eth1    inet 10.30.110.5/24 brd 10.30.110.255 scope global noprefixroute vlan110
6: eth2    inet 10.30.110.50/24 scope global eth2
"""


def _addr_nics(tmp_path, ip_out, address):
    fake = _fake(tmp_path, "ip", f"cat <<'EOF'\n{ip_out}EOF\n")
    r = subprocess.run(["bash", "-c", _step_funcs("addr_nics") + f'addr_nics "{address}"'],
                       capture_output=True, text=True, env={"PATH": f"{fake}:/usr/bin:/bin"})
    assert r.returncode == 0, r.stderr
    return r.stdout.split()


def test_kea_listens_on_the_interface_that_holds_the_bootstrap_address(tmp_path):
    """A tagged management VLAN puts spec.bootstrap.address on vlan<id>, not on the NIC that
    spec.bootstrap.interface names (its parent): Kea must name the VLAN interface, or it refuses
    the config (the address isn't on the parent) and restarts forever (#410 review M1)."""
    assert _addr_nics(tmp_path, IP_TAGGED, "10.30.110.5") == ["vlan110"]
    assert _addr_nics(tmp_path, IP_TAGGED, "10.30.110.5") != ["eth1"]
    assert _addr_nics(tmp_path, IP_TAGGED, "10.30.110.55") == []       # preflight stops on it
    assert _addr_nics(tmp_path, IP_TAGGED, "10.30.110.") == []         # whole addresses only
    two = IP_TAGGED + "7: eth3    inet 10.30.110.5/32 scope global eth3\n"
    assert _addr_nics(tmp_path, two, "10.30.110.5") == ["eth3", "vlan110"]   # preflight: more than one
    # What services.sh found is what Kea's file names; nothing looks the NIC up by MAC again.
    doc = with_dhcp()
    assert doc["spec"]["bootstrap"]["interface"] == "b8:ca:3a:00:00:05"
    files = render.render(doc, IMAGES, "localhost/dciab/day0-chrony:x", "/state/services",
                          "/state/isos", "/state/host-isos", dhcp_nic="vlan110")
    assert '"vlan110/10.30.110.5"' in files["kea/kea-dhcp4.conf"]
    assert not hasattr(render, "interface_name")
    # --print on a host without the address: the interface as the config writes it.
    assert '"b8:ca:3a:00:00:05/10.30.110.5"' in files_for(doc)["kea/kea-dhcp4.conf"]
    step = (ROOT / "lib" / "steps" / "services.sh").read_text()
    assert 'args+=(--dhcp-nic "$dhcp_nic")' in step
    assert "no interface on this host holds spec.bootstrap.address" in step
    assert "Kea needs exactly one" in step


def _tagged_nic(tmp_path, holders):
    script = "BOOTSTRAP_ADDRESS=10.30.110.5\n" + _step_funcs("tagged_nic") + 'tagged_nic eth1 "$HOLDERS"\n'
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                          env={"PATH": "/usr/bin:/bin", "HOLDERS": holders})


def test_a_tagged_site_puts_its_services_where_the_bootstrap_address_is(tmp_path):
    """With spec.bootstrap.managementVLAN: tagged the address is on vlan<id>, not on the NIC that
    spec.bootstrap.interface names: the DNS service IPs, the firewalld zone the ports open in
    and the units all use the interface that holds it (#412)."""
    r = _tagged_nic(tmp_path, "vlan110")
    assert r.returncode == 0 and r.stdout == "vlan110\n", r.stderr
    r = _tagged_nic(tmp_path, "")
    assert r.returncode == 1 and "no interface on this host holds spec.bootstrap.address 10.30.110.5" in r.stderr
    assert "the VLAN interface on eth1" in r.stderr
    r = _tagged_nic(tmp_path, "eth3\nvlan110")
    assert r.returncode == 1 and "more than one interface (eth3 vlan110)" in r.stderr
    step = (ROOT / "lib" / "steps" / "services.sh").read_text()
    # The preflight picks it before anything uses $nic: the zone, the address step, apply's
    # --nic (units and prune) all follow.
    pick = step.index('nic="$(tagged_nic "$nic" "$dhcp_nics")"')
    for use in ('zone="$(firewalld_zone "$nic")"', 'add_service_ips "$nic"', 'apply=(--nic "$nic" --zone "$zone")'):
        assert step.index(use) > pick, use
    assert 'if [[ "$DHCP" == 1 || "$TAGGED" == 1 ]]; then' in step
    # #410's stopgap warning is gone for tagged sites: Kea and the services share the interface.
    assert "Kea listens on $dhcp_nic, the DNS service IPs still go on $nic (#412)" not in step
    assert render.network(with_dhcp())["tagged"] is False


# A fake ip for the preflight: IP_TAGGED's addresses, and links as `ip -o link` / `ip -d -o link`
# show them (vlan110 a VLAN on eth1, br0 a bridge over eth2).
FAKE_IP_LINKS = r"""
case "$*" in
  "-o -4 addr show") cat "$IP_ADDRS" ;;
  "-o -4 addr show dev "*) grep -E "^[0-9]+: ${6}(@[^ ]*)? " "$IP_ADDRS" ;;
  "-o link show dev vlan110") echo "5: vlan110@eth1: <BROADCAST,MULTICAST,UP> mtu 1500" ;;
  "-d -o link show dev vlan110") echo "5: vlan110@eth1: <BROADCAST,MULTICAST,UP> mtu 1500 \    vlan protocol 802.1Q id 110 <REORDER_HDR>" ;;
  "-o link show dev vlan120") echo "8: vlan120@eth3: <BROADCAST,MULTICAST,UP> mtu 1500" ;;
  "-d -o link show dev vlan120") echo "8: vlan120@eth3: <BROADCAST,MULTICAST,UP> mtu 1500 \    vlan protocol 802.1Q id 120 <REORDER_HDR>" ;;
  "-o link show dev "*) echo "1: ${5}: <BROADCAST,MULTICAST,UP> mtu 1500" ;;
  "-d -o link show dev "*) echo "1: ${6}: <BROADCAST,MULTICAST,UP> mtu 1500" ;;
  *) exit 1 ;;
esac
"""


def _tagged_preflight(tmp_path, addrs):
    """services.sh's preflight, from its nic_name lookup to the state folder, for a tagged site
    whose spec.bootstrap.interface is eth1; /sys/class/net is a fake with br0 a bridge over eth2."""
    lines = (ROOT / "lib" / "steps" / "services.sh").read_text().splitlines()
    i = next(n for n, line in enumerate(lines) if line.startswith('nic="$(nic_name "$INTERFACE")"'))
    j = next(n for n, line in enumerate(lines) if line.startswith('mkdir -p "$state" && chmod 700'))
    sys_net = tmp_path / "sys"
    for dev in ("eth1", "eth2", "vlan110", "br0/bridge", "br0/brif/eth2"):
        (sys_net / dev).mkdir(parents=True, exist_ok=True)
    funcs = _step_funcs("addr_nics", "tagged_nic", "link_parent", "rides_on", "has_addr").replace(
        "/sys/class/net", str(sys_net))
    (tmp_path / "addrs").write_text(addrs)
    fake = _fake(tmp_path, "ip", FAKE_IP_LINKS)
    script = ("set -euo pipefail\nBOOTSTRAP_ADDRESS=10.30.110.5 INTERFACE=eth1 TAGGED=1 DHCP=0\n"
              'die() { echo "dciab services: $*" >&2; exit 1; }\nnic_name() { echo "$1"; }\n' + funcs
              + 'dhcp_nics="$(addr_nics "$BOOTSTRAP_ADDRESS")"\n'
              + "\n".join(lines[i:j]) + '\necho "nic=$nic"\n')
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                          env={"PATH": f"{fake}:/usr/bin:/bin", "IP_ADDRS": str(tmp_path / "addrs")})


def test_a_tagged_site_without_dhcp_checks_the_address_on_the_vlan_interface(tmp_path):
    """Without spec.dhcp the preflight's has_addr checks the interface tagged_nic picked (vlan110),
    not the parent NIC: a tagged site's parent doesn't hold the address (#412 review)."""
    r = _tagged_preflight(tmp_path, IP_TAGGED)
    assert r.returncode == 0 and r.stdout == "nic=vlan110\n", r.stderr
    assert "warning" not in r.stderr
    # The address on no interface: tagged_nic stops before has_addr.
    r = _tagged_preflight(tmp_path / "none", IP_TAGGED.replace("10.30.110.5/24", "10.30.110.9/24"))
    assert r.returncode == 1 and "no interface on this host holds spec.bootstrap.address" in r.stderr
    # On two interfaces: stops, naming both.
    two = IP_TAGGED + "7: eth3    inet 10.30.110.5/32 scope global eth3\n"
    r = _tagged_preflight(tmp_path / "two", two)
    assert r.returncode == 1 and "more than one interface (eth3 vlan110)" in r.stderr


def test_a_tagged_site_warns_when_the_address_is_not_on_the_bootstrap_nic(tmp_path):
    """The interface that holds the address should carry spec.bootstrap.interface's NIC tagged: a
    VLAN on it or a bridge over it. Elsewhere the services still go there, with a warning."""
    on = lambda dev: IP_TAGGED.replace("vlan110@eth1    inet 10.30.110.5/24", f"{dev}    inet 10.30.110.5/24")
    # A VLAN on another NIC (eth3), or the address on a plain NIC: warned.
    for dev in ("vlan120@eth3", "eth2"):
        r = _tagged_preflight(tmp_path / dev, on(dev))
        name = dev.split("@")[0]
        assert r.returncode == 0 and r.stdout == f"nic={name}\n", r.stderr
        assert f"warning: spec.bootstrap.address is on {name}, which isn't a VLAN on (or a bridge over) eth1" in r.stderr
    # A bridge over the NIC: no warning (br0 is over eth2 in the fake, so the site names eth2).
    sh = _step_funcs("link_parent", "rides_on")
    sys_net = tmp_path / "br" / "sys"
    for dev in ("br0/bridge", "br0/brif/eth2", "br1/bridge", "br1/brif/vlan110"):
        (sys_net / dev).mkdir(parents=True, exist_ok=True)
    fake = _fake(tmp_path / "br", "ip", FAKE_IP_LINKS)
    for args, code in (("br0 eth2", 0), ("br0 eth1", 1), ("br1 eth1", 0), ("vlan110 eth1", 0),
                       ("vlan110 eth2", 1), ("eth1 eth1", 1)):
        r = subprocess.run(["bash", "-c", sh.replace("/sys/class/net", str(sys_net)) + f"rides_on {args}"],
                           capture_output=True, text=True, env={"PATH": f"{fake}:/usr/bin:/bin"})
        assert r.returncode == code, (args, r.stderr)


def test_print_shows_where_a_tagged_site_puts_its_services(tmp_path):
    cfg = bare_site(tmp_path)
    doc = yaml.safe_load(cfg.read_text())
    doc["spec"]["bootstrap"]["managementVLAN"] = "tagged"
    cfg.write_text(yaml.safe_dump(doc, sort_keys=False))
    fake = _fake(tmp_path, "ip", f"cat <<'EOF'\n{IP_TAGGED}EOF\n")
    r = run(cfg, "--print", env_extra={"PATH": f"{fake}:{os.environ['PATH']}"})
    assert r.returncode == 0, r.stderr
    assert "services on: vlan110 (tagged management VLAN)" in r.stdout
    assert "DHCP:        Kea from 10.30.110.5 on vlan110 " in r.stdout
    # Untagged: no such line, as before.
    r = run(bare_site(tmp_path / "u"), "--print", env_extra={"PATH": f"{fake}:{os.environ['PATH']}"})
    assert r.returncode == 0, r.stderr
    assert "services on:" not in r.stdout


def test_kea_retries_sockets_every_5_seconds():
    """Kea retries a socket it can't open every 5 s instead of exiting: without retries the pod's
    restart policy restarted it about 15 times a second while the cause lasted (#410 verification).
    The ready step checks the socket itself, so the retries hide no conflict."""
    ic = kea()["interfaces-config"]
    assert ic["service-sockets-require-all"] is True
    assert ic["service-sockets-retry-wait-time"] == 5000 and ic["service-sockets-max-retries"] >= 1000


SS_KEA = 'UNCONN 0      0      10.30.110.5:67 0.0.0.0:* users:(("kea-dhcp4",pid=27719,fd=11))\n'
SS_OTHER = 'UNCONN 0      0      0.0.0.0%dciab0:67 0.0.0.0:* users:(("dnsmasq",pid=812,fd=4))\n'


def test_the_ready_check_reads_kea_socket_from_ss():
    assert probe.kea_bound(SS_KEA, "10.30.110.5")
    assert not probe.kea_bound(SS_KEA, "10.30.110.50")                 # another address
    assert not probe.kea_bound(SS_KEA.replace("10.30.110.5:67", "10.30.110.5:6767"), "10.30.110.5")
    assert not probe.kea_bound(SS_OTHER, "10.30.110.5")                 # not Kea
    assert not probe.kea_bound("", "10.30.110.5")
    assert probe.kea_bound(SS_KEA.replace("10.30.110.5:67", "10.30.110.5%vlan110:67"), "10.30.110.5")
    assert probe.kea_bound(SS_KEA.replace("10.30.110.5:67", "0.0.0.0:67"), "10.30.110.5")
    assert probe.others_on_dhcp(SS_KEA + SS_OTHER) == ["0.0.0.0 (dnsmasq)"]
    assert probe.others_on_dhcp("UNCONN 0 0 10.30.110.5:67 0.0.0.0:*\n") == ["10.30.110.5 (unknown process)"]
    assert probe.udp_holders(SS_KEA + "garbage line\n") == [("10.30.110.5", ["kea-dhcp4"])]


def _kea_ready(tmp_path, ss_out, logs="", tries=3):
    fake = _fake(tmp_path, "ss", f"cat <<'EOF'\n{ss_out}EOF\n")
    _fake(tmp_path, "podman", f"cat <<'EOF'\n{logs}EOF\n")
    _fake(tmp_path, "sleep", "exit 0\n")
    script = ("set -euo pipefail\nBOOTSTRAP_ADDRESS=10.30.110.5 POD=dciab-services\n"
              + _step_funcs("kea_bound", "kea_ready")
              + f"KEA_TRIES={tries} KEA_SETTLE=0\nif kea_ready; then echo READY; else echo \"NOT: $kea_why\"; fi\n")
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                       env={"PATH": f"{fake}:/usr/bin:/bin", "PYTHONPATH": str(ROOT / "lib")})
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def test_the_ready_step_wants_the_socket_not_the_log_line(tmp_path):
    """DHCP4_STARTED is logged even when Kea opened no socket; the ready step checks ss."""
    started = "2026-12-04 07:51:08.054 INFO  [kea-dhcp4.dhcp4/1.1] DHCP4_STARTED Kea DHCPv4 server version 3.0.5 started\n"
    assert _kea_ready(tmp_path / "a", SS_KEA, started) == "READY"
    out = _kea_ready(tmp_path / "b", "", started)
    assert out == "NOT: Kea holds no socket on 10.30.110.5:67 after 3s"
    out = _kea_ready(tmp_path / "c", SS_OTHER, started)
    assert out.endswith("; UDP 67 is held by 0.0.0.0 (dnsmasq)")
    nosock = ("2026-12-04 07:51:08.053 WARN  [kea-dhcp4.dhcpsrv/1.1] DHCPSRV_NO_SOCKETS_OPEN no interface "
              "configured to listen to DHCP traffic\n") + started
    out = _kea_ready(tmp_path / "d", "", nosock)
    assert out.startswith("NOT: Kea opened no socket on 10.30.110.5:67: WARN") and "DHCPSRV_NO_SOCKETS_OPEN" in out
    nolink = ("2026-12-04 15:56:55.010 WARN  [kea-dhcp4.dhcpsrv/1.1] DHCPSRV_OPEN_SOCKET_FAIL failed to open "
              "socket: the interface dciab0 is not running\n") + nosock
    out = _kea_ready(tmp_path / "e", "", nolink)
    assert out.endswith("(the interface has no link: check its cable or switch port)")
    step = (ROOT / "lib" / "steps" / "services.sh").read_text()
    assert 'kea_ready || die "not ready: DHCP: $kea_why' in step
    assert "grep -q DHCP4_STARTED" not in step


def test_kea_joins_the_pod_with_net_raw_and_its_leases_dir():
    files = render.render(with_dhcp(), IMAGES, "localhost/dciab/day0-chrony:x", "/state/services",
                          "/state/isos", "/state/host-isos", dhcp_nic="dciab0")
    assert '"dciab0/10.30.110.5"' in files["kea/kea-dhcp4.conf"]
    pod = yaml.safe_load(files["pod.yaml"])
    [c] = [c for c in pod["spec"]["containers"] if c["name"] == "kea"]
    assert c["image"] == IMAGES["kea"]
    assert c["securityContext"]["capabilities"] == {"add": ["NET_RAW"]}
    # Stale pid files, Kea's own and kea-lfc's (on the persistent leases mount), from a killed run.
    assert c["command"][-1] == ("rm -f /run/kea/*.pid /var/lib/kea/*.pid && "
                                "exec /usr/sbin/kea-dhcp4 -c /etc/kea/kea-dhcp4.conf")
    mounts = {m["name"]: m for m in c["volumeMounts"]}
    assert mounts["kea"]["mountPath"] == "/etc/kea" and mounts["kea"]["readOnly"] is True
    assert mounts["kea-leases"]["mountPath"] == "/var/lib/kea" and "readOnly" not in mounts["kea-leases"]
    vols = {v["name"]: v["hostPath"] for v in pod["spec"]["volumes"]}
    # Both image VOLUMEs (/etc/kea, /var/lib/kea) are covered, so podman makes no anonymous volume.
    assert vols["kea"] == {"path": "/state/services/kea", "type": "Directory"}
    assert vols["kea-leases"] == {"path": "/state/services/kea-leases", "type": "DirectoryOrCreate"}
    assert render.ports(with_dhcp())[-1] == "67/udp"
    assert cli.pod_images(with_dhcp(), IMAGES)[-1] == IMAGES["kea"]


def test_a_reservation_gets_dns_records():
    zones = render.zones(with_dhcp())
    assert "console01 IN A 10.30.110.60" in zone_lines(zones["dc3.example.com"])
    assert "60 IN PTR console01.dc3.example.com." in zone_lines(zones["110.30.10.in-addr.arpa"])
    # A hypervisor host's own reservation adds nothing; under another name it adds no second PTR.
    doc = with_dhcp()
    doc["spec"]["dhcp"]["reservations"] = [
        {"mac": "b8:ca:3a:01:03:01", "name": "pve01", "address": "10.30.110.6"},
        {"mac": "b8:ca:3a:01:03:02", "name": "pve02-install", "address": "10.30.110.7"}]
    zones = render.zones(doc)
    forward = zone_lines(zones["dc3.example.com"])
    assert forward.count("pve01 IN A 10.30.110.6") == 1 and "pve02-install IN A 10.30.110.7" in forward
    assert [p for p in zone_lines(zones["110.30.10.in-addr.arpa"]) if p.startswith("7 ")] == [
        "7 IN PTR pve02.dc3.example.com."]


def test_dropped_dhcp_removes_keas_config_but_keeps_its_leases(tmp_path):
    conf = tmp_path / "services"
    cli.write(files_for(with_dhcp()), conf)
    (conf / "kea-leases").mkdir()
    (conf / "kea-leases" / "kea-leases4.csv").write_text("address,hwaddr\n")
    changed = cli.write(files_for(bare()), conf)
    assert "kea/kea-dhcp4.conf (removed)" in changed
    assert (conf / "kea-leases" / "kea-leases4.csv").exists()


def test_print_shows_the_dhcp_plan(tmp_path):
    cfg = bare_site(tmp_path)
    r = run(cfg, "--print")
    assert r.returncode == 0, r.stderr
    # This host doesn't have the bootstrap address.
    assert "DHCP:        Kea from 10.30.110.5 on the interface that holds it (not exactly one here)" in r.stdout
    assert "--- " + str(tmp_path / ".dciab/state/services/kea/kea-dhcp4.conf") in r.stdout
    assert '"pool": "10.30.110.100 - 10.30.110.149"' in r.stdout
    assert "console01 IN A 10.30.110.60" in r.stdout


def test_print_without_root_on_a_root_only_state_folder_says_so(tmp_path, monkeypatch, capsys):
    """#434: as for hypervisors and templates --print (#387, #400), a root-only state folder on a
    site with spec.hypervisors is refused up front with exit 2, not as an invalid config."""
    from pathlib import Path
    from dciab_hypervisors import cli as hv_cli
    cfg = bare_site(tmp_path)
    state = tmp_path / ".dciab" / "state"
    state.mkdir(parents=True)
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)
    real_access = os.access
    monkeypatch.setattr(hv_cli.os, "access",
                        lambda p, m, *a, **k: False if Path(p) == state else real_access(p, m, *a, **k))
    code = cli.main(["--root", str(ROOT), "--state", str(state), str(cfg), "env"])
    out, err = capsys.readouterr()
    assert code == 2 and out == ""
    assert f"dciab services: can't read {state}: permission denied" in err and "sudo" in err


def test_print_without_root_on_a_dns_only_site_ignores_a_root_only_state_folder(tmp_path, monkeypatch, capsys):
    """No spec.hypervisors: no install records are read, so a root-only state folder is no reason
    to refuse (root_only_state)."""
    from pathlib import Path
    from dciab_hypervisors import cli as hv_cli
    bare_site(tmp_path)
    cfg = tmp_path / "proxmox.yaml"
    cfg.write_text((ROOT / "examples" / "proxmox.yaml").read_text())
    monkeypatch.setenv("DCIAB_PVE_TOKEN", "x")
    monkeypatch.setenv("DCIAB_PVE_CSI_TOKEN", "y")
    state = tmp_path / ".dciab" / "state"
    state.mkdir(parents=True)
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)
    real_access = os.access
    monkeypatch.setattr(hv_cli.os, "access",
                        lambda p, m, *a, **k: False if Path(p) == state else real_access(p, m, *a, **k))
    code = cli.main(["--root", str(ROOT), "--state", str(state), str(cfg), "env"])
    assert code == 0 and "can't read" not in capsys.readouterr().err


@pytest.mark.skipif(os.geteuid() == 0, reason="needs a user that can't read a mode-0 folder (CI's runs)")
@pytest.mark.parametrize("print_only", [True, False])
def test_as_a_user_on_a_real_root_only_state_folder(tmp_path, print_only):
    """Through services.sh, as a user: --print says the state folder can't be read (exit 2, the
    helper's code); a run without --print says it must run as root (exit 1), not --print's advice."""
    cfg = bare_site(tmp_path)
    state = tmp_path / ".dciab" / "state"
    state.mkdir(parents=True)
    state.chmod(0)
    try:
        r = run(cfg, "--print") if print_only else run(cfg)
    finally:
        state.chmod(0o700)
    if print_only:
        assert r.returncode == 2, r.stderr
        assert f"can't read {state}: permission denied" in r.stderr
    else:
        assert r.returncode == 1, r.stderr
        assert "must run as root" in r.stderr and "--print needs" not in r.stderr
