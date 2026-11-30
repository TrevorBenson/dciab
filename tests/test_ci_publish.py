"""ci.yml builds images on every run, but only the publish job can write packages: it runs on
main after every other job has passed, and runs no repository code while it holds the token."""

import json
import os
import re
import subprocess
import sys

import pytest
import yaml
from conftest import ROOT

CI = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
JOBS = CI["jobs"]
PUBLISH = JOBS["publish"]
MAIN = "github.event_name == 'push' && github.ref == 'refs/heads/main'"
# Build job -> the artifact and package name it publishes under.
IMAGES = {"pve-assistant": "pve-assistant", "day0-chrony": "day0-chrony", "backup-image": "backup"}


def test_only_the_publish_job_can_write_packages():
    assert CI["permissions"] == {"contents": "read"}
    for name, job in JOBS.items():
        if name != "publish":
            assert "write" not in yaml.safe_dump(job.get("permissions", {})), name
    assert PUBLISH["permissions"] == {"packages": "write"}


# Checks that bundle.lock has caught up with what main publishes: they fail after a recipe change
# until the published image is pinned, so publish can't wait for them.
LAGGING = {"pins", "image-digests"}


def test_publish_runs_on_main_after_every_other_job():
    assert PUBLISH["if"] == MAIN
    assert PUBLISH["concurrency"] == {"group": "publish-${{ matrix.image }}", "cancel-in-progress": False}
    assert set(PUBLISH["needs"]) == set(JOBS) - {"publish", "ci-ok"} - LAGGING


def test_ci_ok_needs_every_job_and_fails_only_on_failure_or_cancellation():
    """ci-ok is the one required check: a job missing from its needs could fail and still merge."""
    ok = JOBS["ci-ok"]
    assert ok["name"] == "ci-ok"  # the check name the ruleset requires
    assert ok["if"] == "always()"  # a skipped required check would count as passing
    assert set(ok["needs"]) == set(JOBS) - {"publish", "ci-ok"} - LAGGING
    assert ok["permissions"] == {}
    assert all("uses" not in s for s in ok["steps"])  # no third-party action, no checkout
    assert ok["steps"][0]["env"] == {"NEEDS": "${{ toJSON(needs) }}"}


@pytest.mark.parametrize("results, ok", [
    ({"a": "success", "b": "success"}, True),
    ({"a": "success", "b": "skipped"}, True),
    ({"a": "skipped"}, True),
    ({"a": "success", "b": "failure"}, False),
    ({"a": "cancelled", "b": "success"}, False),
])
def test_ci_ok_check(results, ok):
    needs = {k: {"result": v, "outputs": {}} for k, v in results.items()}
    env = {"NEEDS": json.dumps(needs), "PATH": f"{os.path.dirname(sys.executable)}:/usr/bin:/bin"}
    r = subprocess.run(["bash", "-c", JOBS["ci-ok"]["steps"][0]["run"]], env=env, capture_output=True, text=True)
    assert (r.returncode == 0) == ok, r.stdout + r.stderr


def test_pin_lag_tests_run_only_in_the_pins_job():
    runs = {name: " ".join(s.get("run", "") for s in job["steps"]) for name, job in JOBS.items()}
    assert '-m "not pin_lag"' in runs["test"] and "-m pin_lag" in runs["pins"]
    for name, run in runs.items():
        if name not in ("test", "pins") and "pytest" in run:
            # Every pytest run names its test files; "pytest tests/" would run pin_lag tests too.
            for cmd in re.findall(r"pytest[^\n;&|]*", run):
                assert re.search(r"tests/test_\w+\.py", cmd), f"{name} runs the whole suite, pin_lag tests included"


def test_publish_runs_no_repository_code():
    steps = PUBLISH["steps"]
    uses = [s["uses"] for s in steps if "uses" in s]
    assert uses == ["actions/download-artifact@d3f86a106a0bac45b974a628896c90dbdf5c8093"]  # pinned: the job can write
    script = "\n".join(s.get("run", "") for s in steps)
    for repo_path in ("images/", "hack/", "lib/", "./", "build.sh", "python"):
        assert repo_path not in script, repo_path
    assert script.index("skopeo login") < script.index("skopeo inspect") < script.index("skopeo copy")
    assert 'dciab-$IMAGE:' in script  # the destination is checked, not trusted from the artifact
    assert "^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$" in script  # the tag, by the OCI tag grammar


def _destination_check() -> str:
    script = next(s["run"] for s in PUBLISH["steps"] if s.get("name") == "Publish")
    lines = script.splitlines()
    start = next(i for i, line in enumerate(lines) if line.lstrip().startswith("prefix="))
    end = next(i for i in range(start, len(lines)) if lines[i].strip() == "fi")
    return "\n".join(lines[start:end + 1])


@pytest.mark.parametrize("dest, ok", [
    ("ghcr.io/owner/dciab-backup:abc123", True),
    ("ghcr.io/owner/dciab-backup:1.2-3.el10-abc_def", True),
    ("ghcr.io/owner/dciab-backup:", False),
    ("ghcr.io/owner/dciab-backup:.hidden", False),
    ("ghcr.io/owner/dciab-backup:a/b", False),
    ("ghcr.io/owner/dciab-backup:a@sha256:00", False),
    ("ghcr.io/owner/dciab-backup:a\nb", False),
    ("ghcr.io/owner/dciab-backup:" + "a" * 129, False),
    ("ghcr.io/other/dciab-backup:abc", False),
    ("ghcr.io/owner/dciab-day0-chrony:abc", False),
])
def test_publish_accepts_only_this_images_package_and_a_valid_tag(dest, ok):
    env = {"GITHUB_REPOSITORY_OWNER": "Owner", "IMAGE": "backup", "dest": dest, "PATH": "/usr/bin:/bin"}
    r = subprocess.run(["bash", "-c", "set -euo pipefail\n" + _destination_check()], env=env,
                       capture_output=True, text=True)
    assert (r.returncode == 0) == ok, r.stdout + r.stderr


def test_each_image_job_hands_its_tested_image_to_publish_on_main_only():
    matrix = {m["image"] for m in PUBLISH["strategy"]["matrix"]["include"]}
    assert matrix == set(IMAGES.values())
    for job, image in IMAGES.items():
        steps = JOBS[job]["steps"]
        dest = next(s for s in steps if s.get("id") == "dest")
        assert dest["run"].lstrip().startswith("set -euo pipefail")
        assert 'echo "dest=' in dest["run"] and '$(' not in dest["run"].split('echo "dest=', 1)[1]
        save = next(s for s in steps if s.get("name", "").startswith("Save the tested image"))
        assert "if" not in save  # PRs save and read it back too
        assert "skopeo inspect" in save["run"] and "podman save" in save["run"]
        upload = next(s for s in steps if s.get("uses", "").startswith("actions/upload-artifact@"))
        assert upload["if"] == MAIN and upload["with"]["name"] == f"image-{image}"
        # The upload takes the folder the save step wrote the image and its destination to.
        saved = re.search(r'mkdir -p "\$RUNNER_TEMP/([^"]+)"', save["run"]).group(1)
        assert f'"$RUNNER_TEMP/{saved}/dest"' in save["run"] and f'"$RUNNER_TEMP/{saved}/image.tar"' in save["run"]
        assert upload["with"]["path"] == f"${{{{ runner.temp }}}}/{saved}", job
        assert not any(s.get("name") == "Publish (main only)" for s in steps), job
        assert not any("podman push" in s.get("run", "") or "login" in s.get("run", "") for s in steps), job
