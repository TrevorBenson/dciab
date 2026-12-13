"""Where dciab keeps a site's state: the CA, sealed passwords, kubeconfigs, rendered files.

The default is `.dciab/state` next to the config. The bootstrap appliance is the exception.
There the config is read from /var/lib/dciab/site, and dciab-bootstrap-setup replaces that
directory as a whole on every boot with the stick plugged in
(dciab_bootstrap_host.setup.sync_site). So the appliance keeps its state outside the site, in
/var/lib/dciab/work/state, where replacing the site never touches it. That is the state
folder `dciab media` puts on the work disk and passes as --state in the commands it prints
(dciab_media.cli.WORK_DIR_APPLIANCE), so forgetting --state there uses the same folder.

State that an older dciab left inside the site is moved out once (migrate_legacy).

The appliance-local secrets (site_local): a secret DCiaB generates on the appliance, such as
the CAPMOX token `dciab hypervisors` creates, must not go on the stick (its exFAT partition is
readable on any laptop), and the site copy is replaced at each sync. So it goes in
/var/lib/dciab/site-local/secrets/ (root-only, on the appliance's disk), and every sync puts
those files over the stick's file of the same path in the new site copy.

Install records (read_install) are read here too, so `dciab validate` can tell a Proxmox VE
host that `dciab hypervisors` hasn't installed yet from one it has, and held markers
(read_held) from one it held.

Standard library only: dciab-bootstrap-setup imports it on the appliance at boot. The shell
steps call `python3 -m dciab_state <config>`, so the default lives only here.
"""
import contextlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Optional, Union

# DCIAB_TEST_SITE moves the appliance's site for tests only.
SITE = Path(os.environ.get("DCIAB_TEST_SITE") or "/var/lib/dciab/site")
SITE_CONFIG_NAME = "dciab.yaml"
LEGACY = Path(".dciab") / "state"
LOCAL_SECRETS = "secrets"

PathLike = Union[str, "os.PathLike[str]"]


class StateMigrationError(Exception):
    """State left inside a site couldn't be moved out of it."""


def site_state(site: PathLike) -> Path:
    """The state folder of a sync'd site: work/state beside the `site` link."""
    return Path(os.path.abspath(site)).parent / "work" / "state"


def site_local(site: PathLike) -> Path:
    """The appliance-local overlay of a sync'd site: <site>-local beside the `site` link. Its
    secrets/ replace the stick's files of the same path at every sync (dciab_bootstrap_host)."""
    site = Path(os.path.abspath(site))
    return site.parent / f"{site.name}-local"


