"""dciab services helper, called by lib/steps/services.sh.

    python3 -m dciab_services --root ROOT CONFIG --state DIR [--isos DIR] [--payload DIR]
        [--dhcp-nic NIC] ACTION

--dhcp-nic: the interface that holds spec.bootstrap.address, which Kea's file names (services.sh
finds it and passes it to every action, so env's FINGERPRINT matches what write and apply write).

Actions:
  env     shell assignments the step reads (eval): interface, addresses, images, paths
  show    every rendered file, for --print; writes nothing
  write   stage the rendered files under <state>/services/.staged (dirs 700, files 600); the
          live files, which the running pod and its units read, don't change until apply
  apply   the pod step: move the staged files into place, write the systemd and Quadlet units
          (--units; --graphroot: container storage, a mount the pod needs), then undo the
          recorded addresses and firewalld ports this config no longer wants (--nic: the
          bootstrap interface's name, the VLAN interface with a tagged management VLAN; --zone:
          its firewalld zone, empty without firewalld). The files,
          the units and the addresses change together, so a run stopped before this step leaves
          the previous config whole, and a reboot brings back that one
  check   readiness: DNS both ways and registry.<domain> on each service IP; HTTP and NTP
          when served
  ipam    with Day 0 NetBox: wait until NetBox's API answers (DCIAB_IPAM_TIMEOUT seconds, default
          900: its first start runs every migration), then fill it from the config (ipam.seed)
  prune   only the last part of apply

Sites without spec.hypervisors get DNS only (render.dns_only), or nothing with the site's DNS
(env's MODE none: render.needed). With spec.dhcp the pod also runs
Kea (render.dhcp); env's DHCP says so. With Day 0 NetBox, write also generates NetBox's secrets
(ipam.ensure_secrets), and apply writes the IPAM pod's files and unit, each change printed as
"ipam: wrote ..." so that only the IPAM pod restarts for it; without Day 0 NetBox, apply stops and
removes a recorded IPAM unit and pod (its data and secrets stay). With --payload, env also gives
each image's name in the payload's OCI layout (IMAGE_LAYOUTS, same order as IMAGES).

Exit codes: 0 done, 1 the config can't produce the services or a check failed, 2 could not run.
"""

from __future__ import annotations

import argparse
import os
import shlex
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

import dciab_state

try:
    from . import ipam, lifecycle, probe, render, site_dns, units
except ImportError:  # PyYAML missing: main() says what to install
    ipam = lifecycle = probe = render = site_dns = units = None  # type: ignore[assignment]



def _load(config: Path, root: Path, state: Optional[Path] = None, held_is_pending: bool = False,
          notes: bool = False, prog: str = "dciab services", unreadable: int = 1) -> dict:
    """The config, checked as validate checks it, or SystemExit after a message that starts
    with prog (the command that borrows this loader, #387). An unparseable or invalid config
    exits 1 (a check failed), as dciab validate does; an unreadable one exits `unreadable`:
    2 (could not run) for dciab hypervisors, as for validate, and 1 for the services helper,
    whose exit code services.sh passes on unchanged. held_is_pending: a Proxmox VE
    host dciab hypervisors held, or one that ran before DCiaB, is noted instead of refused for
    its missing token and tlsFingerprint (checks.Checker); notes prints those notes."""
    from dciab_validate import checks, schema_check
    from dciab_validate.findings import ERROR
    from dciab_validate.loader import LoadError, load

    def refuse(message: str, code: int = 1):
        print(f"{prog}: {message}", file=sys.stderr)
        raise SystemExit(code)

    try:
        doc, _ = load(config.read_text(encoding="utf-8"))
    except OSError as exc:
        refuse(f"cannot read {config}: {exc.strerror}", unreadable)
    except LoadError as exc:
        refuse(f"{config}: {exc.message}")
    findings = schema_check.check(doc, schema_check.load_schema(root))
    deferred: List[str] = []
    if not findings:
        findings, found = checks.run(doc, config, root, state, held_is_pending=held_is_pending)
        deferred = [n for n in found if n.startswith(checks.DEFERRED)]
    errors = [f for f in findings if f.severity == ERROR]
    if notes and not errors:
        for note in deferred:
            print(f"note: {note}", file=sys.stderr)
    if errors:
        refuse(f"{config} is not valid ({len(errors)} errors); run: dciab validate {config}")
    return doc


