"""ci.yml builds images on every run, but only the publish job can write packages: it runs on
main after every other job has passed, and runs no repository code while it holds the token."""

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
    assert set(PUBLISH["needs"]) == set(JOBS) - {"publish"} - LAGGING


def test_pin_lag_tests_run_only_in_the_pins_job():
    runs = {name: " ".join(s.get("run", "") for s in job["steps"]) for name, job in JOBS.items()}
    assert '-m "not pin_lag"' in runs["test"] and "-m pin_lag" in runs["pins"]
    for name, run in runs.items():
        if name not in ("test", "pins") and "pytest" in run:
            assert "tests/" in run, f"{name} runs the whole suite, pin_lag tests included"


def test_publish_runs_no_repository_code():
    steps = PUBLISH["steps"]
    uses = [s["uses"] for s in steps if "uses" in s]
    assert uses == ["actions/download-artifact@d3f86a106a0bac45b974a628896c90dbdf5c8093"]  # pinned: the job can write
    script = "\n".join(s.get("run", "") for s in steps)
    for repo_path in ("images/", "hack/", "lib/", "./", "build.sh", "python"):
        assert repo_path not in script, repo_path
    assert script.index("skopeo login") < script.index("skopeo inspect") < script.index("skopeo copy")
    assert 'dciab-$IMAGE:' in script  # the destination is checked, not trusted from the artifact


def test_each_image_job_hands_its_tested_image_to_publish_on_main_only():
    matrix = {m["image"] for m in PUBLISH["strategy"]["matrix"]["include"]}
    assert matrix == set(IMAGES.values())
    for job, image in IMAGES.items():
        steps = JOBS[job]["steps"]
        dest = next(s for s in steps if s.get("id") == "dest")
        assert dest["run"].lstrip().startswith("set -euo pipefail") or "set -euo pipefail" in dest["run"]
        assert 'echo "dest=' in dest["run"] and '$(' not in dest["run"].split('echo "dest=', 1)[1]
        save = next(s for s in steps if s.get("name", "").startswith("Save the tested image"))
        assert "if" not in save  # PRs save and read it back too
        assert "skopeo inspect" in save["run"] and "podman save" in save["run"]
        upload = next(s for s in steps if s.get("uses", "").startswith("actions/upload-artifact@"))
        assert upload["if"] == MAIN and upload["with"]["name"] == f"image-{image}"
        assert not any(s.get("name") == "Publish (main only)" for s in steps), job
        assert not any("podman push" in s.get("run", "") or "login" in s.get("run", "") for s in steps), job
