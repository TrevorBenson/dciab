"""Every OS tool the bootstrap appliance's dciab steps need is in its image.

The appliance (images/bootstrap-bootc) runs dciab media, services, hypervisors, seed and mgmt.
Each tool those steps look for comes from one of three places: the Containerfile's dnf list,
images/bootstrap-bootc/build/bin (build.sh: kind, kubectl, helm), or the archive payload's bin/
(build/archive.py binary_list), which seed and mgmt put first in PATH. The first lab install
found openssl missing only when `dciab seed` refused to start; this keeps that from coming back.
"""
import re

from conftest import ROOT

CONTAINERFILE = ROOT / "images/bootstrap-bootc/Containerfile"
BUILD_SH = ROOT / "images/bootstrap-bootc/build.sh"

# The package each OS tool comes from on Rocky Linux 10.
PACKAGE = {
    "podman": "podman",
    "skopeo": "skopeo",
    "openssl": "openssl",
    "python3": "python3",
    "ip": "iproute",
    "ss": "iproute",
    "nmcli": "NetworkManager",
    "firewall-cmd": "firewalld",
    "semanage": "policycoreutils-python-utils",
    # policycoreutils (restorecon, selinuxenabled) is a dependency of policycoreutils-python-utils.
    "restorecon": "policycoreutils-python-utils",
    "selinuxenabled": "policycoreutils-python-utils",
    "mount.nfs": "nfs-utils",
    "xorriso": "xorriso",
    "curl": "curl",
    # The lab's no-denials checks read SELinux denials with it (hack/lab/appliance.sh).
    "ausearch": "audit",
}
# In every Rocky bootc base image: systemd itself needs util-linux.
BASE = {"flock": "util-linux", "mount": "util-linux"}

# Tools the Python steps run by name, beside the preflight lists parsed below.
PYTHON_STEPS = {
    "dciab media (storage move)": ["podman", "semanage", "restorecon", "selinuxenabled"],
    "dciab services (lifecycle)": ["ip", "ss", "firewall-cmd", "podman"],
    "dciab hypervisors": ["podman", "age"],
    "dciab-bootstrap-setup": ["nmcli"],
    "dciab validate": ["openssl", "ip"],
    "dciab mgmt (NFS backup target)": ["mount", "mount.nfs"],
    "lab checks": ["ausearch"],
}


def dnf_packages() -> set:
    text = CONTAINERFILE.read_text()
    m = re.search(r"dnf -y install(.*?)&&", text, re.S)
    assert m, "no dnf -y install in the Containerfile"
    return {w for w in m.group(1).replace("\\", " ").split() if not w.startswith("-")}


def build_bin() -> set:
    """What build.sh puts in build/bin (COPY'd to /usr/bin)."""
    return set(re.findall(r'"\$BUILD/bin/([\w.-]+)"', BUILD_SH.read_text()))


def payload_bin() -> set:
    import sys
    sys.path.insert(0, str(ROOT / "build"))
    import archive
    import yaml
    lock = yaml.safe_load((ROOT / "bundle.lock").read_text())
    return {name for name, *_ in archive.binary_list(lock)}


def preflight_tools(script: str) -> set:
    """The `for tool in ...; do command -v` lists of a lib/steps shell step."""
    text = (ROOT / "lib/steps" / script).read_text()
    found = set()
    for m in re.finditer(r"for tool in ([^;]+); do\n\s*command -v", text):
        found |= set(m.group(1).split())
    assert found, f"{script}: no preflight tool list found"
    return found


def required() -> dict:
    from dciab_seed.cli import TOOLS
    need = {"dciab seed": set(TOOLS),
            "dciab services": preflight_tools("services.sh"),
            "dciab mgmt": preflight_tools("mgmt.sh")}
    need.update({k: set(v) for k, v in PYTHON_STEPS.items()})
    return need


def test_build_and_payload_bins_are_found():
    assert {"kind", "kubectl", "helm"} <= build_bin()
    assert {"oras", "age", "clusterctl"} <= payload_bin()


def test_every_tool_the_appliances_steps_need_is_installed():
    packages, bins = dnf_packages(), build_bin() | payload_bin()
    missing = []
    for step, tools in sorted(required().items()):
        for tool in sorted(tools):
            if tool in bins or tool in BASE:
                continue
            pkg = PACKAGE.get(tool)
            if pkg is None:
                missing.append(f"{step}: {tool} (add its package to PACKAGE in this test, and to the Containerfile)")
            elif pkg not in packages:
                missing.append(f"{step}: {tool} (package {pkg}, not in images/bootstrap-bootc/Containerfile)")
    assert not missing, "\n".join(missing)


def test_auditd_is_enabled_so_denials_are_recorded():
    """ausearch reads auditd's log: without auditd it finds no denials, whatever happened."""
    enable = re.search(r"systemctl enable ([^&\n]+)", CONTAINERFILE.read_text())
    assert enable and "auditd" in enable.group(1).split()
