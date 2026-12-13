"""On the bootstrap appliance the steps need no paths: the config is the site copy, the state
and the ISOs are on the work disk, and once dciab media has verified the archive its copy runs."""
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WRAPPER = ROOT / "images/bootstrap-bootc/rootfs/usr/bin/dciab"


def run(args, site=None):
    env = {"PATH": os.environ["PATH"]}
    if site:
        env["DCIAB_TEST_SITE"] = str(site)
    return subprocess.run([str(ROOT / "dciab"), *args], capture_output=True, text=True, env=env)


@pytest.fixture
def site(tmp_path):
    s = tmp_path / "site"
    s.mkdir()
    (s / "dciab.yaml").write_text((ROOT / "examples/proxmox.yaml").read_text())
    return s


def test_a_step_without_a_config_reads_the_site_copy(site):
    default = run(["validate", "--output", "json"], site)
    explicit = run(["validate", str(site / "dciab.yaml"), "--output", "json"])
    assert default.returncode == explicit.returncode and default.stdout == explicit.stdout


def test_options_before_a_given_config_still_work(site, tmp_path):
    other = tmp_path / "other.yaml"
    other.write_text((ROOT / "examples/vsphere.yaml").read_text())
    r = run(["validate", "--output", "json", str(other)], site)
    assert r.stdout == run(["validate", str(other), "--output", "json"]).stdout


@pytest.mark.parametrize("cmd", ["validate", "seed", "status", "templates", "hypervisors", "media",
                                 "services", "mgmt"])
def test_without_a_site_copy_the_config_stays_required(tmp_path, cmd):
    r = run([cmd, *(["--checksums-only"] if cmd == "media" else [])], tmp_path / "missing")
    assert r.returncode == 2 and "give the config file" in r.stderr, (cmd, r.stderr)


def test_a_root_only_site_copy_says_to_use_sudo(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root reads a root-only folder")
    s = tmp_path / "site"
    s.mkdir()
    s.chmod(0o700)
    os.chmod(s, 0o000)
    try:
        r = run(["validate"], s)
    finally:
        os.chmod(s, 0o700)
    assert r.returncode == 2 and "run it with sudo" in r.stderr


def test_help_is_help(site):
    assert run(["seed", "--help"], site).stdout.startswith("usage: dciab seed")


def _copy(tmp_path, mode=0o755):
    fake = tmp_path / "work/dciab-9/dciab"
    fake.parent.mkdir(parents=True)
    (tmp_path / "work").chmod(0o755)
    fake.write_text('#!/bin/bash\necho "copy $*"\n')
    fake.chmod(mode)
    return fake


def wrapper(tmp_path, *args):
    """The appliance's wrapper, with the image's dciab swapped for a stub that says so."""
    if os.geteuid() != 0:
        pytest.skip("the appliance runs only a root-owned copy")
    image = tmp_path / "image-dciab"
    image.write_text('#!/bin/bash\necho "image $*"\n')
    image.chmod(0o755)
    script = tmp_path / "wrapper"
    text = WRAPPER.read_text()
    assert "image=/usr/share/dciab/dciab\n" in text
    script.write_text(text.replace("image=/usr/share/dciab/dciab\n", f"image={image}\n"))
    return subprocess.run(["bash", str(script), *args], capture_output=True, text=True,
                          env={"PATH": os.environ["PATH"], "DCIAB_TEST_WORK": str(tmp_path / "work")})


def test_the_appliance_runs_the_verified_copy_once_media_named_it(tmp_path):
    _copy(tmp_path)
    assert wrapper(tmp_path, "seed").stdout == "image seed\n"   # no <work>/current yet
    os.symlink("dciab-9", tmp_path / "work/current")
    assert wrapper(tmp_path, "seed", "--print").stdout == "copy seed --print\n"
    for args in (["media"], ["verify-archive"], ["help"], ["-h"], []):
        r = wrapper(tmp_path, *args)
        assert r.returncode == 0 and r.stdout == f"image {' '.join(args)}\n", args


def test_the_appliance_refuses_a_copy_others_can_write(tmp_path):
    fake = _copy(tmp_path)
    os.symlink("dciab-9", tmp_path / "work/current")
    for loosen in (fake, fake.parent, tmp_path / "work"):   # the work folder too: else the link could be swapped
        loosen.chmod(0o777)
        r = wrapper(tmp_path, "seed")
        assert r.stdout == "image seed\n" and "isn't root's alone" in r.stderr, loosen
        loosen.chmod(0o755)


def test_services_finds_the_appliance_isos_without_flags(tmp_path, monkeypatch):
    import sys
    sys.path.insert(0, str(ROOT / "lib"))
    import dciab_state
    from dciab_services import cli
    s = tmp_path / "site"
    s.mkdir()
    monkeypatch.setattr(dciab_state, "SITE", s)
    doc = yaml.safe_load((ROOT / "examples/proxmox-bare.yaml").read_text())
    doc["spec"]["bootstrap"]["workDisk"].pop("path", None)
    state = dciab_state.site_state(s)
    assert cli.default_isos(doc, state) == tmp_path / "work" / "isos"
    assert cli.default_isos(doc, tmp_path / "elsewhere") == tmp_path / "elsewhere" / "isos"
    doc["spec"]["bootstrap"]["workDisk"]["path"] = "/srv/w"
    assert cli.default_isos(doc, state) == Path("/srv/w/isos")


def test_a_closed_folder_above_the_site_still_says_to_use_sudo(tmp_path, monkeypatch):
    import sys
    sys.path.insert(0, str(ROOT / "lib"))
    import dciab_state

    class Closed(type(tmp_path)):
        def exists(self, *a, **k):
            raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(dciab_state, "SITE", Closed(tmp_path / "site"))
    with pytest.raises(SystemExit) as e:
        dciab_state.default_config("dciab seed")
    assert e.value.code == 2
