"""hack/lint.sh is the one shellcheck entry point, for CI and for agents."""

import os
import subprocess

import yaml
from conftest import ROOT, shellchecked


def test_ci_shellcheck_job_runs_lint_sh():
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    runs = [s.get("run", "") for s in ci["jobs"]["shellcheck"]["steps"]]
    assert "hack/lint.sh" in runs


def test_lint_sh_finds_every_tracked_shell_script():
    files = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    listed = shellchecked()
    for f in files:
        path = ROOT / f
        if f.endswith(".sh"):
            assert f in listed, f
        elif path.is_file() and os.access(path, os.X_OK):
            first = path.read_bytes()[:64].split(b"\n", 1)[0]
            if first.startswith(b"#!") and (first.endswith(b"/bash") or first.endswith(b" bash") or first.endswith(b"/sh")):
                assert f in listed, f
    assert "dciab" in listed and "hack/lint.sh" in listed