class Paths:
    def __init__(self, doc: dict, state: Path, isos: Optional[str]):
        state = Path(os.path.abspath(state))   # the pod's hostPath volumes must be absolute
        self.conf = state / "services"
        self.host_isos = state / "host-isos"   # dciab hypervisors builds one ISO per host here
        self.isos = Path(os.path.abspath(isos)) if isos else default_isos(doc, state)


def default_isos(doc: dict, state: Path) -> Path:
    """Where dciab media placed the installers: <workDisk.path>/isos; on the appliance (its
    workDisk is a disk:, and its state is <work>/state) <work>/isos; else <state>/isos."""
    work = doc["spec"]["bootstrap"].get("workDisk", {}).get("path")
    if work:
        return Path(work) / "isos"
    appliance_state = dciab_state.site_state(dciab_state.SITE)
    if os.path.realpath(state) == os.path.realpath(appliance_state):
        return appliance_state.parent / "isos"   # where media puts them, even when state links elsewhere
    return state / "isos"


def chrony_image(doc: dict, images: Dict[str, str]) -> Optional[str]:
    """DCiaB's chrony image, or None when the site has its own NTP: bundle.lock
    day0.images.chrony, built from images/day0-chrony and published by CI, and shipped in the
    archive like the other images. It is never built here. DCIAB_CHRONY_IMAGE names an image
    already in local storage instead (building and testing DCiaB)."""
    if not render.chrony_confs(doc):
        return None
    local = os.environ.get("DCIAB_CHRONY_IMAGE")
    if local:
        return local
    ref = images.get("chrony") or ""
    if "@sha256:" not in ref:
        raise render.ServicesError("bundle.lock day0.images.chrony isn't pinned by digest yet "
                                   "(CI builds it from images/day0-chrony and publishes it on main)")
    return ref


def _inputs(root: Path, doc: dict):
    import yaml
    lock = yaml.safe_load((root / "bundle.lock").read_text())
    images = dict(lock["day0"]["images"])
    return images, chrony_image(doc, images)


def pod_images(doc: dict, images: Dict[str, str]) -> List[str]:
    """The pinned images the step needs, chrony's among them when the site needs NTP (unless
    DCIAB_CHRONY_IMAGE names a local one), Kea's with spec.dhcp, and NetBox's, PostgreSQL's and
    Valkey's with Day 0 NetBox."""
    dns = [images["coredns"]] if render.serves_dns(doc) else []
    if not render.wanted(doc):
        return dns
    chrony = render.chrony_confs(doc) and not os.environ.get("DCIAB_CHRONY_IMAGE")
    return dns + [images["caddy"]] + ([images["chrony"]] if chrony else []) \
        + ([images["kea"]] if render.dhcp(doc) else []) \
        + ([images["netbox"], images["postgres"], images["valkey"]] if render.ipam(doc) else [])


def layout_names(payload: Path, refs: List[str]) -> List[str]:
    """Each reference's name in the payload's OCI layout (payload/images)."""
    from dciab_seed.plan import find_image, payload_images
    found = payload_images(payload)
    return [find_image(found, ref)["name"] for ref in refs]


def _files(doc: dict, root: Path, paths: Paths, dhcp_nic: Optional[str] = None) -> Dict[str, str]:
    images, chrony = _inputs(root, doc)
    return render.render(doc, images, chrony, str(paths.conf), str(paths.isos), str(paths.host_isos),
                         dhcp_nic=dhcp_nic)


STAGE = ".staged"
# Rendered files that come and go with the config (zones, chrony's and Kea's configs): one no
# longer rendered is removed. Kea's leases (render.LEASES_DIR) are state and never match.
# IPAM's files (ipam/) likewise; its data (ipam-data/) and secrets (ipam-secrets/) never match.
RENDERED_PREFIXES = ("coredns/zones/", "chrony-", "kea/", render.IPAM_DIR + "/" if render else "ipam/")


def _write_file(p: Path, text: str) -> None:
    """Mode 600, through a temporary file and a rename."""
    tmp = p.with_name("." + p.name + ".tmp")
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


