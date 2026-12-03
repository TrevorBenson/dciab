"""hack/check_image_digests.py: which references it covers and how it judges them (no registry)."""

import importlib.util
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("check_image_digests", ROOT / "hack" / "check_image_digests.py")
cid = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cid)

LOCK = yaml.safe_load((ROOT / "bundle.lock").read_text())


def test_build_bases_are_covered_and_pinned_by_digest():
    images = cid.pinned_images(LOCK)
    for path in cid.BUILD_BASES:
        assert path in images, path
        assert "@sha256:" in (images[path] or ""), f"{path} must be pinned by digest"


def test_pve_assistant_base_is_pinned():
    assert "@sha256:" in LOCK["pveAssistant"]["baseImage"]


class FakeRegistry:
    """registry_digest() over {ref: digest}: tags and repo@digest both; anything else is missing."""

    def __init__(self, served):
        self.served, self.asked = served, []

    def __call__(self, ref):
        import subprocess
        self.asked.append(ref)
        if ref in self.served:
            return self.served[ref]
        if "@" in ref and ref.split("@", 1)[1] in self.served.get("__digests__", ()):
            return ref.split("@", 1)[1]
        raise subprocess.CalledProcessError(1, ["skopeo"], stderr=b"manifest unknown")


def _lock(tmp_path, monkeypatch, lock):
    (tmp_path / "bundle.lock").write_text(yaml.safe_dump(lock))
    monkeypatch.setattr(cid, "ROOT", tmp_path)


DEBIAN = "docker.io/library/debian:trixie-slim"
ROCKY = "docker.io/rockylinux/rockylinux:10-minimal"
OLD, NEW = "sha256:" + "0" * 64, "sha256:" + "1" * 64


def test_an_unpinned_base_fails(monkeypatch, tmp_path, capsys):
    _lock(tmp_path, monkeypatch, {"images": {}, "pveAssistant": {"baseImage": DEBIAN},
                                  "backupImage": {"base": f"{ROCKY}@{OLD}"}})
    monkeypatch.setattr(cid, "registry_digest", FakeRegistry({DEBIAN: NEW, "__digests__": [OLD]}))
    assert cid.main([]) == 1
    out = capsys.readouterr().out
    assert f"pveAssistant.baseImage: {DEBIAN} is not pinned; use {DEBIAN}@{NEW}" in out
    assert f"backupImage.base: {ROCKY}@{OLD} ok" in out


def test_a_moved_tag_doesnt_fail_the_gate(monkeypatch, tmp_path, capsys):
    """#250: the gate checks the pinned digest by digest, never the tag."""
    lock = {"images": {"x": f"example.org/x:1@{OLD}",
                       "pveAssistant": f"ghcr.io/o/dciab-pve-assistant:9.2.9-2@{OLD}"},
            "pveAssistant": {"baseImage": f"{DEBIAN}@{OLD}"}, "backupImage": {"base": f"{ROCKY}@{OLD}"},
            "imageDigests": {"registry.k8s.io/pause:3.10": OLD}}
    _lock(tmp_path, monkeypatch, lock)
    fake = FakeRegistry({DEBIAN: NEW, ROCKY: NEW, "__digests__": [OLD]})
    monkeypatch.setattr(cid, "registry_digest", fake)
    assert cid.main([]) == 0
    assert all("@" in ref for ref in fake.asked), fake.asked            # never a tag lookup
    assert f"{DEBIAN.rsplit(':', 1)[0]}@{OLD}" in fake.asked            # tag stripped: skopeo takes no tag@digest
    assert f"ghcr.io/o/dciab-pve-assistant@{OLD}" in fake.asked        # a -N release tag, stripped the same way
    assert f"registry.k8s.io/pause@{OLD}" in fake.asked                 # imageDigests too
    assert "imageDigests: registry.k8s.io/pause:3.10@" + OLD + " ok" in capsys.readouterr().out


def test_a_digest_the_registry_no_longer_serves_fails(monkeypatch, tmp_path, capsys):
    _lock(tmp_path, monkeypatch, {"images": {"x": f"example.org/x:1@{OLD}"}})
    monkeypatch.setattr(cid, "registry_digest", FakeRegistry({"example.org/x:1": OLD}))
    assert cid.main([]) == 1
    assert "doesn't serve" in capsys.readouterr().out


def test_matching_digests_pass(monkeypatch, tmp_path):
    lock = {
        "images": {"x": "example.org/x:1@sha256:aa"},
        "pveAssistant": {"baseImage": "docker.io/library/debian:trixie-slim@sha256:aa"},
        "backupImage": {"base": "docker.io/rockylinux/rockylinux:10-minimal@sha256:aa"},
    }
    (tmp_path / "bundle.lock").write_text(yaml.safe_dump(lock))
    monkeypatch.setattr(cid, "ROOT", tmp_path)
    monkeypatch.setattr(cid, "registry_digest", lambda ref: "sha256:aa")
    assert cid.main([]) == 0


