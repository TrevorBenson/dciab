"""The site's own DNS on Day 0: spec.dns.servedBy site (ADR 0001, amendment 4)."""

import copy
import os
import subprocess

import pytest
import yaml

from conftest import ROOT, SECRET_FILES, errors, intermediate_pem, load_example

import dciab_dns
from dciab_cluster.values import cluster_values
from dciab_hypervisors import answer
from dciab_seed import cli as seed_cli
from dciab_seed.plan import SeedError
from dciab_services import render
from dciab_status import cli as status_cli
from dciab_validate import live

SITE = ["10.30.0.53", "10.30.1.53"]
CA = "-----BEGIN CERTIFICATE-----\nMIIBdummyCertificateForTests\n-----END CERTIFICATE-----\n"
IMAGES = {"coredns": "example/coredns@sha256:aa", "caddy": "example/caddy@sha256:bb",
          "chrony": "example/day0-chrony:4.6-x@sha256:dd", "kea": "example/kea-dhcp4:3.0@sha256:ee"}


def site_dns(name="proxmox", keep_service_ips=False):
    """An example with the site's DNS: no upstreamResolvers or isolated, and no DNS service IPs
    unless DCiaB still serves NTP on them."""
    doc = copy.deepcopy(load_example(name))
    net = doc["spec"]["network"]
    for k in ("upstreamResolvers", "isolated") + (() if keep_service_ips else ("dnsServiceIPs",)):
        net.pop(k, None)
    doc["spec"]["dns"] = {"servedBy": "site", "servers": list(SITE)}
    return doc


def bare_site_dns():
    """proxmox-bare with the site's DNS: DCiaB still serves NTP there, on the service IPs."""
    return site_dns("proxmox-bare", keep_service_ips=True)


def files_for(doc):
    return render.render(doc, IMAGES, "localhost/dciab/day0-chrony:x", "/s", "/i", "/h")


# --- the schema and validate --------------------------------------------------------------------

def test_the_examples_dns():
    # The Proxmox VE examples keep DCiaB's DNS (the lab builds its config from proxmox.yaml, and
    # its offline network has no site DNS); the vSphere one shows the site's.
    for name in ("proxmox", "proxmox-bare"):
        spec = load_example(name)["spec"]
        assert not dciab_dns.site_dns(spec)
        assert dciab_dns.resolvers(spec) == spec["network"]["dnsServiceIPs"]
    spec = load_example("vsphere")["spec"]
    assert dciab_dns.site_dns(spec) and dciab_dns.resolvers(spec) == ["10.0.0.53", "10.0.1.53"]
    assert "dnsServiceIPs" not in spec["network"] and "upstreamResolvers" not in spec["network"]


def test_a_site_dns_config_is_valid(site):
    code, report = site.validate(site_dns())
    assert errors(report) == [] and code == 0, errors(report)
    code, report = site.validate(bare_site_dns())
    assert errors(report) == [] and code == 0, errors(report)


@pytest.mark.parametrize("change,path", [
    (lambda d: d["spec"]["dns"].pop("servers"), "spec.dns"),
    (lambda d: d["spec"]["network"].update(upstreamResolvers=["10.0.0.1"]), "spec.network"),
    (lambda d: d["spec"]["network"].update(isolated=True), "spec.network"),
    (lambda d: d["spec"].update(dns={"servedBy": "dciab", "servers": ["10.0.0.1"]}), "spec.dns"),
])
def test_the_schema_refuses_mixed_settings(site, change, path):
    doc = site_dns()
    change(doc)
    _, report = site.validate(doc)
    assert any(f["path"].startswith(path) for f in errors(report)), errors(report)


def test_dciabs_dns_still_needs_its_service_ips_and_upstream(site):
    doc = copy.deepcopy(load_example("proxmox"))
    doc["spec"]["network"].pop("dnsServiceIPs")
    _, report = site.validate(doc)
    assert [f["path"] for f in errors(report)] == ["spec.network.dnsServiceIPs"], errors(report)


def test_dciabs_ntp_still_needs_the_service_ips(site):
    doc = bare_site_dns()
    doc["spec"]["network"].pop("dnsServiceIPs")
    _, report = site.validate(doc)
    assert [f["path"] for f in errors(report)] == ["spec.network.dnsServiceIPs"], errors(report)


def test_the_sites_servers_are_never_dciabs_addresses(site):
    doc = bare_site_dns()
    doc["spec"]["dns"]["servers"] = ["10.30.110.53"]
    _, report = site.validate(doc)
    assert [f["path"] for f in errors(report)] == ["spec.dns.servers[0]"], errors(report)


