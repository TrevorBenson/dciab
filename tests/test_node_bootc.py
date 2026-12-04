"""images/node-bootc/build.sh: the plan it prints for each variant and version."""

import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "images" / "node-bootc" / "build.sh"
LOCK = yaml.safe_load((ROOT / "bundle.lock").read_text())


def plan(*args):
    return subprocess.run(["bash", str(BUILD), "--print", *args], capture_output=True, text=True)


def test_default_is_the_bundle_version_for_vms():
    out = plan().stdout
    v = LOCK["kubernetes"]["version"]
    assert f"kubernetes {v}" in out and "variant vm" in out
    assert f"-t localhost/dciab-node:{v} " in out
    assert "VARIANT=vm" in out


def test_metal_variant_gets_its_own_tag():
    out = plan("--variant", "metal").stdout
    assert f"localhost/dciab-node:{LOCK['kubernetes']['version']}-metal" in out
    assert "VARIANT=metal" in out
    assert plan("--variant", "arm").returncode == 2


def test_upgrade_from_is_one_minor_below_with_its_own_cri_o():
    start = LOCK["kubernetes"]["upgradeFrom"]
    out = plan("--upgrade-from").stdout
    minor = ".".join(start.split(".")[:2])
    assert f"kubernetes {start} (series {minor}), cri-o {minor}" in out
    assert f"KUBERNETES_VERSION={start[1:]}" in out


