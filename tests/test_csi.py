"""addons/csi: the Proxmox CSI plugin and the vSphere CSI driver from their pinned upstream
manifests, their credentials Secrets, and what validate says about them."""

import copy
import base64
import hashlib
import importlib.util
import os
import shutil
import subprocess
import sys

import pytest
import yaml

from conftest import ROOT, errors, load_example, warnings

sys.path.insert(0, str(ROOT / "addons" / "csi"))

import csi  # noqa: E402

LOCK = yaml.safe_load((ROOT / "bundle.lock").read_text())
INSTALL = ROOT / "addons" / "csi" / "install.sh"


def _fetch():
    spec = importlib.util.spec_from_file_location("fetch_crds", ROOT / "hack" / "fetch_crds.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CRDS = _fetch().cache_dir(LOCK)
needs_manifests = pytest.mark.skipif(not (CRDS / ".complete").is_file(), reason="run hack/fetch_crds.py first")


def decoded(secret):
    return {k: base64.b64decode(v).decode() for k, v in secret["data"].items()}


def by_kind(docs, kind, name=None):
    return [d for d in docs if d["kind"] == kind and (name is None or d["metadata"]["name"] == name)]


# --- pins -----------------------------------------------------------------------------------

def test_drivers_are_pinned_with_checksums():
    for name in ("proxmox-csi", "vsphere-csi"):
        files = csi.manifest_files(LOCK, name)
        assert files
        for _, _, key in files:
            assert len(LOCK["checksums"][key]) == 64, key


def test_fetch_crds_fetches_the_manifests_raw_at_their_tags():
    urls = [u for _, _, u in _fetch().csi_files(LOCK)]
    assert "https://raw.githubusercontent.com/sergelogvinov/proxmox-csi-plugin/v0.22.1/docs/deploy/proxmox-csi-plugin-release.yml" in urls
    # The manifests are part of the cache key, so a bump fetches again.
    other = dict(LOCK, csiDrivers={})
    assert _fetch().cache_dir(other) != CRDS


def test_a_changed_manifest_is_refused(tmp_path):
    folder, name, _ = csi.manifest_files(LOCK, "proxmox-csi")[0]
    (tmp_path / folder).mkdir()
    (tmp_path / folder / name).write_text("kind: Namespace\n")
    with pytest.raises(csi.CSIError, match="refusing"):
        csi.load_manifests(LOCK, "proxmox-csi", tmp_path)


def mgmt_csi(doc):
    """Opt MGMT in to block's Proxmox CSI settings with overrides.mgmt, written in full."""
    block = doc["spec"]["storage"]["block"]
    block["overrides"] = {"mgmt": {"provider": "proxmox-csi", "proxmoxCSI": copy.deepcopy(block["proxmoxCSI"])}}
    return doc


# --- rendering ------------------------------------------------------------------------------

@needs_manifests
def test_proxmox_render():
    spec = load_example("proxmox")["spec"]
    docs = csi.render(spec, "infra", csi.load_manifests(LOCK, "proxmox-csi", CRDS))
    [ns] = by_kind(docs, "Namespace")
    assert ns["metadata"]["name"] == "csi-proxmox"
    assert ns["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "privileged"
    assert by_kind(docs, "CSIDriver", "csi.proxmox.sinextra.dev")
    [ctrl] = by_kind(docs, "Deployment")
    plugin = next(c for c in ctrl["spec"]["template"]["spec"]["containers"] if c["name"] == "proxmox-csi-plugin-controller")
    # TLS trust comes from the config's ca_file, not the environment: SSL_CERT_FILE would
    # keep the image's public CAs. The config's Secret is mounted where ca_file points.
    assert not any(e["name"].startswith("SSL_CERT") for e in plugin.get("env", []))
    mount = next(m for m in plugin["volumeMounts"] if m["mountPath"].rstrip("/") == "/etc/proxmox")
    vol = next(v for v in ctrl["spec"]["template"]["spec"]["volumes"] if v["name"] == mount["name"])
    assert vol["secret"]["secretName"] == "proxmox-csi-plugin"
    assert by_kind(docs, "DaemonSet")


@needs_manifests
def test_vsphere_render_drops_what_dciab_doesnt_use():
    spec = load_example("vsphere")["spec"]
    docs = csi.render(spec, "infra", csi.load_manifests(LOCK, "vsphere-csi", CRDS))
    assert [d["metadata"]["name"] for d in by_kind(docs, "DaemonSet")] == ["vsphere-csi-node"]
    [ctrl] = by_kind(docs, "Deployment", "vsphere-csi-controller")
    names = [c["name"] for c in ctrl["spec"]["template"]["spec"]["containers"]]
    assert "csi-snapshotter" not in names and "vsphere-csi-controller" in names
    assert ctrl["spec"]["replicas"] == 3
    prov = next(c for c in ctrl["spec"]["template"]["spec"]["containers"] if c["name"] == "csi-provisioner")
    assert "--feature-gates=Topology=true" in prov["args"]   # the example has vSphere zones
    spec["clusters"]["infra"]["controlPlane"]["replicas"] = 1
    spec["failureDomains"]["domains"] = []
    docs = csi.render(spec, "infra", csi.load_manifests(LOCK, "vsphere-csi", CRDS))
    [ctrl] = by_kind(docs, "Deployment", "vsphere-csi-controller")
    assert ctrl["spec"]["replicas"] == 1
    prov = next(c for c in ctrl["spec"]["template"]["spec"]["containers"] if c["name"] == "csi-provisioner")
    assert not any("Topology" in a for a in prov["args"])


def test_render_needs_an_array_driver():
    with pytest.raises(csi.CSIError, match="not an array CSI driver"):
        csi.driver(load_example("metal3-cluster")["spec"], "infra")
    # MGMT keeps no volumes (ADR 0008, decision 4a): no driver without overrides.mgmt.
    with pytest.raises(csi.CSIError, match="overrides.mgmt"):
        csi.driver(load_example("proxmox")["spec"], "mgmt")
    assert csi.driver(mgmt_csi(load_example("proxmox"))["spec"], "mgmt") == "proxmox-csi"


# --- secrets --------------------------------------------------------------------------------

def test_proxmox_secret(monkeypatch, tmp_path):
    monkeypatch.setenv("DCIAB_PVE_CSI_TOKEN", "csi-secret")
    site = load_example("proxmox")
    s = csi.secret(site, "infra", tmp_path, certificate="-----BEGIN CERTIFICATE-----\nX\n-----END CERTIFICATE-----\n")
    assert s["metadata"] == {"name": "proxmox-csi-plugin", "namespace": "csi-proxmox",
                             "labels": {"app.kubernetes.io/managed-by": "dciab"}}
    data = decoded(s)
    cfg = yaml.safe_load(data["config.yaml"])
    assert cfg["features"] == {"provider": "capmox"}
    [c] = cfg["clusters"]
    assert c == {"url": "https://pve01.dc3.example.net:8006/api2/json", "insecure": False,
                 "ca_file": "/etc/proxmox/ca.pem",
                 "token_id": "csi@pve!dciab", "token_secret": "csi-secret", "region": "dc3"}
    assert data["ca.pem"].startswith("-----BEGIN CERTIFICATE-----")
    assert "annotations" not in s["metadata"]
    assert "ca.pem" not in csi.secret(site, "infra", tmp_path, fetch=False)["data"]
    redacted = decoded(csi.secret(site, "infra", tmp_path, redact=True))
    assert "csi-secret" not in redacted["config.yaml"] and "<redacted>" in redacted["config.yaml"]
    assert "ca.pem" not in redacted


def test_proxmox_certificate_must_match_the_pin(monkeypatch):
    pem = ("-----BEGIN CERTIFICATE-----\n" + base64.b64encode(b"not-really-der").decode() +
           "\n-----END CERTIFICATE-----\n")
    monkeypatch.setattr(csi.ssl, "get_server_certificate", lambda addr, timeout: pem)
    good = ":".join(f"{b:02X}" for b in hashlib.sha256(b"not-really-der").digest())
    assert csi.proxmox_certificate("https://pve:8006", good) == pem
    with pytest.raises(csi.CSIError, match="not the pinned one"):
        csi.proxmox_certificate("https://pve:8006", "AA:" * 31 + "AA")


def test_vsphere_secret(tmp_path):
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "vsphere.pw").write_text("pw\n")
    site = load_example("vsphere")
    conf = decoded(csi.secret(site, "infra", tmp_path))["csi-vsphere.conf"]
    v = site["spec"]["platform"]["vsphere"]
    assert f'[VirtualCenter "{v["server"]}"]' in conf
    assert f'thumbprint = "{v["thumbprint"]}"' in conf and 'password = "pw"' in conf
    assert 'cluster-id = "dc1-infra"' in conf
    assert 'topology-categories = "k8s-region,k8s-zone"' in conf
    (tmp_path / "secrets" / "vsphere.pw").write_text('p"w\n')
    with pytest.raises(csi.CSIError, match="quote"):
        csi.secret(site, "infra", tmp_path)


def _bare_csi_site(tmp_path):
    """proxmox-bare with proxmox-csi for INFRA: no tlsFingerprint, so the pin comes from the
    API host's install record."""
    doc = load_example("proxmox-bare")
    doc["spec"]["storage"]["block"] = {"provider": "proxmox-csi", "proxmoxCSI": {
        "storage": "local-lvm", "shared": False,
        "credentials": {"tokenID": "csi@pve!dciab", "tokenSecret": {"env": "DCIAB_PVE_CSI_TOKEN"}}}}
    cfg = tmp_path / "site" / "dciab.yaml"
    cfg.parent.mkdir()
    cfg.write_text(yaml.safe_dump(doc))
    return cfg


def _installed(state, pin):
    (state / "installs").mkdir(parents=True)
    (state / "installs" / "pve01.json").write_text(
        f'{{"outcome": "installed", "iso": "x", "post": "done", "api_fingerprint": "{pin}"}}')


def test_secret_reads_the_pin_from_the_given_state(tmp_path, monkeypatch, capsys):
    # #283: the install record is read from --state, not only from the config's default folder.
    monkeypatch.setenv("DCIAB_PVE_CSI_TOKEN", "csi-secret")
    cfg = _bare_csi_site(tmp_path)
    pin = ":".join(["AB"] * 32)
    _installed(tmp_path / "elsewhere", pin)
    seen = []
    monkeypatch.setattr(csi, "proxmox_certificate", lambda url, fp: seen.append(fp) or "PEM\n")
    assert csi.main(["secret", str(cfg), "infra", "--state", str(tmp_path / "elsewhere")]) == 0
    assert seen == [pin]
    assert decoded(yaml.safe_load(capsys.readouterr().out))["ca.pem"] == "PEM\n"
    # Without --state: the config's default folder, which has no record.
    assert csi.main(["secret", str(cfg), "infra"]) == 1
    assert "no install record pins" in capsys.readouterr().err
    # The default folder still works without --state.
    _installed(cfg.parent / ".dciab" / "state", ":".join(["CD"] * 32))
    assert csi.main(["secret", str(cfg), "infra"]) == 0 and seen[-1] == ":".join(["CD"] * 32)


def test_api_fingerprint_takes_a_state(tmp_path):
    cfg = _bare_csi_site(tmp_path)
    spec = yaml.safe_load(cfg.read_text())["spec"]
    _installed(tmp_path / "s", "11:22")
    assert csi.api_fingerprint(spec, cfg.parent, tmp_path / "s") == "11:22"
    with pytest.raises(csi.CSIError, match="no install record"):
        csi.api_fingerprint(spec, cfg.parent)


@pytest.mark.parametrize("extra", [["--state"], ["--state", ""], ["--bogus"], ["--template", "--template"],
                                   ["--state", "a", "--state", "b"], ["--state", "--template"]])
def test_secret_options_that_dont_parse(tmp_path, capsys, extra):
    cfg = _bare_csi_site(tmp_path)
    assert csi.main(["secret", str(cfg), "infra"] + extra) == 2


def test_secret_template_with_state(tmp_path, capsys):
    cfg = _bare_csi_site(tmp_path)
    assert csi.main(["secret", str(cfg), "infra", "--state", str(tmp_path / "none"), "--template"]) == 0
    assert "ca.pem" not in yaml.safe_load(capsys.readouterr().out)["data"]


# --- install.sh and dciab mgmt ------------------------------------------------------------

@needs_manifests
def test_install_template_needs_no_cluster_and_shows_no_secret(tmp_path):
    env = {**os.environ, "DCIAB_PVE_CSI_TOKEN": "csi-SECRET"}
    r = subprocess.run([str(INSTALL), str(ROOT / "examples" / "proxmox.yaml"), "infra", "--template"],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    # vSphere: the password file isn't there, and --template doesn't read it.
    v = subprocess.run([str(INSTALL), str(ROOT / "examples" / "vsphere.yaml"), "infra", "--template"],
                       capture_output=True, text=True)
    assert v.returncode == 0, v.stderr
    assert by_kind([d for d in yaml.safe_load_all(v.stdout) if d], "CSIDriver")
    docs = [d for d in yaml.safe_load_all(r.stdout) if d]
    assert by_kind(docs, "CSIDriver") and by_kind(docs, "Secret")
    assert "csi-SECRET" not in r.stdout and base64.b64encode(b"csi-SECRET").decode() not in r.stdout


def test_install_usage():
    assert subprocess.run([str(INSTALL)], capture_output=True).returncode == 2
    r = subprocess.run([str(INSTALL), str(ROOT / "examples" / "metal3-cluster.yaml"), "infra", "--template"],
                       capture_output=True, text=True)
    assert r.returncode == 1 and "not an array CSI driver" in r.stderr
    r = subprocess.run([str(INSTALL), str(ROOT / "examples" / "proxmox.yaml"), "mgmt", "--template"],
                       capture_output=True, text=True)
    assert r.returncode == 1 and "overrides.mgmt" in r.stderr


def test_install_applies_secrets_server_side():
    text = INSTALL.read_text()
    applies = [ln.strip() for ln in text.splitlines() if "kubectl apply" in ln]
    assert applies and all("--server-side" in a for a in applies)
    assert "lib/steps/storage-classes.sh" in text


def test_block_storage_installs_array_drivers():
    text = (ROOT / "lib" / "steps" / "block-storage.sh").read_text()
    assert "vsphere-csi|proxmox-csi)" in text and 'addons/csi/install.sh" "$config" "$cluster" "$kubeconfig"' in text


def test_state_reaches_the_secret_from_dciab_mgmt():
    # #283: dciab mgmt's state folder goes through block-storage.sh and install.sh to csi.py secret.
    mgmt = (ROOT / "lib" / "steps" / "mgmt.sh").read_text()
    assert 'lib/steps/block-storage.sh" "$config" mgmt "$mgmt_kubeconfig" --state "$state"' in mgmt
    block = (ROOT / "lib" / "steps" / "block-storage.sh").read_text()
    assert 'addons/csi/install.sh" "$config" "$cluster" "$kubeconfig" "${state_args[@]}"' in block
    install = INSTALL.read_text()
    assert 'csi.py" secret "$config" "$cluster" "${state_args[@]}"' in install


BLOCK_SH = ROOT / "lib" / "steps" / "block-storage.sh"


def _stub_bin(tmp_path, log):
    """A kubectl that logs and succeeds, and a python3 that logs `csi.py secret`'s arguments
    and prints a stand-in Secret (no Proxmox VE API to fetch the certificate from), running
    the real python3 for everything else."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "kubectl").write_text(f'#!/bin/sh\necho "kubectl $*" >> {log}\n'
                                     'case "$*" in *"-f -"*) cat > /dev/null ;; esac\nexit 0\n')
    real = shutil.which("python3")
    (bin_dir / "python3").write_text(
        "#!/bin/sh\n"
        'case "$1 $2" in\n'
        f'  *csi.py\\ secret) echo "csi.py $*" >> {log}; echo "kind: Secret"; exit 0 ;;\n'
        "esac\n"
        f'exec {real} "$@"\n')
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    return {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}


def test_block_storage_runs_with_state(tmp_path):
    # #283: the five-argument form dciab mgmt uses runs (MGMT without overrides.mgmt: nothing to install).
    log = tmp_path / "calls.log"
    env = _stub_bin(tmp_path, log)
    kc = tmp_path / "kc"
    kc.write_text("x")
    r = subprocess.run([str(BLOCK_SH), str(ROOT / "examples" / "proxmox.yaml"), "mgmt", str(kc),
                        "--state", str(tmp_path / "state")], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    assert "block storage: none" in r.stdout


@needs_manifests
def test_block_storage_passes_state_to_the_csi_secret(tmp_path):
    # #283: --state goes from block-storage.sh through install.sh to csi.py secret.
    doc = mgmt_csi(yaml.safe_load((ROOT / "examples" / "proxmox.yaml").read_text()))
    cfg = tmp_path / "dciab.yaml"
    cfg.write_text(yaml.safe_dump(doc))
    payload = tmp_path / "payload"
    payload.mkdir()
    (payload / "providers").symlink_to(CRDS)
    log = tmp_path / "calls.log"
    env = {**_stub_bin(tmp_path, log), "DCIAB_PAYLOAD": str(payload)}
    kc = tmp_path / "kc"
    kc.write_text("x")
    state = tmp_path / "state"
    r = subprocess.run([str(BLOCK_SH), str(cfg), "mgmt", str(kc), "--state", str(state)],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "block storage: proxmox-csi" in r.stdout
    secret = [c for c in log.read_text().splitlines() if c.startswith("csi.py")]
    assert secret and secret[0].endswith(f"secret {cfg} mgmt --state {state}"), secret


def test_install_template_takes_no_state(tmp_path):
    r = subprocess.run([str(INSTALL), str(ROOT / "examples" / "proxmox.yaml"), "infra", "--template",
                        "--state", str(tmp_path)], capture_output=True, text=True)
    assert r.returncode == 2 and "--state DIR" in r.stderr and "--template" in r.stderr


def test_install_and_block_storage_usage_with_state():
    for script in (INSTALL, ROOT / "lib" / "steps" / "block-storage.sh"):
        for args in (["c", "x", "kc", "--state"], ["c", "x", "kc", "--other", "s"], ["c", "x", "kc", "--state", ""]):
            r = subprocess.run([str(script)] + args, capture_output=True, text=True)
            assert r.returncode == 2 and "--state DIR" in r.stderr, (script, args, r.stderr)


# --- validate ------------------------------------------------------------------------------

def test_array_examples_validate_without_storage_warnings(site):
    for name in ("vsphere", "proxmox"):
        _, report = site.validate(load_example(name))
        assert errors(report) == []
        assert not [w for w in warnings(report) if w["path"].startswith("spec.storage")]


def test_proxmox_csi_on_local_storage_needs_a_zone_on_the_nodes_that_hold_volumes(site):
    doc = load_example("proxmox")
    doc["spec"]["storage"]["block"]["proxmoxCSI"].update(storage="local-lvm", shared=False)
    _, report = site.validate(copy.deepcopy(doc))   # MGMT holds no volumes: no zone needed
    assert not errors(report, "spec.clusters.mgmt.workerPools")
    doc = mgmt_csi(load_example("proxmox"))
    assert doc["spec"]["clusters"]["mgmt"]["workerPools"] == []
    _, report = site.validate(doc)   # ceph-vm is shared: the plugin needs no zone
    assert not errors(report, "spec.clusters.mgmt.workerPools")
    doc["spec"]["storage"]["block"]["overrides"]["mgmt"]["proxmoxCSI"].update(storage="local-lvm", shared=False)
    _, report = site.validate(doc)
    assert "ADR 0010" in errors(report, "spec.clusters.mgmt.workerPools")[0]["fix"]
    doc["spec"]["clusters"]["mgmt"]["failureDomains"] = ["pve01"]
    _, report = site.validate(doc)
    assert not errors(report, "spec.clusters.mgmt.workerPools")


def test_proxmox_csi_shared_is_explicit_not_guessed_from_the_name(site):
    doc = mgmt_csi(load_example("proxmox"))
    csi = doc["spec"]["storage"]["block"]["overrides"]["mgmt"]["proxmoxCSI"]
    csi.update(storage="local-ceph", shared=True)   # a shared storage whose name starts with local
    _, report = site.validate(doc)
    assert not errors(report, "spec.clusters.mgmt.workerPools")
    csi.update(storage="nvme0", shared=False)       # a node-local ZFS pool with any other name
    _, report = site.validate(doc)
    assert errors(report, "spec.clusters.mgmt.workerPools")
    del csi["shared"]
    _, report = site.validate(doc)
    assert errors(report, "spec.storage.block.overrides.mgmt.proxmoxCSI.shared")[0]["found"] == "missing"


def test_proxmox_csi_on_local_storage_says_volumes_stay_on_their_node(site):
    doc = load_example("proxmox-bare")
    doc["spec"]["storage"]["block"] = {"provider": "proxmox-csi", "proxmoxCSI": {
        "storage": "local-lvm", "shared": False, "credentials": {"tokenID": "csi@pve!dciab", "tokenSecret": {"env": "DCIAB_PVE_CSI_TOKEN"}}}}
    _, report = site.validate(doc)
    assert any("stay on the PVE node" in n for n in report["notes"])
