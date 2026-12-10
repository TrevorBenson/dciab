"""Every OS tool dciab runs is in the bootstrap appliance's image, or allowed off it with a reason.

The tools are found, not listed by hand: each literal command name in lib/**/*.py's
subprocess calls (`run([...])`, `check_output([...])`, `runner([...])`, `cmd = [...]` and the
like, `_run("...")`) and `shutil.which("...")`, and in lib/steps/*.sh's `for tool in` preflights
and `command -v` tests. Each comes from the Containerfile's dnf list (PACKAGE says which package),
the base image (BASE), images/bootstrap-bootc/build/bin (build.sh: kind, kubectl, helm), the
archive payload's bin/ (build/archive.py binary_list, which seed and mgmt put first in PATH), or
is in OFF_APPLIANCE with the reason it never runs there. The first lab install found openssl
missing only when `dciab seed` refused to start; this keeps that from coming back.

The other way round, every package the Containerfile installs is either a found tool's or in
OTHER_PACKAGES with its reason, so the list doesn't grow things nothing explains.
"""
import re
from collections import defaultdict

from conftest import ROOT

CONTAINERFILE = ROOT / "images/bootstrap-bootc/Containerfile"
BUILD_SH = ROOT / "images/bootstrap-bootc/build.sh"

# The package each OS tool comes from on Rocky Linux 10.
PACKAGE = {
    "podman": "podman",
    "openssl": "openssl",
    "python3": "python3",
    "ip": "iproute",
    "ss": "iproute",
    "nmcli": "NetworkManager",
    "nm-online": "NetworkManager",
    "firewall-cmd": "firewalld",
    "firewall-offline-cmd": "firewalld",
    "semanage": "policycoreutils-python-utils",
    # policycoreutils (restorecon, selinuxenabled) is a dependency of policycoreutils-python-utils.
    "restorecon": "policycoreutils-python-utils",
    "selinuxenabled": "policycoreutils-python-utils",
    "visudo": "sudo",
    "mount.nfs": "nfs-utils",
    # dciab validate --live's unused-address probe (arping -D, else ping), run on the appliance.
    "arping": "iputils",
    "ping": "iputils",
    # The lab's no-denials checks read SELinux denials with it (hack/lab/appliance.sh).
    "ausearch": "audit",
}
# In every Rocky bootc base image, which systemd and its login stack need.
BASE = {
    "systemctl": "systemd",
    "flock": "util-linux", "lsblk": "util-linux", "mount": "util-linux", "umount": "util-linux",
    "chown": "coreutils",
    "useradd": "shadow-utils", "usermod": "shadow-utils",
}
# Never run on the appliance.
OFF_APPLIANCE = {
    "etcdutl": "dciab_backup's runner restores etcd snapshots in the backup image (images/backup), "
               "not on the appliance",
}
# Tools no dciab step runs by name, but checked here anyway.
EXTRA_TOOLS = {"ausearch": "the lab's no-avc-denials checks (hack/lab/appliance.sh)",
               "mount.nfs": "dciab mgmt's `mount -t nfs` of an NFS site backup target"}
# Installed without a tool above needing them, each for a reason.
OTHER_PACKAGES = {
    "skopeo": "inspecting and copying images on a host with no other tools (README)",
    "openssh-server": "the only way in: the appliance has no console login",
    "python3-pyyaml": "dciab's Python reads dciab.yaml and bundle.lock with it",
    "python3-jsonschema": "dciab validate checks the site config against schema/",
    "exfatprogs": "the stick's exFAT data partition (fsck, labels)",
    "xorriso": "unpacking and preparing installer ISOs by hand",
    "git": "operator's tool on the appliance",
    "jq": "operator's tool for dciab's --output json and podman's JSON",
    "tar": "operator's tool: unpacking an archive or the payload by hand",
    "gzip": "with tar",
    "curl": "operator's tool: checking the Day 0 services' HTTP",
    "ca-certificates": "TLS trust for anything that fetches",
    "bind-utils": "operator's tool: dig against the Day 0 DNS service IPs",
}