# --- every DNS client points at the site's servers ------------------------------------------------

def test_nodes_hypervisors_dhcp_and_the_bootstrap_host_use_the_sites_servers():
    doc = bare_site_dns()
    assert cluster_values(doc, "mgmt", CA)["nodes"]["dnsServers"] == SITE
    host = doc["spec"]["hypervisors"]["hosts"][0]
    assert f'dns = "{SITE[0]}"' in answer.render(doc, host, "$6$fake$x")
    kea = files_for(doc)["kea/kea-dhcp4.conf"]
    assert ", ".join(SITE) in kea and "10.30.110.53" not in kea
    from dciab_bootstrap_host.setup import plan_network
    doc["spec"]["bootstrap"]["managementVLAN"] = "untagged"
    assert plan_network(doc)["dns"] == SITE


def test_dciabs_dns_is_unchanged_for_nodes():
    doc = load_example("proxmox-bare")
    assert cluster_values(doc, "mgmt", CA)["nodes"]["dnsServers"] == ["10.30.110.53", "10.30.110.54"]


# --- no CoreDNS; the records the site must hold ---------------------------------------------------

def test_a_bare_site_runs_no_coredns_and_opens_no_dns_port():
    doc = bare_site_dns()
    files = files_for(doc)
    assert not any(f.startswith("coredns/") for f in files)
    pod = yaml.safe_load(files["pod.yaml"].split("\n", 1)[1])
    names = [c["name"] for c in pod["spec"]["containers"]]
    assert "coredns" not in names and "caddy" in names and "chrony-1" in names
    assert "53/udp" not in render.ports(doc) and "123/udp" in render.ports(doc)
    net = render.network(doc)
    assert net["serviceIPs"] == ["10.30.110.53", "10.30.110.54"] and not net["dns"] and net["needed"]


def test_with_the_sites_ntp_too_no_service_ip_is_added():
    doc = bare_site_dns()
    doc["spec"]["time"] = {"servedBy": "site", "servers": ["10.30.0.123"]}
    doc["spec"]["network"].pop("dnsServiceIPs")
    assert render.network(doc)["serviceIPs"] == []


def test_an_existing_site_with_the_sites_dns_runs_nothing():
    doc = site_dns()
    assert not render.needed(doc)
    assert render.needed(load_example("proxmox"))       # DCiaB's DNS: CoreDNS alone


def test_the_records_are_dciabs_own_without_dns1_and_dns2():
    names = [n for n, _, _ in render.records(bare_site_dns())]
    assert names[:2] == ["bootstrap", "registry"] and "dns1" not in names and "pve01" in names
    zone = render.site_zone(site_dns())
    assert zone == ["bootstrap.dc3.example.com. 300 IN A 10.30.110.5",
                    "registry.dc3.example.com. 300 IN A 10.30.110.5",
                    "5.110.30.10.in-addr.arpa. 300 IN PTR bootstrap.dc3.example.com."]


def site_files(tmp_path, doc):
    for rel in SECRET_FILES:
        p = tmp_path / "secrets" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(intermediate_pem() if rel == "pki/intermediate.crt" else "x\n")
        p.chmod(0o600)
    cfg = tmp_path / "dciab.yaml"
    cfg.write_text(yaml.safe_dump(doc, sort_keys=False))
    return cfg


def step(*args):
    env = {**os.environ, "DCIAB_PVE_TOKEN": "x", "DCIAB_PVE_CSI_TOKEN": "y"}
    return subprocess.run([str(ROOT / "dciab"), *map(str, args)], capture_output=True, text=True, env=env)


def test_services_says_there_is_nothing_to_run_and_lists_the_records(tmp_path):
    cfg = site_files(tmp_path, site_dns())
    # A run needs root (asked before the plan is read); --print doesn't. CI's seed job runs it as root.
    for extra in (((),) if os.geteuid() == 0 else ()) + (("--print",),):
        r = step("services", cfg, "--state", tmp_path / "state", *extra)
        assert r.returncode == 0, r.stderr
        assert "nothing to run: the site serves DNS" in r.stdout
        assert "registry.dc3.example.com. 300 IN A 10.30.110.5" in r.stdout


