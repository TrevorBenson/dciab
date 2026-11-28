"""hack/lint.sh is the one shellcheck entry point, for CI and for agents."""

import re
import subprocess

import yaml
from conftest import ROOT, shellchecked

# The same test as hack/lint.sh's SHEBANG, so the two cross-check each other.
SHEBANG = re.compile(r"^#!.*[/ ](ba)?sh(\s|$)")


def test_ci_shellcheck_job_runs_lint_sh():
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    runs = [s.get("run", "") for s in ci["jobs"]["shellcheck"]["steps"]]
    assert "hack/lint.sh" in runs


def test_lint_sh_finds_every_shell_script():
    files = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    listed = shellchecked()
    for f in files:
        path = ROOT / f
        if not path.is_file():
            continue
        first = path.read_bytes().split(b"\n", 1)[0].decode(errors="replace")
        if f.endswith(".sh") or SHEBANG.match(first):
            assert f in listed, f
    assert {"dciab", "hack/lint.sh", "images/pve-assistant/build.sh"} <= listed


def test_lint_sh_ignores_python_with_a_shebang():
    assert not any(f.endswith(".py") for f in shellchecked())