def write(files: Dict[str, str], conf: Path) -> List[str]:
    """Write files under conf; return the ones that changed. Removes rendered files no longer wanted."""
    changed = []
    conf.mkdir(parents=True, exist_ok=True)
    os.chmod(conf, 0o700)
    for rel, text in sorted(files.items()):
        p = conf / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(p.parent, 0o700)
        if p.is_file() and p.read_text() == text and (p.stat().st_mode & 0o777) == 0o600:
            continue
        _write_file(p, text)
        changed.append(rel)
    for p in sorted(conf.rglob("*")):
        rel = p.relative_to(conf).as_posix()
        if p.is_file() and rel not in files and rel.startswith(RENDERED_PREFIXES):
            p.unlink()
            changed.append(f"{rel} (removed)")
    return changed


def _matches(path: Path, text: str) -> bool:
    return path.is_file() and path.read_text() == text and (path.stat().st_mode & 0o777) == 0o600


def stage(files: Dict[str, str], conf: Path) -> List[str]:
    """Write the rendered files to <conf>/.staged; return the ones that differ from the live
    files (what apply will change). The live files are left alone."""
    conf.mkdir(parents=True, exist_ok=True)
    os.chmod(conf, 0o700)
    write(files, conf / STAGE)
    return [rel for rel, text in sorted(files.items()) if not _matches(conf / rel, text)]


def apply_files(files: Dict[str, str], conf: Path) -> List[str]:
    """Move the staged files over the live ones (a rename: the SELinux label set at render
    time comes along); return the ones that changed. Files no longer rendered (zones,
    chrony configs) are removed. A file missing from the stage is written from files."""
    staged_dir = conf / STAGE
    changed = []
    conf.mkdir(parents=True, exist_ok=True)
    os.chmod(conf, 0o700)
    for rel, text in sorted(files.items()):
        live, staged = conf / rel, staged_dir / rel
        if _matches(live, text):
            continue
        live.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(live.parent, 0o700)
        if _matches(staged, text):
            os.replace(staged, live)
        else:
            _write_file(live, text)
        changed.append(rel)
    for p in sorted(conf.rglob("*")):
        rel = p.relative_to(conf).as_posix()
        if rel.startswith(STAGE + "/") or rel == STAGE:
            continue
        if p.is_file() and rel not in files and rel.startswith(RENDERED_PREFIXES):
            p.unlink()
            changed.append(f"{rel} (removed)")
    if staged_dir.exists():
        import shutil
        shutil.rmtree(staged_dir)
    return changed


def unit_mounts(doc: dict, paths: "Paths", graphroot: Optional[str]) -> List[Path]:
    """What the pod reads besides the state folder: the ISO folders (full mode) and container
    storage. RequiresMountsFor waits for each."""
    out = [] if render.dns_only(doc) else [paths.isos, paths.host_isos]
    if graphroot:
        out.append(Path(graphroot))
    return out


IPAM_APPLIED = lifecycle.IPAM_APPLIED if lifecycle else "ipam-applied"   # its fingerprint when it last started


def _ipam_line(e: List[str]) -> bool:
    """A record line of the IPAM pod: its unit or the pod itself."""
    return len(e) == 2 and ((e[0] == "unit" and Path(e[1]).name == units.IPAM_KUBE)
                            or (e[0] == "pod" and e[1] == render.IPAM_POD))


def retire_ipam(conf: Path, say: Optional[lifecycle.Say] = None) -> List[str]:
    """Without Day 0 NetBox: stop and remove the recorded IPAM unit, then the pod (lifecycle.prune).
    Its data and secrets stay, like Kea's leases. Returns the lines it couldn't undo."""
    entries = lifecycle.read(conf)
    if not any(_ipam_line(e) for e in entries):
        return []
    others = {" ".join(e) for e in entries if not _ipam_line(e)}
    # "ipam: " before each line: retiring the IPAM pod is no change for the services pod
    # (services.sh restarts that pod only for unprefixed lines).
    say = say or (lambda m: print(f"ipam: {m}", flush=True))
    left = lifecycle.prune(conf, others, ("unit",), say=say)
    if not left:
        left = lifecycle.prune(conf, others, ("pod",), say=say)
    if not left and (conf / IPAM_APPLIED).exists():
        (conf / IPAM_APPLIED).unlink()
    return left


