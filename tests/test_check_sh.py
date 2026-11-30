"""hack/check.sh runs what CI's quick jobs run, so a local pass means those jobs will pass."""

import re
import subprocess

import yaml
from conftest import ROOT, shellchecked

CHECK = ROOT / "hack" / "check.sh"
SCRIPT = CHECK.read_text()
JOBS = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
QUICK = ("test", "shellcheck", "frozen-classes", "pins")


def test_covers_every_command_of_cis_quick_jobs():
    for job in QUICK:
        for step in JOBS[job]["steps"]:
            for line in step.get("run", "").splitlines():
                line = line.strip()
                if not line or line.startswith("pip install"):
                    continue
                if "pytest" in line:
                    if "tests/test_" in line:
                        # a file the whole suite runs anyway
                        assert re.search(r"tests/test_\w+\.py", line) and "-m" not in line.split("pytest", 1)[1], line
                    continue  # the whole suite, below
                # every script CI runs, and the one-line schema check
                for path in re.findall(r"(?:hack|schema)/[\w./-]+", line):
                    assert path in SCRIPT, f"{job}: check.sh doesn't run {path}"
                for flag in re.findall(r"\s(--\w[\w-]*)", line):
                    assert flag in SCRIPT, f"{job}: check.sh doesn't pass {flag}"
                if "check_schema" in line:
                    assert "Draft202012Validator" in SCRIPT and "check_schema" in SCRIPT


def test_runs_the_suite_like_ci_and_only_warns_on_pin_lag():
    runs = [line.strip() for line in SCRIPT.splitlines() if line.lstrip().startswith(("python3 -m pytest", "if ! python3 -m pytest"))]
    suite = [r for r in runs if "-n auto" in r]
    assert len(suite) == 1 and "-rs" in suite[0] and '-m "not pin_lag"' in suite[0]
    assert "tests/" not in suite[0]  # the whole suite, no file list
    pins = [r for r in runs if "-m pin_lag" in r and "not pin_lag" not in r]
    assert pins == ["if ! python3 -m pytest -q -m pin_lag; then"]  # a failure warns; ci-ok doesn't wait for pins either
    assert "--allow-skips" in SCRIPT and "DCIAB_ALLOW_SKIPS" in SCRIPT


def test_full_history_for_the_frozen_classes_check():
    assert JOBS["frozen-classes"]["steps"][0]["with"]["fetch-depth"] == 0
    assert "--unshallow" in SCRIPT


def test_rejects_unknown_arguments_and_is_shellchecked():
    r = subprocess.run([str(CHECK), "--bogus"], capture_output=True, text=True)
    assert r.returncode == 2 and "unknown argument" in r.stderr
    assert {"hack/check.sh", ".githooks/pre-push"} <= shellchecked()


def test_pre_push_hook_runs_check_sh():
    hook = ROOT / ".githooks" / "pre-push"
    assert hook.stat().st_mode & 0o111
    assert "hack/check.sh" in hook.read_text()
