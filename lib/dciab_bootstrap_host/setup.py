"""Configure the bootstrap appliance from dciab.yaml, on every boot.

The DCiaB USB's data partition (label DCIAB) is mounted at /var/mnt/dciab when the stick
is plugged in. Its dciab.yaml and secrets/ are copied to /var/lib/dciab/site on the
appliance's own disk, so the appliance keeps working once the stick is taken out; the
copy is what everything reads. Secrets DCiaB generated on the appliance, kept in
/var/lib/dciab/site-local/secrets/, go over the stick's files of the same path in each new
copy (sync_site). Then this module makes the appliance reachable:

- one login per identity.initialAdmins user, with its SSH keys and passwordless sudo.
  Logins this module created for users no longer listed lose their keys and are locked.
- the node-network connection on spec.bootstrap.interface (a NIC name or its MAC),
  tagged with network.nodes.vlan when spec.bootstrap.managementVLAN is "tagged", with
  spec.bootstrap.address, the node network's gateway, and dns.servers or network.upstreamResolvers

Admin logins are set up whenever identity is usable, so the operator can reach the
console-less appliance to fix the rest. The network is configured only when `dciab
validate` finds no errors under spec.bootstrap, spec.network, spec.time or spec.identity, so a
wrong address is never put on the site network.

plan_admins() and plan_network() are pure (they only read the config) and tested in CI;
apply_*() change the host and run only on the appliance. Re-running is safe, and a network
that already matches the config is left alone: activating the connection again would drop the
addresses dciab services added beside NetworkManager (network_unchanged).
"""
import argparse
import io
import ipaddress
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import time
from contextlib import redirect_stdout
from typing import Dict, List, Optional

import dciab_dns

MAC_RE = re.compile(r"^[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}$")
CONNECTION = "dciab-node"
SUDOERS = "/etc/sudoers.d/dciab-admins"
ROSTER = "/var/lib/dciab/bootstrap-admins"
SYS_NET = "/sys/class/net"
NETWORK_PATHS = ("spec.bootstrap", "spec.network", "spec.dns", "spec.time", "spec.identity")
NM_STARTUP_TIMEOUT = 30   # seconds nm-online -s waits for NetworkManager's startup (autoconnect)
ACTIVATING_WAIT = 30      # then, seconds to wait for a device still activating
_sleep = time.sleep


class ConfigError(Exception):
    """dciab.yaml lacks something the appliance needs to come up."""


def _get(doc: dict, *path: str):
    cur = doc
    for key in path:
        if not isinstance(cur, dict) or key not in cur:
            raise ConfigError("dciab.yaml has no " + ".".join(path))
        cur = cur[key]
    return cur


def plan_admins(doc: dict) -> List[Dict[str, object]]:
    """Admin logins: one per user name, with every key listed for it."""
    keys: Dict[str, List[str]] = {}
    for a in _get(doc, "spec", "identity", "initialAdmins"):
        user = a["username"]
        if user == "root":
            raise ConfigError("identity.initialAdmins: 'root' can't be an admin login; use a personal name")
        keys.setdefault(user, [])
        if a["sshPublicKey"].strip() not in keys[user]:
            keys[user].append(a["sshPublicKey"].strip())
    return [{"username": u, "sshPublicKeys": k} for u, k in keys.items()]