def _dns_failures(ip: str, domain: str, boot: str) -> List[str]:
    """What DCiaB's DNS on ip doesn't answer as it should."""
    failed = []
    if probe.dns(ip, f"bootstrap.{domain}", "A") != [boot]:
        failed.append(f"DNS on {ip}: bootstrap.{domain} doesn't resolve to {boot}")
    ptr = probe.dns(ip, probe.reverse_name(boot), "PTR")
    if ptr != [f"bootstrap.{domain}"]:
        failed.append(f"DNS on {ip}: {boot} doesn't resolve back to bootstrap.{domain} (got {ptr})")
    if probe.dns(ip, f"registry.{domain}", "A") != [boot]:
        failed.append(f"DNS on {ip}: registry.{domain} doesn't resolve to {boot}")
    return failed


def site_dns_failures(doc: dict, net: Dict[str, object]) -> List[str]:
    """With the site's DNS: what it lacks, checked once, before the hypervisors and templates
    need the names (a missing record doesn't appear by itself)."""
    if net["dns"]:
        return []
    bad = site_dns.failures(site_dns.check(doc))
    return [f"the site's DNS: {b} (dciab services --print lists every record it must hold)" for b in bad]


def check(doc: dict, timeout: float = 60.0) -> List[str]:
    """Readiness, retried with backoff until timeout (a pod that is starting or recovering
    gets time; a ready one is checked once). Returns the checks that still fail. With the site's
    DNS there is no DNS to check here: seed and validate --live check the site's records."""
    net = render.network(doc)
    domain = doc["spec"]["network"]["domain"].rstrip(".")
    boot = str(net["bootstrapAddress"])
    deadline = time.monotonic() + timeout
    delays = probe.backoff()
    while True:
        failed = []
        for ip in net["serviceIPs"]:
            if net["dns"]:
                failed += _dns_failures(ip, domain, boot)
            stratum = probe.ntp(ip) if net["ntp"] else 1
            if stratum is None or not 1 <= stratum <= 15:
                failed.append(f"NTP on {ip}: " + ("no answer" if stratum is None else
                                                  f"not synchronised (stratum {stratum})"))
        if not net["dnsOnly"] and not probe.http(f"http://{boot}/healthz"):
            failed.append(f"HTTP on {boot}:80: no answer")
        if not failed or not probe.wait(deadline, delays):
            return failed + site_dns_failures(doc, net)


def ready_parts(net: Dict[str, object]) -> str:
    """What check found ready, for its last line."""
    parts = ["DNS (forward, reverse, registry)"] if net["dns"] else []
    parts += [] if net["dnsOnly"] else ["HTTP"]
    parts += ["NTP"] if net["ntp"] else []
    return ", ".join(parts)


def recorded_addresses(conf: Path, nic: str) -> set:
    """The service IPs (ip/prefix) the record says dciab services added to nic."""
    return {e[2] for e in lifecycle.read(conf) if len(e) == 3 and e[0] == "address" and e[1] == nic}


def recorded_pairs(conf: Path) -> set:
    """Every service IP the record says dciab services added, as (ip/prefix, NIC)."""
    return {(e[2], e[1]) for e in lifecycle.read(conf) if len(e) == 3 and e[0] == "address"}


def wanted(doc: dict, nic: str, zone: str) -> set:
    """The record lines (lifecycle) this config would leave: its service IPs on the NIC and
    its ports in the zone."""
    net = render.network(doc)
    out = {f"address {nic} {ip}/{net['prefix']}" for ip in net["serviceIPs"]}
    if zone:
        for p in render.ports(doc):
            out |= {f"port {zone} {p}", f"port {zone} {p} runtime", f"port {zone} {p} permanent"}
    return out