def test_services_print_on_a_bare_site_shows_the_records(tmp_path):
    cfg = site_files(tmp_path, bare_site_dns())
    r = step("services", cfg, "--state", tmp_path / "state", "--print")
    assert r.returncode == 0, r.stderr
    assert "address:     10.30.110.53/24 (NTP)" in r.stdout
    assert "DNS:         the site's" in r.stdout and "pve01.dc3.example.com. 300 IN A 10.30.110.6" in r.stdout
    assert "coredns" not in r.stdout.lower()


def test_up_print_lists_the_records_before_seed(tmp_path):
    cfg = site_files(tmp_path, site_dns())
    r = step("up", cfg, "--state", tmp_path / "state", "--print")
    assert "the site's DNS must hold these records" in r.stdout, r.stdout + r.stderr
    assert "registry.dc3.example.com. 300 IN A 10.30.110.5" in r.stdout


# --- the checks: validate --live, seed, status ----------------------------------------------------

def fake_dns(table):
    """probe.dns over a {(server, name, type): answers} table; a missing server never answers."""
    servers = {s for s, _, _ in table}

    def dns(server, name, qtype, timeout=2.0, port=53):
        if server not in servers:
            return None
        return table.get((server, name, qtype), [])
    return dns


def full_table(doc, servers=SITE):
    domain = doc["spec"]["network"]["domain"]
    out = {}
    for s in servers:
        for name, addr, ptr in render.records(doc):
            out[(s, f"{name}.{domain}", "A")] = [addr]
            if ptr:
                out[(s, ".".join(reversed(addr.split("."))) + ".in-addr.arpa", "PTR")] = [f"{name}.{domain}"]
    return out


def test_live_passes_when_the_site_holds_every_record(monkeypatch):
    from dciab_services import probe
    doc = bare_site_dns()
    monkeypatch.setattr(probe, "dns", fake_dns(full_table(doc)))
    r = live.check_site_records(("spec", "dns", "servers", 0), SITE[0], doc["spec"], 1.0)
    assert r.findings == [] and "holds the 6 records" in r.notes[0], (r.findings, r.notes)


def test_live_fails_on_a_missing_record_and_lists_them_all(monkeypatch):
    from dciab_services import probe
    doc = bare_site_dns()
    table = full_table(doc)
    table.pop((SITE[0], "registry.dc3.example.com", "A"))
    table.pop((SITE[0], "6.110.30.10.in-addr.arpa", "PTR"))
    monkeypatch.setattr(probe, "dns", fake_dns(table))
    r = live.check_site_records(("spec", "dns", "servers", 0), SITE[0], doc["spec"], 1.0)
    sev = [(f.severity, f.found) for f in r.findings]
    assert sev[0][0] == "error" and "registry.dc3.example.com (no address, not 10.30.110.5)" in sev[0][1]
    assert sev[1][0] == "warning" and "10.30.110.6 -> pve01.dc3.example.com" in sev[1][1]
    assert "registry.dc3.example.com. 300 IN A 10.30.110.5" in r.notes[0]


def test_live_checks_each_site_server_and_skips_upstream(monkeypatch):
    spec = site_dns()["spec"]
    names = [n for n, _ in live.tasks(spec, ROOT, 1.0) if n.startswith("DNS")]
    assert names == [f"DNS records {SITE[0]}", f"DNS records {SITE[1]}", f"DNS {SITE[0]}", f"DNS {SITE[1]}"]


class Settings:
    domain = "dc3.example.com"
    address = "10.30.110.5"


def test_seed_stops_with_the_records_until_the_site_holds_registry(monkeypatch):
    from dciab_services import probe
    doc = site_dns()
    monkeypatch.setattr(probe, "dns", fake_dns({(SITE[0], "x", "A"): [], (SITE[1], "x", "A"): []}))
    with pytest.raises(SeedError) as exc:
        seed_cli.site_dns_check(doc, Settings, timeout=0)
    assert f"{SITE[0]} doesn't hold bootstrap.dc3.example.com (no address, not 10.30.110.5)" in str(exc.value)
    assert "registry.dc3.example.com. 300 IN A 10.30.110.5" in str(exc.value)
    monkeypatch.setattr(probe, "dns", fake_dns(full_table(doc)))
    seed_cli.site_dns_check(doc, Settings, timeout=0)


