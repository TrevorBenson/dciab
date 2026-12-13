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
    assert cli.needed(doc("vsphere.yaml")) == ["validate", "seed", "mgmt"]
    # An existing Proxmox VE: templates only with a token of its own (it refuses without one).
    existing = doc("proxmox.yaml")
    assert "templateImport" not in existing["spec"]["platform"]["proxmox"]
    assert cli.needed(existing) == ["validate", "seed", "mgmt"]
    existing["spec"]["platform"]["proxmox"]["templateImport"] = {"credentials": {"tokenID": "t@pve!x"}}
    assert cli.needed(existing) == ["validate", "templates", "seed", "mgmt"]


def test_templates_refuses_without_credentials_where_up_skips_it(tmp_path):
    """needed() and dciab templates agree: where up skips templates, templates would refuse."""
    from dciab_templates import cli as templates
    from dciab_templates.publish import PublishError
    with pytest.raises(PublishError, match="no install record"):
        templates.login_for(doc("proxmox.yaml"), tmp_path)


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
    r = up(root, cfg, log, "--age-identity", "/k")
    assert r.returncode == 0, r.stderr
    lines = log.read_text().splitlines()
    assert [line.split()[0] for line in lines] == ["validate", "services", "hypervisors", "templates", "seed", "mgmt"]
    assert lines[0] == f"validate {cfg}"   # offline: the live checks are their own command, before up
    assert lines[2] == f"hypervisors {cfg} --age-identity /k"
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
    assert lines == [f"validate {cfg}", f"services {cfg} --print", f"hypervisors {cfg} --print"]
    assert f"would run: dciab templates {cfg}" in r.stdout   # its --print needs the install records
    assert f"would run: dciab seed {cfg}" in r.stdout and "mgmt" not in r.stdout.split("seed")[-1]


def test_a_signal_is_reported_as_a_shell_would(copy):
    root, cfg, log = copy
    (root / "dciab").write_text('#!/bin/bash\n[[ "$1" == services ]] && kill -TERM $$\nexit 0\n')
    r = up(root, cfg, log)
    assert r.returncode == 128 + 15 and "stopped at services" in r.stderr


def test_refuses_to_run_from_anything_but_the_media_copy(copy, tmp_path):
    root, cfg, log = copy
    r = up(ROOT, cfg, log)
    assert r.returncode == 2 and "run dciab media --key PUB first" in r.stderr and not log.exists()


def test_until_names_a_step_this_site_runs(copy, tmp_path):
    root, cfg, log = copy
    d = doc("vsphere.yaml")
    d["spec"]["bootstrap"]["workDisk"] = {"path": str(root.parent)}
    cfg.write_text(yaml.safe_dump(d))
    r = up(root, cfg, log, "--until", "templates")
    assert r.returncode == 2 and "doesn't run templates" in r.stderr
