"""dciab media: target checks, the copy (idempotent, checked), --print and the guards."""

import collections
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

from dciab_archive import verify as verify_mod  # noqa: E402
from dciab_media import cli  # noqa: E402

Usage = collections.namedtuple("Usage", "total used free")


def make_archive(base: Path, version="1.2.3", extra=None) -> Path:
    src = base / "usb" / f"dciab-{version}"
    files = {
        "dciab": b"#!/usr/bin/env bash\necho dciab\n",
        "VERSION": f"{version}\n".encode(),
        "lib/x.py": b"print('x')\n",
        "payload/SHA256SUMS": b"",
        "payload/images/blob": b"B" * 4096,
        "payload/isos/installer.iso": b"ISO" * 100,
        **(extra or {}),
    }
    for rel, data in files.items():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_bytes(data)
    (src / "dciab").chmod(0o755)
    sums = {rel: verify_mod.sha256_file(src / rel) for rel in files}
    (src / "MANIFEST").write_text(verify_mod.manifest_text(sums))
    return src


def write_config(base: Path, work: Path) -> Path:
    cfg = base / "dciab.yaml"
    cfg.write_text(yaml.safe_dump({"spec": {"bootstrap": {"workDisk": {"path": str(work)}}}}))
    return cfg


@pytest.fixture
def site(tmp_path, monkeypatch):
    src = make_archive(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    cfg = write_config(tmp_path, work)
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    monkeypatch.setattr(cli, "HOST_LOCK", tmp_path / "lock" / "dciab-media.lock")
    monkeypatch.setattr(cli, "read_mounts", lambda: "/dev/sda1 / xfs rw 0 0\n")
    # podman already on the work disk: the storage step changes nothing.
    monkeypatch.setattr(cli, "current_graphroot", lambda runner=None: str(work / "containers"))
    locks = tmp_path / "run-lock"
    locks.mkdir()
    monkeypatch.setattr(cli, "HOST_STEP_LOCKS", (locks / "dciab-seed.lock", locks / "dciab-services.lock"))
    return src, work, cfg


def args(src, cfg, *extra):
    return [str(cfg), "--root", str(src), "--checksums-only", *extra]


def test_copy_verify_and_rerun(site, capsys):
    src, work, cfg = site
    assert cli.main(args(src, cfg)) == 0
    dest = work / "dciab-1.2.3"
    assert (dest / "payload/images/blob").read_bytes() == b"B" * 4096
    assert (dest / "dciab").stat().st_mode & 0o777 == 0o755
    assert (work / "isos/installer.iso").read_bytes() == b"ISO" * 100
    assert verify_mod.verify_dir(dest, None) == []
    out = capsys.readouterr().out
    assert "copied 7 files" in out and f"{dest}/dciab seed {cfg} --state {work}/state" in out
    assert not list(work.rglob("*" + cli.TMP_SUFFIX))

    # A rerun copies nothing.
    mtimes = {p: p.stat().st_mtime_ns for p in dest.rglob("*") if p.is_file()}
    assert cli.main(args(src, cfg)) == 0
    out = capsys.readouterr().out
    assert "copy\n  unchanged" in out
    assert mtimes == {p: p.stat().st_mtime_ns for p in dest.rglob("*") if p.is_file()}


def test_damaged_copy_is_replaced(site):
    src, work, cfg = site
    assert cli.main(args(src, cfg)) == 0
    blob = work / "dciab-1.2.3/payload/images/blob"
    blob.write_bytes(b"C" * 4096)  # same size, wrong content
    plan = cli.make_plan(src, work)
    assert plan.to_copy == ["payload/images/blob"]
    assert cli.main(args(src, cfg)) == 0
    assert blob.read_bytes() == b"B" * 4096


def test_damaged_source_refused(site, capsys):
    src, work, cfg = site
    (src / "lib/x.py").write_bytes(b"print('y')\n")  # same size, no longer the MANIFEST's sha256
    assert cli.main(args(src, cfg)) == 1
    assert "doesn't match MANIFEST" in capsys.readouterr().err
    assert not (work / "dciab-1.2.3/lib/x.py").exists()
    assert not list(work.rglob("*" + cli.TMP_SUFFIX))


def test_verify_refuses_extra_file_in_copy(site, capsys):
    src, work, cfg = site
    assert cli.main(args(src, cfg, "--until", "copy")) == 0
    (work / "dciab-1.2.3/lib/planted.py").write_text("x")
    assert cli.main(args(src, cfg)) == 1
    err = capsys.readouterr().err
    assert "does NOT match" in err and "planted.py" in err


def test_print_changes_nothing(site, capsys, monkeypatch):
    src, work, cfg = site
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)  # --print needs no root
    assert cli.main(args(src, cfg, "--print")) == 0
    out = capsys.readouterr().out
    assert f"source:  {src}" in out and f"target:  {work / 'dciab-1.2.3'}" in out
    assert "copy:    7 of 7 files" in out and "run --print as root" in out
    assert list(work.iterdir()) == []
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    assert cli.main(args(src, cfg, "--print")) == 0
    assert "storage: unchanged" in capsys.readouterr().out
    assert list(work.iterdir()) == []


