"""On the bootstrap appliance the steps need no paths: the config is the site copy, the state
and the ISOs are on the work disk, and once dciab media has verified the archive its copy runs."""
import os
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WRAPPER = ROOT / "images/bootstrap-bootc/rootfs/usr/bin/dciab"


def run(args, **env):
    full = {"PATH": os.environ["PATH"], **env}
    return subprocess.run([str(ROOT / "dciab"), *args], capture_output=True, text=True, env=full)


def test_a_step_without_a_config_reads_the_site_copy(tmp_path):
    site = tmp_path / "dciab.yaml"
    site.write_text((ROOT / "examples/proxmox.yaml").read_text())
    with_default = run(["validate", "--output", "json"], DCIAB_SITE_CONFIG=str(site))
    explicit = run(["validate", str(site), "--output", "json"])
    assert with_default.returncode == explicit.returncode
    assert with_default.stdout == explicit.stdout


def test_without_a_site_copy_the_config_stays_required(tmp_path):
    r = run(["validate"], DCIAB_SITE_CONFIG=str(tmp_path / "missing.yaml"))
    assert r.returncode == 2 and "give the config file" in r.stderr
    # --help still shows help, not a run against the site copy.
    site = tmp_path / "dciab.yaml"
    site.write_text("x: 1\n")
    assert run(["seed", "--help"], DCIAB_SITE_CONFIG=str(site)).stdout.startswith("usage: dciab seed")


def _wrapper(tmp_path, args):
    fake = tmp_path / "work/dciab-9/dciab"
    fake.parent.mkdir(parents=True)
    fake.write_text('#!/bin/bash\necho "copy $*"\n')
    fake.chmod(0o755)
    return subprocess.run(["bash", str(WRAPPER), *args], capture_output=True, text=True,
                          env={"PATH": os.environ["PATH"], "DCIAB_WORK": str(tmp_path / "work")})


def test_the_appliance_runs_the_verified_copy_once_media_named_it(tmp_path):
    r = _wrapper(tmp_path, ["seed"])
    assert "copy" not in r.stdout   # no <work>/current yet: the image's own dciab
    os.symlink("dciab-9", tmp_path / "work/current")
    assert subprocess.run(["bash", str(WRAPPER), "seed", "--print"], capture_output=True, text=True,
                          env={"PATH": os.environ["PATH"], "DCIAB_WORK": str(tmp_path / "work")}).stdout == "copy seed --print\n"
    # media and verify-archive always run from the image: they make and check the copy.
    for cmd in ("media", "verify-archive"):
        r = subprocess.run(["bash", str(WRAPPER), cmd], capture_output=True, text=True,
                           env={"PATH": os.environ["PATH"], "DCIAB_WORK": str(tmp_path / "work")})
        assert "copy" not in r.stdout


def test_services_finds_the_appliance_isos_without_flags(tmp_path, monkeypatch):
    import sys
    sys.path.insert(0, str(ROOT / "lib"))
    import dciab_state
    from dciab_services import cli
    site = tmp_path / "site"
    site.mkdir()
    monkeypatch.setattr(dciab_state, "SITE", site)
    doc = yaml.safe_load((ROOT / "examples/proxmox-bare.yaml").read_text())
    doc["spec"]["bootstrap"]["workDisk"].pop("path", None)
    state = dciab_state.site_state(site)
    assert cli.default_isos(doc, state) == tmp_path / "work" / "isos"
    assert cli.default_isos(doc, tmp_path / "elsewhere") == tmp_path / "elsewhere" / "isos"
    doc["spec"]["bootstrap"]["workDisk"]["path"] = "/srv/w"
    assert cli.default_isos(doc, state) == Path("/srv/w/isos")