CALLS = re.compile(r"\b(?:run|run_cmd|check_output|check_call|Popen|runner|query|present|call)"
                   r"\(\s*\[\s*\"([A-Za-z][\w.+-]*)\"")
ASSIGNED = re.compile(r"\b(?:cmd|args|argv)\s*(?::[^=\n]+)?(?<![+\-*/])=\s*\[\s*\"([A-Za-z][\w.+-]*)\"")
VARARGS = re.compile(r"\b_run\(\s*\"([A-Za-z][\w.+-]*)\"")
WHICH = re.compile(r"\bwhich\(\s*\"([A-Za-z][\w.+-]*)\"")


def lib_tools() -> dict:
    """tool -> the files that run it."""
    found = defaultdict(set)
    for f in sorted((ROOT / "lib").rglob("*.py")):
        if "__pycache__" in f.parts:
            continue
        text = f.read_text()
        for pattern in (CALLS, ASSIGNED, VARARGS, WHICH):
            for m in pattern.finditer(text):
                found[m.group(1)].add(f.relative_to(ROOT).as_posix())
    for f in sorted((ROOT / "lib/steps").glob("*.sh")):
        text = f.read_text()
        for m in re.finditer(r"for tool in ([^;]+); do", text):
            for tool in m.group(1).split():
                found[tool].add(f.relative_to(ROOT).as_posix())
        for m in re.finditer(r"command -v ([A-Za-z][\w.+-]*)", text):
            found[m.group(1)].add(f.relative_to(ROOT).as_posix())
    return found


def dnf_packages() -> set:
    m = re.search(r"dnf -y install(.*?)&&", CONTAINERFILE.read_text(), re.S)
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


def test_the_scan_finds_what_it_must():
    """A scan that silently found nothing would pass anything: these are known to be run."""
    found = lib_tools()
    for tool in ("openssl", "podman", "nmcli", "semanage", "restorecon", "firewall-cmd",
                 "firewall-offline-cmd", "etcdutl", "ip", "ss", "flock", "kind", "oras", "age",
                 "clusterctl", "arping", "ping", "lsblk"):
        assert tool in found, tool
    assert {"kind", "kubectl", "helm"} <= build_bin()
    assert {"oras", "age", "clusterctl"} <= payload_bin()


def test_every_tool_dciab_runs_is_in_the_image():
    packages, bins = dnf_packages(), build_bin() | payload_bin()
    found = lib_tools()
    for tool, why in EXTRA_TOOLS.items():
        found[tool].add(why)
    missing = []
    for tool in sorted(found):
        if tool in bins or tool in BASE or tool in OFF_APPLIANCE:
            continue
        where = ", ".join(sorted(found[tool]))
        pkg = PACKAGE.get(tool)
        if pkg is None:
            missing.append(f"{tool} ({where}): say where it comes from (PACKAGE, BASE or OFF_APPLIANCE in this test)")
        elif pkg not in packages:
            missing.append(f"{tool} ({where}): package {pkg} isn't in images/bootstrap-bootc/Containerfile")
    assert not missing, "\n".join(missing)


def test_every_installed_package_is_explained():
    found = set(lib_tools()) | set(EXTRA_TOOLS)
    needed = {PACKAGE[t] for t in found if t in PACKAGE}
    unexplained = sorted(dnf_packages() - needed - set(OTHER_PACKAGES))
    assert not unexplained, f"installed for no reason this test knows: {unexplained} (add to OTHER_PACKAGES)"


def test_the_allowlists_are_not_stale():
    found = set(lib_tools())
    assert not set(OFF_APPLIANCE) - found, "OFF_APPLIANCE names a tool nothing runs any more"
    assert not set(OTHER_PACKAGES) - dnf_packages(), "OTHER_PACKAGES names a package the image doesn't install"


def test_auditd_is_enabled_so_denials_are_recorded():
    """ausearch reads auditd's log: without auditd it finds no denials, whatever happened."""
    enable = re.search(r"systemctl enable ([^&\n]+)", CONTAINERFILE.read_text())
    assert enable and "auditd" in enable.group(1).split()