@contextlib.contextmanager
def site_lock(site: PathLike):
    """Hold the sync'd site's lock, .<site>.lock beside the `site` link: sync_site holds it while
    it makes and swaps the site copy, post while it writes the CAPMOX token there, so a token
    write never lands in a copy a sync is replacing."""
    import fcntl
    parent, base = os.path.split(os.path.abspath(site).rstrip("/"))
    os.makedirs(parent, exist_ok=True)
    with open(os.path.join(parent, f".{base}.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def synced_site(config: PathLike, site: PathLike = SITE) -> Optional[Path]:
    """`site` when `config` is the sync'd site's copy (the appliance), else None."""
    config_dir = Path(os.path.abspath(config)).parent
    if os.path.exists(site) and os.path.realpath(config_dir) == os.path.realpath(site):
        return Path(site)
    return None


def is_site_copy_folder(folder: PathLike, site: PathLike = SITE) -> bool:
    """True when `folder` is one of the versioned copies a sync makes beside the `site` link
    (.<site>-*, dciab_bootstrap_host.sync_site), whether current or replaced since."""
    site = os.path.abspath(site).rstrip("/")
    parent, base = os.path.split(site)
    for f in {os.path.abspath(folder), os.path.realpath(folder)}:
        up, name = os.path.split(f.rstrip("/"))
        if name.startswith(f".{base}-") and os.path.realpath(up) == os.path.realpath(parent):
            return True
    return False


def site_config(config: PathLike, site: PathLike = SITE) -> Optional[Path]:
    """<site>/<config's name> when `config` is the sync'd site's copy, reached through the `site`
    link or by its resolved path (.<site>-*, which a later sync replaces), else None. Call it
    under site_lock: the link then names the current copy."""
    config_dir = Path(os.path.abspath(config)).parent
    if not os.path.exists(site):
        return None
    if os.path.realpath(config_dir) == os.path.realpath(site) or is_site_copy_folder(config_dir, site):
        return Path(os.path.abspath(site)) / Path(config).name
    return None


def read_install(state: PathLike, name: str) -> Optional[dict]:
    """The install record <state>/installs/<name>.json that `dciab hypervisors` writes, or None
    when there is none. Fails closed: anything at the path that isn't a non-empty JSON object is
    a record of unknown state ({"outcome": "unreadable"}), never "never installed"; so is a path
    that can't be looked at (no permission on the state folder)."""
    return read_record(Path(os.path.abspath(state)) / "installs" / f"{name}.json")


HELD_SUFFIX = ".held"


def read_held(state: PathLike, name: str) -> Optional[dict]:
    """The held marker <state>/installs/<name>.held that `dciab hypervisors` writes for a host it
    held on signs of an existing install (an OS answering, a boot entry that may load one), or
    None. Not an install record: read_install never reads it, so the host stays one DCiaB
    didn't install. Anything at the path counts as held; its JSON ({"outcome": "held", "why",
    "at"}) only says why."""
    path = Path(os.path.abspath(state)) / "installs" / f"{name}{HELD_SUFFIX}"
    try:
        os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return {"outcome": "held", "why": "its held marker can't be read"}
    try:
        marker = json.loads(path.read_text())
    except (ValueError, OSError):
        marker = None
    return marker if isinstance(marker, dict) and marker else {"outcome": "held", "why": "its held marker can't be read"}


def read_record(path: PathLike) -> Optional[dict]:
    """One install record file (read_install)."""
    path = Path(path)
    try:
        os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        # EACCES on the state folder, a file where a folder should be, ...: os.path.lexists says
        # False for these, but a record may well be there. Unknown, never "never installed".
        return {"outcome": "unreadable"}
    try:
        record = json.loads(path.read_text())
    except (ValueError, OSError):
        record = None
    return record if isinstance(record, dict) and record else {"outcome": "unreadable"}


def _replaceable(state: Path) -> bool:
    """`state` is absent or an empty folder (not a link): migrate_legacy puts the legacy state
    there, so find_state reads the legacy state instead."""
    if not os.path.lexists(state):
        return True
    return state.is_dir() and not state.is_symlink() and not any(state.iterdir())


def migrate_legacy(legacy: PathLike, state: PathLike) -> Optional[str]:
    """Move state from `legacy` (inside a site) to `state`. Returns what was done, or None.

    When `state` already holds files, the legacy folder is kept aside next to it instead,
    so nothing is overwritten and nothing is lost. Raises StateMigrationError when the
    move fails."""
    legacy, state = Path(legacy), Path(state)
    if not legacy.is_dir() or legacy.is_symlink():
        return None
    try:
        state.parent.mkdir(parents=True, exist_ok=True)
        if os.path.lexists(state) and _replaceable(state):
            state.rmdir()
        if not os.path.lexists(state):
            shutil.move(str(legacy), str(state))
            state.chmod(0o700)
            return f"moved the state from {legacy} to {state}"
        aside = Path(tempfile.mkdtemp(dir=state.parent, prefix=f"{state.name}.from-site-"))
        aside.rmdir()
        shutil.move(str(legacy), str(aside))
        return (f"{state} already holds state: kept the state found in {legacy} aside in {aside}; "
                f"compare the two and keep the right one")
    except FileNotFoundError:
        if not legacy.exists():
            return None  # another run moved it first
        raise StateMigrationError(f"couldn't move dciab's state from {legacy} to {state}: a folder vanished")
    except OSError as exc:
        raise StateMigrationError(f"couldn't move dciab's state from {legacy} to {state}: {exc}. "
                                  f"Move it there by hand before anything else") from exc


def default_state(config: PathLike, site: PathLike = SITE, migrate: bool = True) -> Path:
    """The state folder for `config` when --state isn't given.

    With migrate=False nothing is changed: state still inside the site is used where it is."""
    config_dir = Path(os.path.abspath(config)).parent
    if migrate and os.path.exists(site) and os.path.realpath(config_dir) == os.path.realpath(site):
        state = site_state(site)
        done = migrate_legacy(Path(os.path.realpath(site)) / LEGACY, state)
        if done:
            print(f"dciab: {done}", file=sys.stderr)
        return state
    return find_state(config, site)


def find_state(config: PathLike, site: PathLike = SITE) -> Path:
    """default_state without changing anything (for reading it, as `dciab validate` does)."""
    config_dir = Path(os.path.abspath(config)).parent
    if os.path.exists(site) and os.path.realpath(config_dir) == os.path.realpath(site):
        state = site_state(site)
        legacy = Path(os.path.realpath(site)) / LEGACY
        try:
            if legacy.is_dir() and not legacy.is_symlink() and _replaceable(state):
                return legacy
        except OSError:
            pass
        return state
    return config_dir / LEGACY


def default_config(prog: str = "dciab") -> str:
    """The config for a step given none: the appliance's site copy, SITE/dciab.yaml. Elsewhere
    there is no default. Exits 2 with what to do when there's none to use."""
    config = SITE / SITE_CONFIG_NAME
    if os.path.isfile(config):   # False, not PermissionError, in a root-only folder (Path.is_file raises on 3.12)
        return str(config)
    try:
        hidden = SITE.exists() and not os.access(SITE, os.R_OK | os.X_OK)
    except PermissionError:
        hidden = True   # a folder above it is closed to this user
    if hidden:
        print(f"{prog}: the site copy of the config ({config}) is root-only: run it with sudo", file=sys.stderr)
    else:
        print(f"{prog}: give the config file, for example: {prog} ./dciab.yaml (only the bootstrap appliance "
              f"has a default: {config})", file=sys.stderr)
    raise SystemExit(2)


def with_default_config(args, prog: str = "dciab"):
    """args, with args.config the site copy (default_config) when the command line gave none."""
    if not args.config:
        args.config = default_config(prog)
    return args