def plan_network(doc: dict) -> Dict[str, object]:
    """The node-network connection."""
    def get(*path: str):
        return _get(doc, "spec", *path)

    spec = get()
    iface = str(get("bootstrap", "interface"))
    vlan_mode = spec["bootstrap"].get("managementVLAN")
    if vlan_mode not in ("tagged", "untagged"):
        raise ConfigError("set spec.bootstrap.managementVLAN (tagged or untagged): the appliance "
                          "must know whether its port tags network.nodes.vlan")
    cidr = ipaddress.ip_network(str(get("network", "nodes", "cidr")), strict=False)
    address = ipaddress.ip_address(str(get("bootstrap", "address")))
    if address not in cidr:
        raise ConfigError(f"spec.bootstrap.address {address} is outside network.nodes.cidr {cidr}")
    return {
        "match": {"mac": iface.lower()} if MAC_RE.match(iface) else {"name": iface},
        "vlan": int(get("network", "nodes", "vlan")) if vlan_mode == "tagged" else None,
        "address": f"{address}/{cidr.prefixlen}",
        "gateway": str(get("network", "nodes", "gateway")),
        "dns": dciab_dns.bootstrap_resolvers(spec),
        "dnsSearch": str(get("network", "domain")),
    }


def blocking_errors(config: str) -> List[str]:
    """`dciab validate` errors that must stop the network from being configured."""
    from dciab_validate import cli

    root = os.environ.get("DCIAB_ROOT", "/usr/share/dciab")
    buf = io.StringIO()
    with redirect_stdout(buf):
        cli.main([config, "--root", root, "--output", "json"])
    report = json.loads(buf.getvalue())
    return [f"{f['path']}: {f['found']} ({f['fix']})" for f in report["findings"]
            if f["severity"] == "error" and str(f["path"]).startswith(NETWORK_PATHS)]


def sync_site(usb: str, site: str) -> bool:
    """Copy dciab.yaml and secrets/ from the stick to the site directory, replacing the
    previous copy as a whole. False when the stick has no dciab.yaml (keep the copy).

    `site` is a symlink to a versioned directory beside it. The new copy is written to a
    fresh directory, then the symlink is replaced in one rename, so a crash at any point
    leaves either the old copy or the new one, never neither. A lock (dciab_state.site_lock)
    serializes runs, and post's token write.

    dciab's state lives beside the site (dciab_state.site_state), never inside it. State an
    older dciab left in the site is moved there first, before the old copy is removed.

    The appliance-local secrets (dciab_state.site_local: <site>-local/secrets/, root-only on
    the appliance's disk) go over the stick's files of the same path in the new copy: a secret
    DCiaB generated here, such as the CAPMOX token `dciab hypervisors` creates, lasts across
    syncs without ever being on the stick."""
    import tempfile

    from dciab_state import LEGACY, LOCAL_SECRETS, migrate_legacy, site_local, site_lock, site_state

    if not os.path.isfile(os.path.join(usb, "dciab.yaml")):
        return False
    site = site.rstrip("/")
    parent, base = os.path.split(site)
    os.makedirs(parent, exist_ok=True)
    with site_lock(site):
        if os.path.isdir(site):
            moved = migrate_legacy(os.path.join(os.path.realpath(site), LEGACY), site_state(site))
            if moved:
                print(f"dciab-bootstrap-setup: {moved}", file=sys.stderr)
        staged = tempfile.mkdtemp(dir=parent, prefix=f".{base}-")
        try:
            shutil.copyfile(os.path.join(usb, "dciab.yaml"), os.path.join(staged, "dciab.yaml"))
            if os.path.isdir(os.path.join(usb, "secrets")):
                shutil.copytree(os.path.join(usb, "secrets"), os.path.join(staged, "secrets"),
                                copy_function=shutil.copyfile)
            kept = overlay_local(str(site_local(site) / LOCAL_SECRETS), os.path.join(staged, LOCAL_SECRETS))
            if kept:
                print(f"dciab-bootstrap-setup: kept the appliance-local {', '.join(kept)} from "
                      f"{site_local(site)} (not the stick's)", file=sys.stderr)
            for rel in unreferenced(staged, site, kept):
                print(f"dciab-bootstrap-setup: warning: the appliance-local {rel} has no source in dciab.yaml any "
                      f"more (no {{file: ...}} names it); if nothing needs it, delete "
                      f"{os.path.join(str(site_local(site)), rel)}", file=sys.stderr)
            for dirpath, _dirnames, filenames in os.walk(staged):
                os.chmod(dirpath, 0o700)
                for f in filenames:
                    os.chmod(os.path.join(dirpath, f), 0o600)
            previous = os.path.realpath(site) if os.path.islink(site) else None
            if os.path.isdir(site) and not os.path.islink(site):
                # A plain directory from an older layout: keep it aside until the swap is done.
                legacy = tempfile.mkdtemp(dir=parent, prefix=f".{base}-legacy-")
                os.rmdir(legacy)
                os.replace(site, legacy)
                previous = legacy
            link = os.path.join(parent, f".{base}.link")
            if os.path.lexists(link):
                os.remove(link)
            os.symlink(os.path.basename(staged), link)
            os.replace(link, site)
        except BaseException:
            shutil.rmtree(staged, ignore_errors=True)
            raise
        if previous and os.path.isdir(previous) and previous != os.path.realpath(site):
            shutil.rmtree(previous, ignore_errors=True)
    return True


