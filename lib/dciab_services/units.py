"""Units that bring the Day 0 services back after the bootstrap host reboots (#81).

- dciab-services-addresses.service (systemd): adds network.dnsServiceIPs to the bootstrap
  interface at boot. `ip addr replace`, so it is harmless when they are there already. On the
  bootstrap appliance it runs after dciab-bootstrap-setup.service, whose network setup would
  otherwise drop them (all three units are ordered after it; elsewhere that unit isn't there).
- dciab-services.kube (Quadlet): the services pod from <state>/services/pod.yaml, after the
  addresses and once the state folder, the ISO folders and container storage are mounted.
  Quadlet turns it into dciab-services.service. Each start adds the DNS service IPs again
  (ExecStartPre, `ip addr replace`), so a restart restores them after NetworkManager reapplies
  the interface and drops them.
- dciab-ipam.kube (Quadlet, only with Day 0 NetBox): the IPAM pod from <state>/services/ipam/pod.yaml
  (NetBox, its worker, PostgreSQL and Valkey), once the state folder and container storage are
  mounted. It binds spec.bootstrap.address, which the host's own network brings up; until then
  NetBox exits and the pod's restart policy starts it again.

Both are written together, with the rendered files, in the pod step (dciab_services.cli
apply), so the units and pod.yaml always describe the same config: a run stopped earlier
(--until, a failure) leaves the previous config's units, files and addresses, which still
match each other after a reboot. When the addresses change, the units are first written with
the old and the new addresses, then the files move, then the units drop the old ones: a crash
at any point leaves units that bring up every address the live pod.yaml binds.

The pod's unit only Wants= the addresses unit (it adds the addresses itself before each start),
and both retry without a start limit, so an interface that appears late is picked up: every 5 s,
slowing to every 5 minutes where systemd (254 or later) has RestartSteps=, so a lasting failure
doesn't fill the journal.

The units only bring up addresses the record says dciab services added (address lines in
<state>/services/created): a DNS service IP that is the operator's address (any prefix) is never
asserted by them, so starting a unit can't change an address teardown doesn't know about.

One state folder owns the units: dciab services refuses to write them over a dciab-services.kube
that runs from another state folder (installed_conf), since that folder's --down would then stop
and remove this one's pod.

Firewall ports are made permanent by the firewall step itself (firewalld keeps them). Each unit
file is listed in <state>/services/created (lifecycle) before it is written, so --down removes it.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, List

from . import lifecycle

SYSTEMD_DIR = Path(os.environ.get("DCIAB_SYSTEMD_DIR", "/etc/systemd/system"))
QUADLET_DIR = Path(os.environ.get("DCIAB_QUADLET_DIR", "/etc/containers/systemd"))
ADDRESSES = "dciab-services-addresses.service"
KUBE = "dciab-services.kube"
SERVICE = "dciab-services.service"   # what Quadlet generates from KUBE
IPAM_KUBE = "dciab-ipam.kube"
IPAM_SERVICE = "dciab-ipam.service"

# The bootstrap appliance's own network setup (images/bootstrap-bootc). When it changes the
# node-network connection, NetworkManager activates it afresh and drops every address it didn't
# configure, so the DNS service IPs go on after it, not before (#81). On a host the operator
# provides there is no such unit, and systemd ignores ordering against a unit that isn't there.
HOST_SETUP = "dciab-bootstrap-setup.service"

HEAD = "# Written by dciab services. Removed by dciab services --down. Changes are overwritten.\n"


QUADLET_BINARIES = ("/usr/libexec/podman/quadlet", "/usr/lib/podman/quadlet")


def persistent() -> bool:
    """systemd runs this host and Podman's Quadlet generator is installed: units can bring
    the Day 0 services and the seed registry back after a reboot."""
    import shutil
    return (os.path.isdir("/run/systemd/system") and shutil.which("systemctl") is not None
            and any(os.access(b, os.X_OK) for b in QUADLET_BINARIES))


BACKOFF_SINCE = 254   # systemd version that has RestartSteps= and RestartMaxDelaySec=
BACKOFF = "RestartSteps=10\nRestartMaxDelaySec=5min\n"


def systemd_version() -> int:
    """The running systemd's version (systemctl --version), 0 when it can't be told."""
    import re
    import subprocess
    try:
        out = subprocess.run(["systemctl", "--version"], capture_output=True, text=True).stdout
    except OSError:
        return 0
    m = re.match(r"systemd (\d+)", out)
    return int(m.group(1)) if m else 0


def _pairs(nic: str, prefix: int, service_ips: List[str], extra=()) -> List[tuple]:
    """(ip/prefix, NIC) for each address to bring up. extra entries are ip/prefix strings (on
    nic) or (ip/prefix, NIC) pairs, so the previous config's addresses stay on their own NIC
    while the pod moves (the bootstrap interface may have changed too)."""
    out = [(f"{ip}/{prefix}", nic) for ip in service_ips]
    out += [tuple(e) if isinstance(e, (tuple, list)) else (e, nic) for e in extra]
    return list(dict.fromkeys(out))


def addresses_unit(nic: str, prefix: int, service_ips: List[str], extra=(),
                   backoff: bool = False) -> str:
    """extra: more addresses (the previous config's, while the pod moves to a new one):
    ip/prefix on nic, or (ip/prefix, NIC)."""
    lines = [f"ExecStart=ip addr replace {c} dev {n}" for c, n in _pairs(nic, prefix, service_ips, extra)]
    if not lines:   # every DNS service IP is someone else's address: nothing for this unit to add
        lines = ["ExecStart=/usr/bin/true"]
    return HEAD + f"""[Unit]
Description=DCiaB Day 0 services: the service IPs (DNS, NTP) on {nic}
Wants=network-online.target
After=network-online.target {HOST_SETUP}
Before={SERVICE}
StartLimitIntervalSec=0

[Service]
Type=oneshot
RemainAfterExit=yes
{chr(10).join(lines)}
Restart=on-failure
RestartSec=5
{BACKOFF if backoff else ""}
[Install]
WantedBy=multi-user.target
"""


def _pre(nic: str, prefix: int, service_ips: List[str], extra=()) -> List[str]:
    return [f"ExecStartPre=ip addr replace {c} dev {n}" for c, n in _pairs(nic, prefix, service_ips, extra)]


def kube_unit(conf: Path, nic: str = "", prefix: int = 0, service_ips: List[str] = (),
              mounts: List[Path] = (), extra=(), backoff: bool = False) -> str:
    paths = " ".join(dict.fromkeys(str(m) for m in [conf, *mounts] if m))
    pre = "\n".join(_pre(nic, prefix, list(service_ips), extra)) if nic else ""
    return HEAD + f"""[Unit]
Description=DCiaB Day 0 services pod (DNS, NTP, HTTP)
Wants={ADDRESSES}
After={ADDRESSES} network-online.target {HOST_SETUP}
RequiresMountsFor={paths}
StartLimitIntervalSec=0

[Kube]
Yaml={conf / 'pod.yaml'}

[Service]
{pre + chr(10) if pre else ""}Restart=on-failure
RestartSec=5
{BACKOFF if backoff else ""}TimeoutStartSec=300

[Install]
WantedBy=multi-user.target
"""


def ipam_unit(conf: Path, mounts: List[Path] = (), backoff: bool = False) -> str:
    paths = " ".join(dict.fromkeys(str(m) for m in [conf, *mounts] if m))
    return HEAD + f"""[Unit]
Description=DCiaB Day 0 IPAM pod (NetBox)
Wants=network-online.target
After=network-online.target {HOST_SETUP}
RequiresMountsFor={paths}
StartLimitIntervalSec=0

[Kube]
Yaml={conf / 'ipam' / 'pod.yaml'}

[Service]
Restart=on-failure
RestartSec=5
{BACKOFF if backoff else ""}TimeoutStartSec=300

[Install]
WantedBy=multi-user.target
"""


def installed_conf(quadlet_dir: Path = None) -> "Path | None":
    """The services folder (<state>/services) the installed dciab-services.kube runs from
    (its Yaml= line), None when there is no such unit or it names no Yaml."""
    unit = (quadlet_dir or QUADLET_DIR) / KUBE
    if not unit.is_file():
        return None
    for line in unit.read_text().splitlines():
        if line.startswith("Yaml="):
            yaml = line.split("=", 1)[1].strip()
            return Path(yaml).parent if yaml else None
    return None


def render(conf: Path, nic: str, prefix: int, service_ips: List[str],
           systemd_dir: Path = None, quadlet_dir: Path = None,
           mounts: List[Path] = (), extra=(), backoff: bool = None, ipam: bool = False,
           storage: List[Path] = ()) -> Dict[Path, str]:
    """mounts: what the pod reads besides the state folder (ISO folders, container storage).
    ipam: the IPAM pod's unit too (storage: container storage, a mount it waits for).
    extra: addresses to bring up as well while the pod moves off them: ip/prefix on nic, or
    (ip/prefix, NIC) for one on another interface.
    backoff: slow the retries down (RestartSteps=); None: when this host's systemd has it."""
    systemd_dir = systemd_dir or SYSTEMD_DIR
    quadlet_dir = quadlet_dir or QUADLET_DIR
    if backoff is None:
        backoff = systemd_version() >= BACKOFF_SINCE
    out = {systemd_dir / ADDRESSES: addresses_unit(nic, prefix, service_ips, extra, backoff),
           quadlet_dir / KUBE: kube_unit(conf, nic, prefix, service_ips, mounts, extra, backoff)}
    if ipam:
        out[quadlet_dir / IPAM_KUBE] = ipam_unit(conf, storage, backoff)
    return out


def write(conf: Path, units: Dict[Path, str]) -> List[Path]:
    """Write the units whose content changed (each listed in the record first); return them."""
    changed = []
    for path, text in units.items():
        if path.is_file() and path.read_text() == text:
            continue
        lifecycle.record(conf, ["unit", str(path)])
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name("." + path.name + ".tmp")
        if tmp.exists() or tmp.is_symlink():
            tmp.unlink()
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.replace(tmp, path)
        changed.append(path)
    return changed