def test_print_shows_storage_change(site, capsys, monkeypatch):
    src, work, cfg = site
    monkeypatch.setattr(cli, "current_graphroot", lambda runner=None: "/var/lib/containers/storage")
    monkeypatch.setattr(cli, "same_filesystem", lambda a, b: False)     # another disk than the work disk
    assert cli.main(args(src, cfg, "--print")) == 0
    assert f"graphroot {work / 'containers'}" in capsys.readouterr().out


def test_non_root_refused(site, capsys, monkeypatch):
    src, work, cfg = site
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)
    assert cli.main(args(src, cfg)) == 2
    assert "run as root" in capsys.readouterr().err
    assert list(work.iterdir()) == []


def test_insufficient_space_refused(site, capsys, monkeypatch):
    src, work, cfg = site
    monkeypatch.setattr(cli.shutil, "disk_usage", lambda p: Usage(10 * cli.GiB, 9 * cli.GiB, cli.GiB))
    assert cli.main(args(src, cfg)) == 1
    assert "needs 2.0 GiB" in capsys.readouterr().err
    assert not (work / "dciab-1.2.3").exists()


def test_network_filesystem_refused(site):
    src, work, cfg = site
    mounts = f"/dev/sda1 / xfs rw 0 0\nnas:/x {work} nfs4 rw 0 0\n"
    with pytest.raises(cli.MediaError, match="nfs4"):
        cli.resolve_target(yaml.safe_load(cfg.read_text()), mounts)


def test_missing_path_refused(tmp_path):
    doc = {"spec": {"bootstrap": {"workDisk": {"path": str(tmp_path / "nope")}}}}
    with pytest.raises(cli.MediaError, match="not an existing directory"):
        cli.resolve_target(doc, "/dev/sda1 / xfs rw 0 0\n")


def test_disk_mode_requires_root_on_matching_disk(tmp_path, monkeypatch):
    base = tmp_path / "var-lib-dciab"
    base.mkdir()
    monkeypatch.setattr(cli, "WORK_DIR_APPLIANCE", base / "work")
    doc = {"spec": {"bootstrap": {"workDisk": {"disk": {"serialNumber": "S1"}}}}}
    disks = [{"name": "sda", "path": "/dev/sda", "size": 1 << 40, "rotational": False, "serialNumber": "S1",
              "model": "", "vendor": "", "wwn": "", "hctl": "", "isDciabStick": False},
             {"name": "sdb", "path": "/dev/sdb", "size": 1 << 40, "rotational": False, "serialNumber": "S2",
              "model": "", "vendor": "", "wwn": "", "hctl": "", "isDciabStick": False}]

    def lsblk(disk):
        def runner(cmd):
            tree = {"blockdevices": [{"path": "/dev/mapper/rl-root", "type": "lvm",
                                      "children": [{"path": disk + "3", "type": "part",
                                                    "children": [{"path": disk, "type": "disk"}]}]}]}
            return subprocess.CompletedProcess(cmd, 0, json.dumps(tree), "")
        return runner

    mounts = "/dev/mapper/rl-root / xfs rw 0 0\n"
    assert cli.resolve_target(doc, mounts, lsblk("/dev/sda"), lambda: disks) == base / "work"
    with pytest.raises(cli.MediaError, match="doesn't partition"):
        cli.resolve_target(doc, mounts, lsblk("/dev/sdb"), lambda: disks)
    with pytest.raises(cli.MediaError, match="matches no disk"):
        cli.resolve_target({"spec": {"bootstrap": {"workDisk": {"disk": {"serialNumber": "X"}}}}},
                           mounts, lsblk("/dev/sda"), lambda: disks)


def test_storage_refused_while_containers_run(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "same_filesystem", lambda a, b: False)
    calls = []

    def runner(cmd):
        calls.append(cmd)
        out = "/var/lib/containers/storage" if cmd[1] == "info" else "abc123\n"
        return subprocess.CompletedProcess(cmd, 0, out, "")

    with pytest.raises(cli.MediaError, match="containers are running"):
        cli.set_storage(tmp_path / "containers", runner, tmp_path / "conf.d/50.conf")
    assert not (tmp_path / "conf.d").exists()


