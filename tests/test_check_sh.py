import pytest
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
    assert pins == ["python3 -m pytest -q -m pin_lag"]  # a failure warns; ci-ok doesn't wait for pins either
    assert "--allow-skips" in SCRIPT and "DCIAB_ALLOW_SKIPS" in SCRIPT


def test_pin_lag_runs_last_and_no_collected_test_isnt_a_warning(tmp_path):
    """#342: pytest exits 5 when no pin_lag test is collected; that's nothing to warn about."""
    pins = SCRIPT.index("python3 -m pytest -q -m pin_lag")
    assert pins > SCRIPT.index("Skipped here, but CI runs them")      # after every failing check
    assert SCRIPT.index("every check passed") > pins
    block = SCRIPT[SCRIPT.index("set +e", pins - 80):SCRIPT.index("printf '\\ncheck.sh: every check passed")]
    block = block.replace("python3 -m pytest -q -m pin_lag", 'return_status "$FAKE"')
    for status, warns in ((0, False), (5, False), (1, True), (2, True)):
        r = subprocess.run(["bash", "-c", "set -euo pipefail; step() { :; }; return_status() { return \"$1\"; }\n" + block],
                           env={"FAKE": str(status), "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        assert ("warning: a pin_lag test failed" in r.stderr) is warns, (status, r.stderr)


def test_comments_describe_pin_lag_and_skips():
    head = SCRIPT.split("set -euo pipefail", 1)[0]
    assert "every test but the pin_lag ones" in head
    assert "pin_lag tests run last" in head and "only warn" in head and "Never hand-edit a pin" in head


def test_full_history_for_the_frozen_classes_check():
    assert JOBS["frozen-classes"]["steps"][0]["with"]["fetch-depth"] == 0
    assert "hack/fetch_release_tags.sh" in SCRIPT
    assert SCRIPT.index("hack/fetch_release_tags.sh") < SCRIPT.index("hack/check_frozen_classes.sh ||")
    assert "--unshallow" in (ROOT / "hack" / "fetch_release_tags.sh").read_text()


GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "protocol.file.allow=always"]


def _origin(tmp_path, tag="v1.0.0"):
    """A repository with two commits and a release tag, to clone from."""
    origin = tmp_path / "origin"
    origin.mkdir()
    for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "a"],
                 ["commit", "-q", "--allow-empty", "-m", "b"]):
        subprocess.run([*GIT, "-C", str(origin), *args], check=True)
    if tag:
        subprocess.run([*GIT, "-C", str(origin), "tag", tag], check=True)
    return origin


def _fetch_tags(clone):
    script = clone / "hack" / "fetch_release_tags.sh"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text((ROOT / "hack" / "fetch_release_tags.sh").read_text())
    script.chmod(0o755)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(clone.parent), "GIT_CONFIG_COUNT": "1",
           "GIT_CONFIG_KEY_0": "protocol.file.allow", "GIT_CONFIG_VALUE_0": "always"}
    return subprocess.run([str(script)], cwd=clone, capture_output=True, text=True, env=env)


def tags(clone):
    return subprocess.run(["git", "-C", str(clone), "tag", "--list"], capture_output=True, text=True).stdout.split()


def test_a_full_clone_without_tags_fetches_them(tmp_path):
    """#342: a --no-tags clone (or a fork) used to pass the frozen-classes check unseen."""
    clone = tmp_path / "clone"
    subprocess.run([*GIT, "clone", "-q", "--no-tags", f"file://{_origin(tmp_path)}", str(clone)], check=True)
    assert tags(clone) == []
    r = _fetch_tags(clone)
    assert r.returncode == 0, r.stderr
    assert tags(clone) == ["v1.0.0"] and "warning" not in r.stderr


def test_a_shallow_clone_is_unshallowed(tmp_path):
    clone = tmp_path / "clone"
    subprocess.run([*GIT, "clone", "-q", "--depth", "1", "--no-tags", f"file://{_origin(tmp_path)}", str(clone)], check=True)
    r = _fetch_tags(clone)
    assert r.returncode == 0, r.stderr
    assert subprocess.run(["git", "-C", str(clone), "rev-parse", "--is-shallow-repository"],
                          capture_output=True, text=True).stdout.strip() == "false"
    assert tags(clone) == ["v1.0.0"]


def test_no_v_tag_or_no_remote_warns_but_passes(tmp_path):
    clone = tmp_path / "clone"
    subprocess.run([*GIT, "clone", "-q", f"file://{_origin(tmp_path, tag=None)}", str(clone)], check=True)
    r = _fetch_tags(clone)
    assert r.returncode == 0 and "no v* tag in this clone" in r.stderr
    subprocess.run(["git", "-C", str(clone), "remote", "remove", "origin"], check=True)
    r = _fetch_tags(clone)
    assert r.returncode == 0 and "git fetch --tags failed" in r.stderr and "no v* tag" in r.stderr