def test_seed_says_a_silent_server_doesnt_answer_and_retries_only_that(monkeypatch):
    from dciab_services import probe
    doc = site_dns()
    calls = []

    def dns(server, name, qtype, timeout=2.0, port=53):
        calls.append(server)
        return None
    monkeypatch.setattr(probe, "dns", dns)
    monkeypatch.setattr(probe, "wait", lambda deadline, delays: len(calls) < 6)
    with pytest.raises(SeedError) as exc:
        seed_cli.site_dns_check(doc, Settings, timeout=5)
    assert f"{SITE[0]} doesn't answer DNS" in str(exc.value) and len(calls) > 2
    # A missing record is final at once: no retry.
    calls.clear()
    monkeypatch.setattr(probe, "dns", lambda s, n, q, timeout=2.0, port=53: calls.append(s) or [])
    with pytest.raises(SeedError):
        seed_cli.site_dns_check(doc, Settings, timeout=5)
    assert len(calls) == len(SITE) * len(render.records(doc))     # each A record once per server


def test_seed_retires_its_dns_only_pod_once_the_sites_dns_answers(monkeypatch, tmp_path):
    seed_cli.save_created(tmp_path, {"services": "dns-only", "kind": "dciab-bootstrap"})
    removed = []
    monkeypatch.setattr(seed_cli, "remove_services", lambda state: removed.append(state) or [])
    seed_cli.retire_dns_only(tmp_path, site_dns())
    assert removed == [tmp_path] and seed_cli.load_created(tmp_path) == {"kind": "dciab-bootstrap"}
    seed_cli.retire_dns_only(tmp_path, site_dns())              # nothing recorded: nothing to do
    assert removed == [tmp_path]
    seed_cli.save_created(tmp_path, {"services": "dns-only"})
    monkeypatch.setattr(seed_cli, "remove_services", lambda state: ["pod dciab-services"])
    with pytest.raises(SeedError, match="couldn't remove the earlier DNS-only services"):
        seed_cli.retire_dns_only(tmp_path, site_dns())
    assert seed_cli.load_created(tmp_path) == {"services": "dns-only"}   # kept for --remove


def test_seed_starts_no_dns_service_with_the_sites_dns(monkeypatch, tmp_path):
    cfg = tmp_path / "dciab.yaml"
    cfg.write_text(yaml.safe_dump(site_dns()))
    called = []
    monkeypatch.setattr(seed_cli, "site_dns_check", lambda *a, **k: called.append(1))
    monkeypatch.setattr(seed_cli, "retire_dns_only", lambda state, site: called.append(2))
    monkeypatch.setattr(seed_cli.subprocess, "run", lambda *a, **k: pytest.fail("ran dciab services"))
    seed_cli.step_dns(ROOT, cfg, tmp_path, tmp_path, Settings)
    assert called == [1, 2]                                    # checked first, then the old pod goes


def test_status_checks_the_sites_servers():
    doc = site_dns()
    seen = []

    def resolve(ip, name, qtype="A"):
        seen.append(ip)
        return full_table(doc).get((ip, name, qtype), [])
    got = status_cli.check_services(doc, resolve=resolve)
    assert set(seen) == set(SITE) and got["status"] == "ok", got
    # A missing PTR is no failure; a missing A record is.
    table = {k: v for k, v in full_table(doc).items() if k[2] != "PTR"}
    assert status_cli.check_services(doc, resolve=lambda ip, n, q="A": table.get((ip, n, q), []))["status"] == "ok"
    table.pop((SITE[1], "registry.dc3.example.com", "A"))
    got = status_cli.check_services(doc, resolve=lambda ip, n, q="A": table.get((ip, n, q), []))
    assert got["status"] == "down" and f"{SITE[1]} doesn't hold registry.dc3.example.com" in got["detail"], got


def test_services_ready_fails_on_the_sites_missing_records_on_a_bare_site(monkeypatch):
    from dciab_services import cli as services_cli, probe
    doc = bare_site_dns()
    table = full_table(doc)
    table.pop((SITE[0], "pve01.dc3.example.com", "A"))
    monkeypatch.setattr(probe, "dns", fake_dns(table))
    monkeypatch.setattr(probe, "ntp", lambda ip, *a, **k: 3)
    monkeypatch.setattr(probe, "http", lambda url, *a, **k: True)
    failed = services_cli.check(doc, timeout=0)
    assert failed == [f"the site's DNS: {SITE[0]} doesn't hold pve01.dc3.example.com (no address, not 10.30.110.6) "
                      "(dciab services --print lists every record it must hold)"], failed
    monkeypatch.setattr(probe, "dns", fake_dns(full_table(doc)))
    assert services_cli.check(doc, timeout=0) == []
    assert services_cli.ready_parts(render.network(doc)) == "HTTP, NTP"