def file_refs(node) -> List[str]:
    """Every {file: ...} reference in a loaded config, as written."""
    out: List[str] = []
    if isinstance(node, dict):
        if set(node) == {"file"} and isinstance(node["file"], str):
            return [node["file"]]
        for value in node.values():
            out += file_refs(value)
    elif isinstance(node, list):
        for value in node:
            out += file_refs(value)
    return out


def unreferenced(copy: str, site: str, kept: List[str]) -> List[str]:
    """The appliance-local files in `kept` (secrets/<path>, as overlay_local returns them) that no
    {file: ...} reference in the copy's dciab.yaml names any more: a relative path from the
    config's folder, or an absolute one under `site`. Only warned about (#284), never deleted.
    [] when nothing was kept (the config isn't read then), or when the config can't be read or
    parsed (not UTF-8, not YAML): nothing to compare with, and the sync goes on."""
    if not kept:
        return []
    import yaml
    try:
        with open(os.path.join(copy, "dciab.yaml"), encoding="utf-8") as fh:
            doc = yaml.safe_load(fh)
    except (OSError, ValueError, yaml.YAMLError):     # ValueError: UnicodeDecodeError among others
        return []
    named = set()
    for raw in file_refs(doc):
        if os.path.isabs(raw):
            rel = os.path.relpath(os.path.normpath(raw), os.path.abspath(site))
        else:
            rel = os.path.normpath(raw)
        named.add(rel)
    return [k for k in kept if os.path.normpath(k) not in named]


def overlay_local(local: str, dest: str) -> List[str]:
    """Copy every regular file under `local` to the same path under `dest`, replacing what is
    there, including a file or link where the overlay needs a folder. Symbolic links in `local`
    are skipped: the overlay holds files DCiaB wrote. Returns the paths copied, as
    secrets/<relative path>."""
    copied: List[str] = []
    if not os.path.isdir(local) or os.path.islink(local):
        return copied
    for dirpath, dirnames, filenames in os.walk(local):
        dirnames[:] = sorted(d for d in dirnames if not os.path.islink(os.path.join(dirpath, d)))
        for f in sorted(filenames):
            src = os.path.join(dirpath, f)
            if os.path.islink(src) or not os.path.isfile(src):
                continue
            rel = os.path.relpath(src, local)
            target = os.path.join(dest, rel)
            # A file (or link) on the stick where the overlay needs a folder (secrets/pve vs
            # secrets/pve/token): the overlay wins, as it does for files.
            here = dest
            for part in [""] + os.path.dirname(rel).split(os.sep):
                here = os.path.join(here, part) if part else here
                if os.path.lexists(here) and (os.path.islink(here) or not os.path.isdir(here)):
                    os.remove(here)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if os.path.lexists(target) and (os.path.islink(target) or os.path.isdir(target)):
                shutil.rmtree(target) if os.path.isdir(target) and not os.path.islink(target) else os.remove(target)
            shutil.copyfile(src, target)
            copied.append(os.path.join(os.path.basename(dest.rstrip("/")), rel))
    return copied