def test_lock_versions_line_up():
    v = LOCK["kubernetes"]["version"]
    assert LOCK["nodeImages"]["bootc"]["crioSeries"] == ".".join(v.split(".")[:2])
    a = [int(x) for x in re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", LOCK["kubernetes"]["upgradeFrom"]).groups()]
    b = [int(x) for x in re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", v).groups()]
    assert (a[0], a[1] + 1) == (b[0], b[1])


@pytest.mark.parametrize("unit", ["qemu-guest-agent", "vmtoolsd"])
def test_both_guest_agents_enabled(unit):
    text = (ROOT / "images" / "node-bootc" / "Containerfile").read_text()
    enable = next(line for line in text.splitlines() if line.startswith("RUN systemctl enable"))
    assert unit in enable.split()


# Lab run 46169994618 (#292): Proxmox VE's cloud-init data asked for `package_upgrade`, cloud-init
# ran `dnf -y upgrade`, dnf refused on the read-only bootc /usr, and cloud-init ended in
# "status: error", which CAPMOX reads as a node that never finished.
NO_PKG = ROOT / "images" / "node-bootc" / "no-package-module.py"
RHEL_FINAL = """\
cloud_final_modules:
 - package_update_upgrade_install
 - write_files_deferred
 - puppet
 - [scripts_user, always]
 - ssh_authkey_fingerprints
 - final_message
 - power_state_change
"""


def run_no_pkg(tmp_path, cfg):
    src, dst = tmp_path / "cloud.cfg", tmp_path / "91.cfg"
    src.write_text(cfg)
    r = subprocess.run(["python3", str(NO_PKG), str(src), str(dst)], capture_output=True, text=True)
    return r, dst


def test_the_package_module_comes_out_of_the_final_modules_and_nothing_else(tmp_path):
    r, dst = run_no_pkg(tmp_path, RHEL_FINAL)
    assert r.returncode == 0, r.stderr
    final = yaml.safe_load(dst.read_text())["cloud_final_modules"]
    assert final == ["write_files_deferred", "puppet", ["scripts_user", "always"],
                     "ssh_authkey_fingerprints", "final_message", "power_state_change"]
    assert "package_update_upgrade_install" not in dst.read_text()          # not even in the header
    r, dst = run_no_pkg(tmp_path, RHEL_FINAL.replace(" - package_update_upgrade_install",
                                                     " - [package_update_upgrade_install, once-per-instance]"))
    assert r.returncode == 0 and "package_update_upgrade_install" not in dst.read_text()


def test_the_builds_guard_passes_on_what_the_script_writes_and_fails_otherwise(tmp_path):
    # PR #297 review: the build's guard grepped the drop-in, whose header named the module.
    r, dst = run_no_pkg(tmp_path, RHEL_FINAL)
    guard = ["python3", str(NO_PKG), "--check", str(dst)]
    assert r.returncode == 0 and subprocess.run(guard, capture_output=True).returncode == 0
    dst.write_text(RHEL_FINAL)
    assert subprocess.run(guard, capture_output=True, text=True).returncode != 0
    dst.write_text("# nothing\n")
    assert subprocess.run(guard, capture_output=True, text=True).returncode != 0


@pytest.mark.parametrize("cfg", ["cloud_final_modules:\n - final_message\n", "datasource_list: [NoCloud]\n", ""])
def test_the_build_fails_when_the_package_layout_changed(tmp_path, cfg):
    r, dst = run_no_pkg(tmp_path, cfg)
    assert r.returncode != 0 and "no-package-module" in r.stderr and not dst.exists()


def test_the_image_runs_it_and_the_boot_test_asks_for_an_upgrade():
    cf = (ROOT / "images" / "node-bootc" / "Containerfile").read_text()
    assert "COPY no-package-module.py /tmp/no-package-module.py" in cf
    assert "RUN python3 /tmp/no-package-module.py" in cf
    assert "python3 /tmp/no-package-module.py --check /etc/cloud/cloud.cfg.d/91-dciab-no-package-module.cfg" in cf
    assert "grep -q package_update_upgrade_install" not in cf
    assert cf.index("RUN python3 /tmp/no-package-module.py") > cf.index("COPY rootfs/ /")   # after 90-dciab.cfg
    boot = (ROOT / "hack" / "e2e" / "boot-node-image.sh").read_text()
    assert "package_upgrade: true" in boot                     # as Proxmox VE's data does by default


@pytest.mark.parametrize("args", [
    ["--check"],                        # no path
    ["--check", "a.cfg", "b.cfg"],      # extra arguments
    ["--bogus"],
    ["a.cfg", "b.cfg", "c.cfg"],
])
def test_a_malformed_command_line_gets_a_usage_message_not_a_traceback(args):
    # #298 (nit from #297's verification).
    r = subprocess.run(["python3", str(NO_PKG), *args], capture_output=True, text=True)
    assert r.returncode != 0 and r.stderr.startswith("usage: no-package-module.py") and "Traceback" not in r.stderr


@pytest.mark.parametrize("content", ["- just\n- a list\n", "a string\n", "key: [unclosed\n"])
@pytest.mark.parametrize("mode", ["write", "check"])
def test_a_file_that_isnt_a_mapping_gets_a_message_not_a_traceback(tmp_path, content, mode):
    cfg = tmp_path / "f.cfg"
    cfg.write_text(content)
    args = [str(cfg), str(tmp_path / "out.cfg")] if mode == "write" else ["--check", str(cfg)]
    r = subprocess.run(["python3", str(NO_PKG), *args], capture_output=True, text=True)
    assert r.returncode != 0 and "Traceback" not in r.stderr, r.stderr
    assert r.stderr.startswith(f"no-package-module: {cfg}") and len(r.stderr.strip().splitlines()) == 1, r.stderr
    assert not (tmp_path / "out.cfg").exists()


def test_a_missing_or_unwritable_file_gets_a_message_not_a_traceback(tmp_path):
    for args in ([str(tmp_path / "none.cfg"), str(tmp_path / "out.cfg")], ["--check", str(tmp_path / "none.cfg")]):
        r = subprocess.run(["python3", str(NO_PKG), *args], capture_output=True, text=True)
        assert r.returncode != 0 and "can't read" in r.stderr and "Traceback" not in r.stderr
    src = tmp_path / "cloud.cfg"
    src.write_text(RHEL_FINAL)
    r = subprocess.run(["python3", str(NO_PKG), str(src), str(tmp_path / "no-dir" / "out.cfg")], capture_output=True, text=True)
    assert r.returncode != 0 and "can't write" in r.stderr and "Traceback" not in r.stderr


def _packages():
    """The packages the recipe's one `dnf -y install` step installs: shared by both variants, vm and metal (metal adds drivers in a later step)."""
    text = (ROOT / "images" / "node-bootc" / "Containerfile").read_text()
    step = re.search(r"^RUN dnf -y install \\\n(.*?)^ && dnf clean all", text, re.S | re.M)
    assert step, "the Containerfile's package install step changed shape"
    return set(re.sub(r'"([a-z]+)-\$\{KUBERNETES_VERSION\}"', r"\1", step[1]).replace("\\", " ").split())


@pytest.mark.parametrize("package", [
    "cri-o", "kubelet", "kubeadm", "kubectl", "cloud-init", "qemu-guest-agent", "open-vm-tools",
    "iscsi-initiator-utils", "nfs-utils", "cloud-utils-growpart", "xfsprogs",
    # #266: `ostree admin finalize-staged` rebuilds the SELinux policy under /usr/bin/bwrap at
    # shutdown; without it a staged bootc upgrade is dropped and the node boots its old image.
    "bubblewrap",
])
def test_the_recipe_installs_what_nodes_need(package):
    assert package in _packages()


def test_the_boot_test_checks_bwrap_for_staged_updates():
    boot = (ROOT / "hack" / "e2e" / "boot-node-image.sh").read_text()
    assert "command -v bwrap" in boot and "test -x /usr/bin/bwrap" in boot
    assert "sudo bwrap --ro-bind / / --dev /dev --proc /proc true" in boot
    assert "ostree-finalize-staged.service" in boot
    # Before the final "all checks passed".
    assert boot.index("command -v bwrap") < boot.index("all checks passed")