def test_storage_dropin_written(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "same_filesystem", lambda a, b: False)
    graphroot = tmp_path / "containers"
    dropin = tmp_path / "conf.d/50.conf"
    state = {"root": "/var/lib/containers/storage"}

    def runner(cmd):
        if cmd[:2] == ["podman", "info"]:
            if dropin.is_file():
                state["root"] = str(graphroot)
            return subprocess.CompletedProcess(cmd, 0, state["root"], "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    assert cli.set_storage(graphroot, runner, dropin) is True
    assert f'graphroot = "{graphroot}"' in dropin.read_text()
    assert cli.set_storage(graphroot, runner, dropin) is False


def test_mount_of_longest_prefix():
    text = "/dev/sda1 / xfs rw 0 0\n/dev/sdb1 /data ext4 rw 0 0\n/dev/sdc1 /data2 xfs rw 0 0\n"
    assert cli.mount_of(Path("/data/work"), text)["source"] == "/dev/sdb1"
    assert cli.mount_of(Path("/data2"), text)["source"] == "/dev/sdc1"
    assert cli.mount_of(Path("/srv"), text)["source"] == "/dev/sda1"


def test_key_or_checksums_only_required(site, capsys):
    src, work, cfg = site
    with pytest.raises(SystemExit):
        cli.main([str(cfg), "--root", str(src)])
    assert list(work.iterdir()) == []


def test_mode_change_repaired(site):
    src, work, cfg = site
    assert cli.main(args(src, cfg)) == 0
    (work / "dciab-1.2.3/dciab").chmod(0o644)
    assert cli.main(args(src, cfg)) == 0
    assert (work / "dciab-1.2.3/dciab").stat().st_mode & 0o777 == 0o755


def test_modes_come_from_content_not_the_stick(site):
    """#442: a stick's exFAT partition shows every file as 0600 (the appliance's fmask=0177).
    The copy gets the archive's modes: programs 0755, everything else 0644; a rerun keeps it."""
    src, work, cfg = site
    (src / "payload/bin").mkdir(parents=True)
    (src / "payload/bin/oras").write_bytes(b"\x7fELF" + b"\0" * 60)
    sums = {str(p.relative_to(src)): verify_mod.sha256_file(p) for p in src.rglob("*")
            if p.is_file() and p.name != "MANIFEST"}
    (src / "MANIFEST").write_text(verify_mod.manifest_text(sums))
    for p in src.rglob("*"):
        if p.is_file():
            p.chmod(0o600)
    assert cli.main(args(src, cfg)) == 0
    dest = work / "dciab-1.2.3"
    mode = lambda rel: (dest / rel).stat().st_mode & 0o777  # noqa: E731
    assert mode("dciab") == mode("payload/bin/oras") == 0o755
    assert mode("lib/x.py") == mode("VERSION") == mode("MANIFEST") == 0o644
    assert cli.main(args(src, cfg)) == 0
    assert mode("dciab") == 0o755


def test_site_iso_with_same_name_kept(site, capsys):
    src, work, cfg = site
    (work / "isos").mkdir()
    (work / "isos/installer.iso").write_bytes(b"site's own")
    assert cli.main(args(src, cfg)) == 1
    assert "differs from the archive" in capsys.readouterr().err
    assert (work / "isos/installer.iso").read_bytes() == b"site's own"


def test_symlinked_dir_in_copy_refused(site, tmp_path):
    src, work, cfg = site
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (work / "dciab-1.2.3").mkdir()
    (work / "dciab-1.2.3/lib").symlink_to(elsewhere)
    assert cli.main(args(src, cfg)) == 1
    assert list(elsewhere.iterdir()) == []


def test_printed_commands_are_quoted(tmp_path):
    lines = cli.next_commands(Path("/w/dciab-1"), Path("/a b/dciab.yaml"), Path("/w"))
    assert "'/a b/dciab.yaml'" in lines[1]


def test_on_the_appliance_the_printed_commands_need_no_paths(tmp_path, monkeypatch):
    # The appliance's dciab finds the config, the state, the ISOs and the copy itself, once
    # <work>/current names the copy.
    work, site = tmp_path / "work", tmp_path / "site"
    (work / "dciab-1" / "lib" / "dciab_state").mkdir(parents=True)
    (work / "dciab-1" / "lib" / "dciab_state" / "__init__.py").write_text("def default_config(prog): ...\n")
    site.mkdir()
    monkeypatch.setattr(cli, "WORK_DIR_APPLIANCE", work)
    monkeypatch.setattr(cli, "SITE", site)
    full = cli.next_commands(work / "dciab-1", site / "dciab.yaml", work)
    assert "--state" in full[0]   # no current link yet: the copy and its paths, spelled out
    cli.point_current(work, work / "dciab-1")
    lines = cli.next_commands(work / "dciab-1", site / "dciab.yaml", work)
    assert [line.split("#")[0].split() for line in lines] == [
        ["sudo", "dciab", step] for step in ("services", "hypervisors", "templates", "seed", "mgmt")]
    # Another config in the site folder isn't the default: spell it out.
    assert "--state" in " ".join(cli.next_commands(work / "dciab-1", site / "other.yaml", work))
    # An archive older than this dciab: its steps don't default the config, so spell it out.
    (work / "dciab-1" / "lib" / "dciab_state" / "__init__.py").write_text("")
    assert "--state" in cli.next_commands(work / "dciab-1", site / "dciab.yaml", work)[0]


def test_elsewhere_the_printed_commands_name_the_copy_state_and_isos():
    lines = cli.next_commands(Path("/w/dciab-1"), Path("/c/dciab.yaml"), Path("/w"))
    hv = next(line for line in lines if " hypervisors " in line)
    assert hv.split("#")[0].split() == ["/w/dciab-1/dciab", "hypervisors", "/c/dciab.yaml",
                                        "--state", "/w/state", "--isos", "/w/isos"]


def test_current_names_the_verified_copy_and_is_replaced_atomically(tmp_path):
    (tmp_path / "dciab-1").mkdir()
    (tmp_path / "dciab-2").mkdir()
    cli.point_current(tmp_path, tmp_path / "dciab-1")
    assert os.readlink(tmp_path / "current") == "dciab-1"
    cli.point_current(tmp_path, tmp_path / "dciab-2")
    assert os.readlink(tmp_path / "current") == "dciab-2"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["current", "dciab-1", "dciab-2"]


def appliance_site(tmp_path):
    # The appliance layout sync_site makes: `site` links to a versioned folder beside it.
    versioned = tmp_path / ".site-abc123"
    versioned.mkdir()
    (versioned / "dciab.yaml").write_text("spec: {}\n")
    site = tmp_path / "site"
    site.symlink_to(versioned.name)
    return site, versioned


@pytest.mark.parametrize("via", ["site", "versioned", "cwd"])
def test_config_printed_by_the_stable_site_path(tmp_path, monkeypatch, via):
    # The next boot's sync replaces the versioned folder: printed commands must name `site`.
    site, versioned = appliance_site(tmp_path)
    if via == "cwd":
        monkeypatch.chdir(site)  # the kernel reports the resolved folder as the cwd
        given = "dciab.yaml"
    else:
        given = str((site if via == "site" else versioned) / "dciab.yaml")
    assert cli.stable_config(given, site) == site / "dciab.yaml"


def test_config_outside_the_site_keeps_its_path(tmp_path):
    site, _ = appliance_site(tmp_path)
    assert cli.stable_config(str(tmp_path / "x.yaml"), site) == tmp_path / "x.yaml"
    assert cli.stable_config(str(tmp_path / "x.yaml"), tmp_path / "no-site") == tmp_path / "x.yaml"


def test_run_prints_the_site_path(site, capsys, monkeypatch, tmp_path):
    src, work, _ = site
    link, versioned = appliance_site(tmp_path)
    write_config(versioned, work)
    monkeypatch.setattr(cli, "SITE", link)
    assert cli.main(args(src, versioned / "dciab.yaml")) == 0
    out = capsys.readouterr().out
    assert f" seed {link / 'dciab.yaml'} --state" in out and versioned.name not in out


def test_unusable_graphroot_refused():
    with pytest.raises(cli.MediaError, match="quotes"):
        cli.dropin_text(Path('/x"\n[storage.options]'))


def test_malformed_workdisk():
    with pytest.raises(cli.MediaError, match="mapping"):
        cli.resolve_target({"spec": {"bootstrap": {"workDisk": None}}}, "/dev/sda1 / xfs rw 0 0\n")


def test_storage_already_on_the_work_disk_stays(tmp_path):
    """The appliance: root's default storage is on the work disk's filesystem, so the storage
    step changes nothing (no drop-in, no SELinux relabel)."""
    current = tmp_path / "var-lib-containers-storage"
    current.mkdir()
    dropin = tmp_path / "conf.d/50.conf"
    calls = []

    def runner(cmd):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, str(current), "")

    graphroot = tmp_path / "work" / "containers"                         # same filesystem as current
    assert cli.storage_change(graphroot, runner, dropin) is None
    assert cli.set_storage(graphroot, runner, dropin) is False
    assert not dropin.exists() and not any(c[0] == "semanage" for c in calls)