def print_env(doc: dict, root: Path, paths: Paths, files: Dict[str, str], payload: Optional[str]) -> int:
    """env: the plan as shell assignments for services.sh."""
    images, chrony = _inputs(root, doc)
    net = render.network(doc)
    refs = pod_images(doc, images)
    layouts: List[str] = []
    if payload:
        from dciab_seed.plan import SeedError
        try:
            layouts = layout_names(Path(payload), refs)
        except SeedError as exc:
            print(f"dciab services: {exc}", file=sys.stderr)
            return 1
    env = {
        "MODE": "none" if not net["needed"] else "dns" if net["dnsOnly"] else "full",
        "DNS": "1" if net["dns"] else "0",
        "INTERFACE": net["interface"],
        "TAGGED": "1" if net["tagged"] else "0",
        "PREFIX": str(net["prefix"]),
        "SERVICE_IPS": " ".join(net["serviceIPs"]),
        "BOOTSTRAP_ADDRESS": net["bootstrapAddress"],
        "NTP": "1" if net["ntp"] else "0",
        "DHCP": "1" if net["dhcp"] else "0",
        "IPAM": "1" if net["ipam"] else "0",
        "IPAM_POD": render.IPAM_POD,
        "IPAM_URL": render.ipam_url(doc) if net["ipam"] else "",
        "IPAM_DATA": str(paths.conf / render.IPAM_DATA),
        "POSTGRES_UID": str(render.POSTGRES_UID),
        "IMAGES": " ".join(refs),
        "IMAGE_LAYOUTS": " ".join(layouts),
        "CHRONY_IMAGE": chrony or "",
        "CONF_DIR": str(paths.conf),
        "ISOS_DIR": str(paths.isos),
        "HOST_ISOS_DIR": str(paths.host_isos),
        "POD": render.POD,
        "PORTS": " ".join(render.ports(doc)),
        "FINGERPRINT": render.fingerprint(files),
        "IPAM_FINGERPRINT": render.fingerprint(files, ipam_files=True) if net["ipam"] else "",
    }
    for k, v in env.items():
        print(f"{k}={shlex.quote(str(v))}")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="dciab_services")
    ap.add_argument("--root", required=True)
    ap.add_argument("--state", required=True)
    ap.add_argument("--isos", help="installer ISOs to serve (default: workDisk.path/isos; on the appliance <work>/isos; else <state>/isos)")
    ap.add_argument("--payload", help="the archive's payload: images come from its OCI layout")
    ap.add_argument("--nic", help="apply, prune: the bootstrap interface's name (with a tagged management "
                    "VLAN, the interface that holds spec.bootstrap.address)")
    ap.add_argument("--dhcp-nic", help="the interface that holds spec.bootstrap.address, where Kea listens "
                    "(services.sh finds it; with a tagged management VLAN, the VLAN interface)")
    ap.add_argument("--zone", default="", help="prune: its firewalld zone (empty: firewalld isn't running)")
    ap.add_argument("--units", action="store_true", help="apply: write the systemd and Quadlet units")
    ap.add_argument("--graphroot", help="apply: container storage, a mount the pod's unit waits for")
    ap.add_argument("config")
    ap.add_argument("action", choices=["env", "show", "site-zone", "write", "apply", "check", "ipam", "prune"])
    args = ap.parse_args(argv)
    try:
        import jsonschema  # noqa: F401
        import yaml  # noqa: F401
    except ImportError as exc:
        print(f"dciab services: missing Python module '{exc.name}'. Install python3-jsonschema and "
              "python3-pyyaml.", file=sys.stderr)
        return 2

    root = Path(args.root).resolve()
    if args.action == "env" and os.geteuid() != 0:
        # As for dciab hypervisors and templates --print (#387, #400): on a site with
        # spec.hypervisors, validation reads the install records in the state folder and fails
        # closed, so a root-only one would read as "is not valid" (#434). Say what is wrong.
        from dciab_hypervisors.cli import root_only_state
        where = root_only_state(Path(args.config), Path(args.state))
        if where:
            print(f"dciab services: can't read {where}: permission denied. --print needs no root unless the "
                  "state folder is root-only, as it is here (try: sudo dciab services --print ...)", file=sys.stderr)
            return 2
    # A held host doesn't stop DNS, NTP and HTTP: hypervisors --reinstall needs them (the note
    # once per run, from the plan).
    doc = _load(Path(args.config), root, Path(args.state), held_is_pending=True, notes=args.action == "env")
    paths = Paths(doc, Path(args.state), args.isos)
    try:
        files = _files(doc, root, paths, args.dhcp_nic)
    except render.ServicesError as exc:
        print(f"dciab services: {exc}", file=sys.stderr)
        return 1

    if args.action == "env":
        return print_env(doc, root, paths, files, args.payload)
    elif args.action == "site-zone":
        print("\n".join(render.site_zone(doc)))
    elif args.action == "show":
        for rel, text in files.items():
            print(f"--- {paths.conf / rel}")
            print(text, end="" if text.endswith("\n") else "\n")
    elif args.action == "write":
        for rel in stage(files, paths.conf):
            print(f"rendered {paths.conf / rel} (changes in the pod step)")
        if render.ipam(doc):
            try:
                made = ipam.ensure_secrets(paths.conf, doc, Path(args.config).resolve().parent)
            except ipam.IpamError as exc:
                print(f"dciab services: {exc}", file=sys.stderr)
                return 1
            for name in made:
                print(f"wrote {paths.conf / render.IPAM_SECRETS / name} (NetBox's {name.replace('_', ' ')})")
    elif args.action in ("apply", "prune"):
        if not args.nic:
            print(f"dciab services: {args.action} needs --nic", file=sys.stderr)
            return 2
        if args.action == "apply":
            owner = units.installed_conf()
            if owner is not None and owner.resolve() != paths.conf.resolve():
                print(f"dciab services: {units.QUADLET_DIR / units.KUBE} runs the services from "
                      f"{owner.parent}, not {paths.conf.parent}: one state folder owns them. Use "
                      f"--state {owner.parent}, or remove that one first: dciab services <config> "
                      f"--down --state {owner.parent}", file=sys.stderr)
                return 1
            rendered = {}
            if args.units:
                net = render.network(doc)
                mounts = unit_mounts(doc, paths, args.graphroot)
                # Only addresses dciab services added (recorded by the address step): a service
                # IP that is the operator's address isn't asserted by the units.
                ours = recorded_addresses(paths.conf, args.nic)
                ips = [ip for ip in net["serviceIPs"] if f"{ip}/{net['prefix']}" in ours]
                storage = [Path(args.graphroot)] if args.graphroot else []
                rendered = units.render(paths.conf, args.nic, net["prefix"], ips, mounts=mounts,
                                        ipam=net["ipam"], storage=storage)
                # Before the files move: units that bring up the new addresses and the recorded
                # (old) ones, each on its own NIC (the bootstrap interface may have changed), so
                # a crash or reboot at any point here finds every address the live pod.yaml, old
                # or new, binds. After the move the units drop the old ones.
                new = {(f"{ip}/{net['prefix']}", args.nic) for ip in net["serviceIPs"]}
                old = sorted(recorded_pairs(paths.conf) - new)
                both = units.render(paths.conf, args.nic, net["prefix"], ips,
                                    mounts=mounts, extra=old)
                for path in units.write(paths.conf, both):
                    print(f"wrote {path}" + (" (keeps the old addresses until the pod moves)" if old else ""))
            # "ipam: " before IPAM's changes: they restart the IPAM pod, not the services pod.
            for rel in apply_files(files, paths.conf):
                print(("ipam: " if render.is_ipam(rel) else "") + f"wrote {paths.conf / rel}")
            for path in units.write(paths.conf, rendered):
                print(("ipam: " if path.name == units.IPAM_KUBE else "") + f"wrote {path}")
            if not render.ipam(doc):
                try:
                    left = retire_ipam(paths.conf)
                except lifecycle.Busy as exc:
                    print(f"dciab services: {exc}", file=sys.stderr)
                    return 1
                if left:
                    print("dciab services: couldn't undo: " + "; ".join(left), file=sys.stderr)
                    return 1
        kinds = ("address", "port") if args.zone else ("address",)
        if not args.zone and any(e and e[0] == "port" for e in lifecycle.read(paths.conf)):
            # A note, not a change: stderr, so the caller doesn't restart the pod for it.
            print("firewalld isn't running: the firewall ports weren't checked (they stay as they "
                  "are; run dciab services again with firewalld running to update them)",
                  file=sys.stderr)
        try:
            left = lifecycle.prune(paths.conf, wanted(doc, args.nic, args.zone), kinds)
        except lifecycle.Busy as exc:
            print(f"dciab services: {exc}", file=sys.stderr)
            return 1
        if left:
            print("dciab services: couldn't undo: " + "; ".join(left), file=sys.stderr)
            return 1
    elif args.action == "check":
        failed = check(doc)
        for f in failed:
            print(f"dciab services: not ready: {f}", file=sys.stderr)
        if failed:
            return 1
        print("ready: " + ready_parts(render.network(doc)))
    elif args.action == "ipam":
        if not render.ipam(doc):
            print("dciab services: the config has no Day 0 NetBox (spec.ipam.provider: netbox)", file=sys.stderr)
            return 1
        try:
            timeout = float(os.environ.get("DCIAB_IPAM_TIMEOUT") or 900)
        except ValueError:
            print("dciab services: DCIAB_IPAM_TIMEOUT must be a number of seconds", file=sys.stderr)
            return 2
        return ipam.main_seed(doc, paths.conf, timeout)
    return 0