def test_drift_reports_moved_tags_and_never_fails(monkeypatch, tmp_path, capsys):
    lock = {"images": {"kubeVip": f"ghcr.io/kube-vip/kube-vip:v1@{OLD}",
                       "pveAssistant": f"ghcr.io/o/dciab-pve-assistant:9.2.9@{OLD}",   # DCiaB's own: left out
                       "digestOnly": f"quay.io/a/b@{OLD}"},                            # no tag: nothing to compare
            "day0": {"images": {"chronyBase": f"{ROCKY}@{OLD}", "chrony": f"ghcr.io/o/dciab-day0-chrony:x@{OLD}"}},
            "pveAssistant": {"baseImage": f"{DEBIAN}@{OLD}"}, "backupImage": {"base": f"{ROCKY}@{OLD}"},
            "imageDigests": {"registry.k8s.io/pause:3.10": OLD, "registry.k8s.io/gone:1": OLD}}
    _lock(tmp_path, monkeypatch, lock)
    fake = FakeRegistry({DEBIAN: NEW, ROCKY: NEW, "ghcr.io/kube-vip/kube-vip:v1": OLD,
                         "registry.k8s.io/pause:3.10": OLD})
    monkeypatch.setattr(cid, "registry_digest", fake)
    report = tmp_path / "drift.md"
    assert cid.main(["--drift", "--report", str(report)]) == 0
    assert all("@" not in ref for ref in fake.asked)                     # tags only
    assert not any("dciab-" in ref or ref.startswith("quay.io/a/b") for ref in fake.asked)
    text = report.read_text()
    assert f"| `pveAssistant.baseImage` | `{DEBIAN}` | `{OLD}` | `{NEW}` |" in text
    assert f"| `day0.images.chronyBase` | `{ROCKY}` | `{OLD}` | `{NEW}` |" in text
    assert f"| `backupImage.base` | `{ROCKY}` |" in text
    assert "kube-vip" not in text and "pause" not in text
    assert "Couldn't check" in text and "registry.k8s.io/gone:1" in text


def test_drift_writes_no_report_when_nothing_moved(monkeypatch, tmp_path):
    _lock(tmp_path, monkeypatch, {"images": {"kubeVip": f"ghcr.io/kube-vip/kube-vip:v1@{OLD}"}})
    monkeypatch.setattr(cid, "registry_digest", FakeRegistry({"ghcr.io/kube-vip/kube-vip:v1": OLD}))
    report = tmp_path / "drift.md"
    assert cid.main(["--drift", "--report", str(report)]) == 0
    assert not report.exists()


def test_own_images_match_the_inventorys_built_list():
    sys.path.insert(0, str(ROOT / "build"))
    from inventory import BUILT
    assert set(cid.OWN) == set(BUILT)


def test_split_handles_registry_ports_and_release_tags():
    assert cid.split("registry:5000/x:1@sha256:aa") == ("registry:5000/x", "1", "sha256:aa")
    assert cid.split("registry:5000/x@sha256:aa") == ("registry:5000/x", "", "sha256:aa")
    assert cid.split("ghcr.io/o/p:9.2.9-3@sha256:aa") == ("ghcr.io/o/p", "9.2.9-3", "sha256:aa")


def test_ci_runs_the_gate_on_prs_and_drift_weekly():
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    runs = [s.get("run", "") for s in ci["jobs"]["image-digests"]["steps"]]
    assert "python hack/check_image_digests.py" in runs and not any("--drift" in r for r in runs)
    wf = yaml.safe_load((ROOT / ".github/workflows/image-drift.yml").read_text())
    on = wf.get(True, wf.get("on"))
    assert set(on) == {"schedule", "workflow_dispatch"} and on["schedule"][0]["cron"]
    assert wf["permissions"] == {"contents": "read", "issues": "write"}
    job = wf["jobs"]["drift"]
    assert job["runs-on"] == "ubuntu-latest" and job["permissions"] == {"contents": "read", "issues": "write"}
    script = "\n".join(s.get("run", "") for s in job["steps"])
    assert "hack/check_image_digests.py --drift --report" in script
    issue = next(s for s in job["steps"] if s.get("name", "").startswith("Open, update or close"))
    assert issue["env"]["TITLE"] == "Pinned base images have newer upstream builds"
    assert "labels[]=tooling" in issue["run"] and "state=closed" in issue["run"]


FAKE_GH = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$GH_LOG"
if [[ "$*" == *"--paginate"* ]]; then printf '%s' "$OPEN_ISSUE"; fi
if [[ "$*" == *"--jq"*"opened"* ]]; then echo "opened #9"; fi
"""


@pytest.mark.parametrize("drifted, open_issue, want", [
    (True, "", "issues -f title=Pinned base images have newer upstream builds"),
    (True, "7\n", "-X PATCH repos/o/r/issues/7 -F body=@"),
    (False, "7\n", "-X PATCH repos/o/r/issues/7 -f state=closed"),
    (False, "", None),
])
def test_drift_issue_is_opened_updated_or_closed(tmp_path, drifted, open_issue, want):
    import os
    import subprocess
    wf = yaml.safe_load((ROOT / ".github/workflows/image-drift.yml").read_text())
    step = next(s for s in wf["jobs"]["drift"]["steps"] if s.get("name", "").startswith("Open, update or close"))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(FAKE_GH)
    (bin_dir / "gh").chmod(0o755)
    if drifted:
        (tmp_path / "drift.md").write_text("| x |\n")
    summary, log = tmp_path / "summary", tmp_path / "gh.log"
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "RUNNER_TEMP": str(tmp_path), "GITHUB_REPOSITORY": "o/r",
           "GITHUB_STEP_SUMMARY": str(summary), "GH_LOG": str(log), "OPEN_ISSUE": open_issue,
           "TITLE": step["env"]["TITLE"], "RUN_URL": "https://example/run"}
    r = subprocess.run(["bash", "-c", step["run"]], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    calls = log.read_text().splitlines()
    assert "state=open&labels=tooling" in calls[0]
    if want is None:
        assert len(calls) == 1 and "nothing drifted" in r.stdout
    else:
        assert any(want in c for c in calls), calls
    if drifted:
        assert "https://example/run" in (tmp_path / "drift.md").read_text()