def test_a_new_graphroot_gets_the_default_graphroots_labels(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "same_filesystem", lambda a, b: False)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0))
    graphroot, dropin = tmp_path / "containers", tmp_path / "conf.d/50.conf"
    calls = []

    def runner(cmd):
        calls.append(cmd)
        if cmd[:2] == ["podman", "info"]:
            return subprocess.CompletedProcess(cmd, 0, str(graphroot) if dropin.is_file() else "/x", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    assert cli.set_storage(graphroot, runner, dropin) is True
    assert ["semanage", "fcontext", "-a", "-e", "/var/lib/containers/storage", str(graphroot)] in calls


BOOTC_LISTING = """SELinux fcontext                                   type               Context

/.*                                                all files          system_u:object_r:default_t:s0

SELinux Distribution fcontext Equivalence

/var/mnt = /mnt
/var/home = /home
/var/roothome = /root

SELinux Local fcontext Equivalence

/mnt/old/containers = /var/lib/containers/storage
"""


def test_fcontext_equivalences_reads_both_kinds_without_the_headings():
    rules = cli.fcontext_equivalences(BOOTC_LISTING.replace("SELinux Distribution fcontext Equivalence",
                                                            "SELinux Distribution-Äquivalenz"))
    assert rules == {"/var/mnt": "/mnt", "/var/home": "/home", "/var/roothome": "/root",
                     "/mnt/old/containers": "/var/lib/containers/storage"}


def test_selinux_alias_finds_the_alias_a_path_sits_under():
    rules = cli.fcontext_equivalences(BOOTC_LISTING + "/var/mnt/deep = /srv/deep\n")
    assert cli.selinux_alias("/var/mnt/dciab-alt-work/containers", rules) == "/var/mnt"
    assert cli.selinux_alias("/var/mnt/deep/containers", rules) == "/var/mnt/deep"   # the longest
    assert cli.selinux_alias("/var/mnt", rules) == "/var/mnt"
    assert cli.selinux_alias("/var/mntx/containers", rules) is None
    assert cli.selinux_alias("/var/lib/dciab-alt-work/containers", rules) is None
    assert cli.selinux_alias("/var/mnt/", {"/": "/x"}) is None
    # An earlier run's own rule is no alias for the same path; a path under it is.
    assert cli.selinux_alias("/mnt/old/containers", rules) is None
    assert cli.selinux_alias("/mnt/old/containers/x", rules) == "/mnt/old/containers"


def _selinux_storage_run(tmp_path, monkeypatch, graphroot, listing):
    dropin = tmp_path / "conf.d/50.conf"
    dropin.parent.mkdir(parents=True)
    monkeypatch.setattr(cli, "same_filesystem", lambda a, b: False)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0))
    calls = []

    def runner(cmd):
        calls.append(cmd)
        if cmd[:2] == ["podman", "info"]:
            return subprocess.CompletedProcess(cmd, 0, str(graphroot) if dropin.is_file() else "/x", "")
        if cmd[:3] == ["semanage", "fcontext", "-l"]:
            return subprocess.CompletedProcess(cmd, 0, listing, "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    return calls, lambda: cli.set_storage(graphroot, runner, dropin), dropin


def test_storage_under_an_selinux_alias_is_refused_before_anything_changes(tmp_path, monkeypatch):
    graphroot = tmp_path / "containers"
    listing = BOOTC_LISTING + f"{tmp_path} = /mnt\n"
    calls, move, dropin = _selinux_storage_run(tmp_path, monkeypatch, graphroot, listing)
    with pytest.raises(cli.MediaError, match=r"SELinux treats .* as /mnt.*under /var/lib"):
        move()
    assert not graphroot.exists() and not dropin.exists()
    assert not any(c[:4] == ["semanage", "fcontext", "-a", "-e"] or c[0] == "restorecon" for c in calls)


def test_an_existing_rule_for_the_graphroot_is_not_added_again(tmp_path, monkeypatch):
    graphroot = tmp_path / "containers"
    listing = BOOTC_LISTING + f"{graphroot} = /var/lib/containers/storage\n"
    calls, move, _ = _selinux_storage_run(tmp_path, monkeypatch, graphroot, listing)
    assert move() is True
    assert not any(c[:4] == ["semanage", "fcontext", "-a", "-e"] for c in calls)
    assert ["restorecon", "-R", str(graphroot)] in calls