def _run(*cmd: str) -> None:
    subprocess.run(cmd, check=True)


def _nic_by_mac(mac: str) -> str:
    try:
        names = sorted(os.listdir(SYS_NET))
    except OSError:
        names = []
    for name in names:
        try:
            with open(os.path.join(SYS_NET, name, "address")) as fh:
                if fh.read().strip().lower() == mac.lower():
                    return name
        except OSError:
            continue
    raise ConfigError(f"no network interface has MAC {mac} (spec.bootstrap.interface)")


def apply_admins(admins: List[Dict[str, object]]) -> None:
    wanted = [str(a["username"]) for a in admins]
    previous: List[str] = []
    if os.path.exists(ROSTER):
        with open(ROSTER) as fh:
            previous = [line.strip() for line in fh if line.strip()]

    for a in admins:
        user = str(a["username"])
        try:
            pwd.getpwnam(user)
        except KeyError:
            _run("useradd", "--create-home", user)
        # "*": no password can ever match, but the account isn't locked, so SSH keys work.
        _run("usermod", "--password", "*", user)
        home = pwd.getpwnam(user).pw_dir
        ssh_dir = os.path.join(home, ".ssh")
        os.makedirs(ssh_dir, mode=0o700, exist_ok=True)
        keys_file = os.path.join(ssh_dir, "authorized_keys")
        with open(keys_file, "w") as fh:
            fh.write("\n".join(a["sshPublicKeys"]) + "\n")  # type: ignore[arg-type]
        _run("chown", "-R", f"{user}:{user}", ssh_dir)
        os.chmod(keys_file, 0o600)

    for user in previous:
        if user in wanted:
            continue
        try:
            home = pwd.getpwnam(user).pw_dir
        except KeyError:
            continue
        keys_file = os.path.join(home, ".ssh", "authorized_keys")
        if os.path.exists(keys_file):
            os.remove(keys_file)
        _run("usermod", "--lock", user)

    tmp = SUDOERS + ".tmp"
    with open(tmp, "w") as fh:
        fh.write("# Written by dciab-bootstrap-setup from identity.initialAdmins.\n")
        fh.write("".join(f"{u} ALL=(ALL) NOPASSWD: ALL\n" for u in wanted))
    os.chmod(tmp, 0o440)
    _run("visudo", "-cf", tmp)
    os.replace(tmp, SUDOERS)

    os.makedirs(os.path.dirname(ROSTER), exist_ok=True)
    with open(ROSTER, "w") as fh:
        fh.write("".join(u + "\n" for u in wanted))


def _active_connection(device: str) -> Optional[str]:
    """The connection active on device (nmcli's GENERAL.CONNECTION), or None. `-e no`: terse
    output escapes ':' and '\\' otherwise, and the escaped name matches no profile."""
    out = subprocess.run(["nmcli", "-e", "no", "-g", "GENERAL.CONNECTION", "device", "show", device],
                         check=False, capture_output=True, text=True)
    name = (getattr(out, "stdout", "") or "").strip() if out.returncode == 0 else ""
    return name if name and name != "--" else None


def _wanted_profile(p: Dict[str, object], nic: str) -> Dict[str, str]:
    """The NetworkManager properties apply_network gives CONNECTION, as `nmcli -t` shows them."""
    want = {"connection.autoconnect": "yes", "ipv4.method": "manual", "ipv4.addresses": str(p["address"]),
            "ipv4.gateway": str(p["gateway"]), "ipv4.dns": ",".join(p["dns"]),  # type: ignore[arg-type]
            "ipv4.dns-search": str(p["dnsSearch"]), "ipv4.ignore-auto-dns": "yes", "ipv6.method": "disabled"}
    if p["vlan"] is None:
        want.update({"connection.type": "802-3-ethernet", "connection.interface-name": nic})
    else:
        want.update({"connection.type": "vlan", "connection.interface-name": f"vlan{p['vlan']}",
                     "vlan.parent": nic, "vlan.id": str(p["vlan"])})
    return want