def test_a_tag_fetch_that_hangs_is_bounded_and_only_warns(tmp_path):
    """A pre-push hook mustn't hang on a dead remote or a prompt: the fetch gives up and warns."""
    import shutil
    import time
    if not shutil.which("timeout", path="/usr/bin:/bin"):
        pytest.skip("no timeout(1) on /usr/bin:/bin: the fetch isn't bounded there")
    clone = tmp_path / "clone"
    subprocess.run([*GIT, "clone", "-q", f"file://{_origin(tmp_path)}", str(clone)], check=True)
    subprocess.run(["git", "-C", str(clone), "remote", "set-url", "origin", "ext::sh -c 'sleep 60'"], check=True)
    script = clone / "hack" / "fetch_release_tags.sh"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text((ROOT / "hack" / "fetch_release_tags.sh").read_text())
    script.chmod(0o755)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "DCIAB_FETCH_TAGS_TIMEOUT": "2",
           "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "protocol.ext.allow", "GIT_CONFIG_VALUE_0": "always"}
    start = time.monotonic()
    r = subprocess.run([str(script)], cwd=clone, capture_output=True, text=True, env=env, timeout=30)
    assert time.monotonic() - start < 20
    assert r.returncode == 0 and "git fetch --tags failed (offline, timed out" in r.stderr
    text = script.read_text()
    assert "GIT_TERMINAL_PROMPT=0" in text and "BatchMode=yes" in text and "ConnectTimeout=10" in text


@pytest.mark.parametrize("env_extra, want", [
    ({}, "ssh -o BatchMode=yes -o ConnectTimeout=10"),
    ({"GIT_SSH_COMMAND": "ssh -i k"}, "ssh -i k -o BatchMode=yes -o ConnectTimeout=10"),
    ({"GIT_SSH": "/opt/wrapper"}, "<unset>"),   # a GIT_SSH wrapper is left alone (CodeRabbit on #396)
])
def test_the_fetch_keeps_the_ssh_command_git_would_use(tmp_path, env_extra, want):
    import shutil
    clone = tmp_path / "clone"
    subprocess.run([*GIT, "clone", "-q", f"file://{_origin(tmp_path)}", str(clone)], check=True)
    script = clone / "hack" / "fetch_release_tags.sh"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text((ROOT / "hack" / "fetch_release_tags.sh").read_text())
    script.chmod(0o755)
    real = shutil.which("git")
    fake = tmp_path / "bin"
    fake.mkdir()
    log = tmp_path / "ssh-cmd"
    (fake / "git").write_text(f"""#!/bin/sh
for a in "$@"; do [ "$a" = fetch ] && {{ echo "${{GIT_SSH_COMMAND-<unset>}}" > {log}; exit 0; }}; done
exec {real} "$@"
""")
    (fake / "git").chmod(0o755)
    env = {"PATH": f"{fake}:/usr/bin:/bin", "HOME": str(tmp_path), **env_extra}
    r = subprocess.run([str(script)], cwd=clone, capture_output=True, text=True, env=env, timeout=30)
    assert r.returncode == 0, r.stderr
    assert log.read_text().strip() == want


def test_rejects_unknown_arguments_and_is_shellchecked():
    r = subprocess.run([str(CHECK), "--bogus"], capture_output=True, text=True)
    assert r.returncode == 2 and "unknown argument" in r.stderr
    assert {"hack/check.sh", ".githooks/pre-push", "hack/fetch_release_tags.sh"} <= shellchecked()


def test_pre_push_hook_runs_check_sh():
    hook = ROOT / ".githooks" / "pre-push"
    assert hook.stat().st_mode & 0o111
    assert "hack/check.sh" in hook.read_text()


def test_pre_push_hook_warns_about_uncommitted_changes(tmp_path):
    """#342: check.sh tests the working tree, not the commits being pushed."""
    repo = tmp_path / "repo"
    (repo / "hack").mkdir(parents=True)
    (repo / "hack" / "check.sh").write_text("#!/usr/bin/env bash\necho checked\n")
    (repo / "hack" / "check.sh").chmod(0o755)
    subprocess.run([*GIT, "-C", str(repo), "init", "-q"], check=True)
    subprocess.run([*GIT, "-C", str(repo), "add", "-A"], check=True)
    subprocess.run([*GIT, "-C", str(repo), "commit", "-qm", "a"], check=True)
    hook = str(ROOT / ".githooks" / "pre-push")
    r = subprocess.run([hook], cwd=repo, capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout == "checked\n" and "warning" not in r.stderr
    (repo / "new.txt").write_text("x")   # untracked: not tested by check.sh's runs, no warning
    r = subprocess.run([hook], cwd=repo, capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout == "checked\n" and "warning" not in r.stderr
    (repo / "hack" / "check.sh").write_text("#!/usr/bin/env bash\necho checked\n# changed\n")
    r = subprocess.run([hook], cwd=repo, capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout == "checked\n"
    assert "uncommitted changes" in r.stderr
