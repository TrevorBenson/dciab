"""dciab up: the steps a site needs, in order, stopping at the first that fails."""
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

from dciab_up import cli  # noqa: E402


def doc(name):
    return yaml.safe_load((ROOT / "examples" / name).read_text())


def test_each_site_runs_only_the_steps_it_needs():
    assert cli.needed(doc("proxmox-bare.yaml")) == ["validate", "services", "hypervisors", "templates", "seed", "mgmt"]
    assert cli.needed(doc("proxmox.yaml")) == ["validate", "templates", "seed", "mgmt"]
    assert cli.needed(doc("vsphere.yaml")) == ["validate", "seed", "mgmt"]


@pytest.fixture
def copy(tmp_path):
    """A fake media copy: its dciab logs each step and fails the one named in FAIL."""
    work = tmp_path / "work"
    root = work / "dciab-1"
    root.mkdir(parents=True)
    (root / "dciab").write_text('#!/bin/bash\necho "$*" >> "$LOG"\n[[ "$1" == "$FAIL" ]] && exit 3\nexit 0\n')
    (root / "dciab").chmod(0o755)
    cfg = tmp_path / "dciab.yaml"
    d = doc("proxmox-bare.yaml")
    d["spec"]["bootstrap"]["workDisk"] = {"path": str(work)}
    cfg.write_text(yaml.safe_dump(d))
    return root, cfg, tmp_path / "log"


def up(root, cfg, log, *extra, fail=""):
    env = {**os.environ, "LOG": str(log), "FAIL": fail}
    return subprocess.run([sys.executable, "-m", "dciab_up", "--root", str(root), str(cfg), *extra],
                          capture_output=True, text=True, env={**env, "PYTHONPATH": str(ROOT / "lib")})


def test_runs_every_step_in_order(copy):
    root, cfg, log = copy
    r = up(root, cfg, log, "--age-identity", "/k", "--reinstall", "pve1")
    assert r.returncode == 0, r.stderr
    lines = log.read_text().splitlines()
    assert [line.split()[0] for line in lines] == ["validate", "services", "hypervisors", "templates", "seed", "mgmt"]
    assert lines[0] == f"validate {cfg} --live"
    assert lines[2] == f"hypervisors {cfg} --age-identity /k --reinstall pve1"
    assert lines[5] == f"mgmt {cfg}"


def test_stops_at_the_first_failure_and_a_rerun_starts_over(copy):
    root, cfg, log = copy
    r = up(root, cfg, log, fail="templates")
    assert r.returncode == 3
    assert "stopped at templates (exit 3)" in r.stderr and "docs/TEMPLATES.md" in r.stderr
    assert [line.split()[0] for line in log.read_text().splitlines()] == ["validate", "services", "hypervisors", "templates"]
    log.unlink()
    assert up(root, cfg, log).returncode == 0   # fixed: the whole list again, the finished steps idempotent
    assert len(log.read_text().splitlines()) == 6


def test_print_and_until(copy):
    root, cfg, log = copy
    r = up(root, cfg, log, "--print", "--until", "seed")
    assert r.returncode == 0
    lines = log.read_text().splitlines()
    assert lines == [f"validate {cfg} --live", f"services {cfg} --print", f"hypervisors {cfg} --print",
                     f"templates {cfg} --print"]
    assert f"would run: dciab seed {cfg}" in r.stdout and "mgmt" not in r.stdout.split("seed")[-1]


def test_refuses_to_run_from_anything_but_the_media_copy(copy, tmp_path):
    root, cfg, log = copy
    r = up(ROOT, cfg, log)
    assert r.returncode == 2 and "run dciab media first" in r.stderr and not log.exists()


def test_until_names_a_step_this_site_runs(copy, tmp_path):
    root, cfg, log = copy
    d = doc("vsphere.yaml")
    d["spec"]["bootstrap"]["workDisk"] = {"path": str(root.parent)}
    cfg.write_text(yaml.safe_dump(d))
    r = up(root, cfg, log, "--until", "templates")
    assert r.returncode == 2 and "doesn't run templates" in r.stderr