def _norm(value: str) -> str:
    return ",".join(v.strip() for v in value.split(",") if v.strip())


def _device_state(device: str) -> Optional[int]:
    """NetworkManager's state code for device (100 activated; 40-90 on the way), or None."""
    out = subprocess.run(["nmcli", "-e", "no", "-g", "GENERAL.STATE", "device", "show", device],
                         check=False, capture_output=True, text=True)
    m = re.match(r"\s*(\d+)", (getattr(out, "stdout", "") or "")) if out.returncode == 0 else None
    return int(m.group(1)) if m else None


def settle(device: str) -> None:
    """Wait for NetworkManager to finish activating what it autoconnects at boot. The unit runs
    after NetworkManager.service, which is earlier than that: compared too soon, the device has
    no active connection yet, setup applies the profile again, and the DNS service IPs go.
    nm-online -s waits for NetworkManager's startup; failing that (missing, timed out), each
    second while the device is still activating, up to ACTIVATING_WAIT. Never fails itself: what
    follows treats anything unsettled as changed."""
    try:
        subprocess.run(["nm-online", "-s", "-q", "-t", str(NM_STARTUP_TIMEOUT)], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass
    deadline = time.monotonic() + ACTIVATING_WAIT
    while True:
        state = _device_state(device)
        if state is None or not 40 <= state < 100 or time.monotonic() >= deadline:
            return
        _sleep(1)


def network_unchanged(p: Dict[str, object], nic: str) -> bool:
    """CONNECTION already has the plan's settings and is the connection active on the device.

    Activating a profile again makes NetworkManager set the device's addresses afresh, which
    drops every address it didn't configure: dciab services' DNS service IPs, added at boot by
    dciab-services-addresses.service (#81). Any doubt (a property nmcli can't show, a value
    written differently) counts as changed, and the profile is applied as before."""
    want = _wanted_profile(p, nic)
    device = nic if p["vlan"] is None else f"vlan{p['vlan']}"
    settle(device)
    if _active_connection(device) != CONNECTION:
        return False
    out = subprocess.run(["nmcli", "-e", "no", "-t", "-f", ",".join(want), "connection", "show", CONNECTION],
                         check=False, capture_output=True, text=True)
    if out.returncode != 0:
        return False
    have = {}
    for line in (getattr(out, "stdout", "") or "").splitlines():
        key, sep, value = line.partition(":")
        if sep:
            have[key] = value
    return all(k in have and _norm(have[k]) == _norm(v) for k, v in want.items())


def apply_network(p: Dict[str, object]) -> bool:
    """Bring CONNECTION to the plan; False when it already matched and was left alone."""
    match = p["match"]
    nic = match["name"] if "name" in match else _nic_by_mac(match["mac"])  # type: ignore[index]
    if network_unchanged(p, nic):
        return False
    staged = CONNECTION + "-new"
    subprocess.run(["nmcli", "connection", "delete", staged], check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ip4 = ["ipv4.method", "manual", "ipv4.addresses", str(p["address"]),
           "ipv4.gateway", str(p["gateway"]), "ipv4.dns", ",".join(p["dns"]),  # type: ignore[arg-type]
           "ipv4.dns-search", str(p["dnsSearch"]), "ipv4.ignore-auto-dns", "yes", "ipv6.method", "disabled"]
    if p["vlan"] is None:
        _run("nmcli", "connection", "add", "type", "ethernet", "con-name", staged,
             "ifname", nic, "connection.autoconnect", "yes", *ip4)
    else:
        # A short name: "<nic>.<id>" can pass Linux's 15-character limit.
        _run("nmcli", "connection", "add", "type", "vlan", "con-name", staged,
             "ifname", f"vlan{p['vlan']}", "vlan.parent", nic, "vlan.id", str(p["vlan"]),
             "connection.autoconnect", "yes", *ip4)
    # Bring the new profile up before removing the old one, so a rejected change keeps
    # the working connection. That's the connection active on the device now: CONNECTION
    # after an earlier run, the installer's own profile at the first boot.
    working = _active_connection(nic if p["vlan"] is None else f"vlan{p['vlan']}") or \
        _active_connection(nic) or CONNECTION
    try:
        _run("nmcli", "connection", "up", staged)
    except subprocess.CalledProcessError:
        subprocess.run(["nmcli", "connection", "delete", staged], check=False)
        subprocess.run(["nmcli", "connection", "up", working], check=False)
        raise
    subprocess.run(["nmcli", "connection", "delete", CONNECTION], check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _run("nmcli", "connection", "modify", staged, "connection.id", CONNECTION)
    return True


def main(argv: Optional[List[str]] = None) -> int:
    import yaml

    from dciab_state import StateMigrationError

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("config", nargs="?", help="path to dciab.yaml (default: SITE/dciab.yaml)")
    ap.add_argument("--usb", help="the stick's data partition; its dciab.yaml and secrets/ are copied to --site")
    ap.add_argument("--site", default="/var/lib/dciab/site", help="where the appliance keeps its copy of the config")
    ap.add_argument("--print", action="store_true", help="show the plans; change nothing")
    args = ap.parse_args(argv)
    say = lambda msg: print(f"dciab-bootstrap-setup: {msg}", file=sys.stderr)  # noqa: E731

    usb_config = os.path.join(args.usb, "dciab.yaml") if args.usb else None
    if args.print and args.config is None and usb_config and os.path.isfile(usb_config):
        args.config = usb_config  # a dry run shows what the stick's config would do
    elif args.usb and not args.print:
        try:
            if sync_site(args.usb, args.site):
                say(f"copied dciab.yaml and secrets/ from {args.usb} to {args.site}")
            else:
                say(f"no dciab.yaml on {args.usb}; using the copy in {args.site}")
        except StateMigrationError as exc:
            say(f"{exc}; the config wasn't copied, nothing changed. Then reboot.")
            return 1
        except OSError as exc:
            # Applying the older copy would silently ignore the operator's change.
            say(f"couldn't copy the config from {args.usb}: {exc}; nothing changed. Fix the stick and reboot.")
            return 1
    if args.config is None:
        args.config = os.path.join(args.site, "dciab.yaml")

    try:
        with open(args.config, encoding="utf-8") as fh:
            doc = yaml.safe_load(fh)
    except (OSError, yaml.YAMLError) as exc:
        say(str(exc))
        return 1

    status = 0
    try:
        admins = plan_admins(doc)
    except (ConfigError, KeyError, TypeError) as exc:
        say(f"no admin logins: {exc}")
        admins, status = [], 1
    try:
        network: Optional[Dict[str, object]] = plan_network(doc)
    except (ConfigError, ValueError) as exc:
        say(f"network not configured: {exc}")
        network, status = None, 1

    if args.print:
        print(json.dumps({"admins": admins, "network": network}, indent=2))
        return status

    try:
        if admins:
            apply_admins(admins)
            say("admin logins: " + ", ".join(str(a["username"]) for a in admins))
        if network is not None:
            from dciab_validate import cli

            # The full validation report, for the console.
            cli.main([args.config, "--root", os.environ.get("DCIAB_ROOT", "/usr/share/dciab")])
            blocking = blocking_errors(args.config)
            if blocking:
                say("network not configured, because dciab validate reports:\n  " + "\n  ".join(blocking))
                return 1
            if apply_network(network):
                say(f"{network['address']} on {network['match']}")
            else:
                say(f"{network['address']} on {network['match']}: unchanged, connection {CONNECTION} left up as it is")
    except (ConfigError, OSError, subprocess.CalledProcessError) as exc:
        say(str(exc))
        return 1
    return status


if __name__ == "__main__":
    sys.exit(main())