def test_ptrs_are_asked_only_for_node_network_addresses():
    doc = bare_site_dns()
    doc["spec"]["dhcp"]["reservations"].append({"name": "bmc9", "mac": "aa:bb:cc:dd:ee:09", "address": "10.30.120.99"})
    zone = render.site_zone(doc)
    assert "bmc9.dc3.example.com. 300 IN A 10.30.120.99" in zone
    ptrs = [z for z in zone if " PTR " in z]
    assert ptrs and all(".110.30.10.in-addr.arpa." in z for z in ptrs), ptrs


def test_live_asks_the_sites_dns_for_names_inside_the_domain():
    spec = site_dns()["spec"]
    spec["platform"]["proxmox"]["url"] = "https://pve01.dc3.example.com:8006"
    assert "pve01.dc3.example.com" in live.dns_names(spec)
    assert not any(n.startswith(("registry.", "bootstrap.")) for n in live.dns_names(spec))
    dciab = load_example("proxmox")["spec"]
    dciab["platform"]["proxmox"]["url"] = "https://pve01.dc3.example.com:8006"
    assert "pve01.dc3.example.com" not in live.dns_names(dciab)   # DCiaB's DNS answers it itself


def test_unused_service_ips_are_a_warning(site):
    from conftest import warnings
    doc = site_dns(keep_service_ips=True)
    _, report = site.validate(doc)
    assert [w["path"] for w in warnings(report) if "dnsServiceIPs" in w["path"]] == ["spec.network.dnsServiceIPs"]


def test_ipam_names_no_dns_service_with_the_sites_dns():
    from dciab_services import ipam
    unused = site_dns(keep_service_ips=True)["spec"]          # the site serves DNS and time: nothing on them
    assert ipam.service_addresses(unused) == []
    assert ipam.service_addresses(bare_site_dns()["spec"]) == [
        ("10.30.110.53", "Day 0 NTP service IP", ""), ("10.30.110.54", "Day 0 NTP service IP", "")]
    assert ipam.service_addresses(load_example("proxmox-bare")["spec"])[0] == (
        "10.30.110.53", "Day 0 DNS service IP", "dns1.dc3.example.com")


def test_seed_refuses_the_site_servers_while_they_are_its_own_pods_addresses(tmp_path):
    (tmp_path / "services").mkdir()
    (tmp_path / "services" / "created").write_text("address dciab0 10.30.0.53/24\nport public 53/udp runtime\n")
    with pytest.raises(SeedError, match="10.30.0.53, which DCiaB's own DNS-only pod still answers on"):
        seed_cli.not_our_own(site_dns(), tmp_path)
    (tmp_path / "services" / "created").write_text("address dciab0 10.30.110.53/24\n")
    seed_cli.not_our_own(site_dns(), tmp_path)                       # other addresses: fine


def test_seed_keeps_the_dns_only_pod_once_mgmt_exists(monkeypatch, tmp_path):
    seed_cli.save_created(tmp_path, {"services": "dns-only"})
    (tmp_path / "mgmt-values.yaml").write_text("{}\n")
    monkeypatch.setattr(seed_cli, "remove_services", lambda state: pytest.fail("removed the pod MGMT uses"))
    seed_cli.retire_dns_only(tmp_path, site_dns())
    assert seed_cli.load_created(tmp_path) == {"services": "dns-only"}
    # On a bare site, the pod is dciab services' full one now: never seed's to remove.
    (tmp_path / "mgmt-values.yaml").unlink()
    seed_cli.retire_dns_only(tmp_path, bare_site_dns())
    assert seed_cli.load_created(tmp_path) == {"services": "dns-only"}


def test_the_sites_resolvers_are_claimed_like_any_address(site):
    doc = bare_site_dns()
    lo = doc["spec"]["dhcp"]["scopes"][0]["range"].split("-")[0]
    doc["spec"]["dns"]["servers"] = [lo]                       # inside the DHCP pool, no scope dnsServers
    doc["spec"]["dhcp"]["scopes"][0].pop("dnsServers", None)
    _, report = site.validate(doc)
    assert any(f["path"].startswith("spec.dhcp.scopes[0]") and "spec.dns.servers[0]" in f["found"]
               for f in errors(report)), errors(report)
    doc = site_dns()
    mgmt = doc["spec"]["clusters"]["mgmt"]["nodeIPRange"].split("-")[0]
    doc["spec"]["dns"]["servers"] = [mgmt]                     # inside MGMT's node range
    _, report = site.validate(doc)
    assert any("spec.dns.servers[0]" in f["found"] or f["path"] == "spec.dns.servers[0]" for f in errors(report)), errors(report)
