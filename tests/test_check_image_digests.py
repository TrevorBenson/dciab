"""hack/check_image_digests.py: which references it covers and how it judges them (no registry)."""

import importlib.util
import re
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
    # One reference, two pins: listed once, naming both.
    assert f"| `day0.images.chronyBase`, `backupImage.base` | `{ROCKY}` | `{OLD}` | `{NEW}` |" in text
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
    # Pinned like the repository's other actions; no token left in the checkout.
    uses = [s["uses"] for s in job["steps"] if "uses" in s]
    assert all(re.fullmatch(r"[\w-]+/[\w-]+@[0-9a-f]{40}", u) or u == LOGIN for u in uses), uses
    checkout = next(s for s in job["steps"] if s.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["persist-credentials"] is False
    # The step finds the issue by the marker the report writes.
    assert cid.MARKER in issue["run"]


# A fake gh: the issue list is $ISSUES (JSON), filtered by the step's own --jq with jq.
FAKE_GH = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$GH_LOG"
if [[ "$*" == *"--paginate"* ]]; then
  jq_filter="${@: -1}"
  printf '%s' "$ISSUES" | jq -r "$jq_filter"
fi
if [[ "$*" == *"--jq"*"opened"* ]]; then echo "opened #9"; fi
"""

DRIFTED = cid.report([("pveAssistant.baseImage", "d:1", "sha256:0", "sha256:1")], [])
ERRORS_ONLY = cid.report([], [("backupImage.base", "r:1", "unauthorized")])
TITLE = "Pinned base images have newer upstream builds"
MARKED = '[{"number": 7, "title": "renamed", "body": "%s\\nold"}]' % cid.MARKER


@pytest.mark.parametrize("report, issues, want", [
    (DRIFTED, "[]", "issues -f title=Pinned base images have newer upstream builds"),
    (DRIFTED, MARKED, "-X PATCH repos/o/r/issues/7 -F body=@"),
    # Found by title alone, labels or not; a pull request with that title isn't it.
    (DRIFTED, '[{"number": 5, "title": "%s", "pull_request": {}}, {"number": 8, "title": "%s"}]' % (TITLE, TITLE),
     "-X PATCH repos/o/r/issues/8 -F body=@"),
    (None, MARKED, "-X PATCH repos/o/r/issues/7 -f state=closed"),
    (None, "[]", None),
    (ERRORS_ONLY, "[]", None),                                     # no drift seen: no new issue
    (ERRORS_ONLY, MARKED, "-X PATCH repos/o/r/issues/7 -F body=@"),  # an open one is updated
])
def test_drift_issue_is_opened_updated_or_closed(tmp_path, report, issues, want):
    import os
    import subprocess
    wf = yaml.safe_load((ROOT / ".github/workflows/image-drift.yml").read_text())
    step = next(s for s in wf["jobs"]["drift"]["steps"] if s.get("name", "").startswith("Open, update or close"))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(FAKE_GH)
    (bin_dir / "gh").chmod(0o755)
    if report:
        (tmp_path / "drift.md").write_text(report)
    summary, log = tmp_path / "summary", tmp_path / "gh.log"
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "RUNNER_TEMP": str(tmp_path), "GITHUB_REPOSITORY": "o/r",
           "GITHUB_STEP_SUMMARY": str(summary), "GH_LOG": str(log), "ISSUES": issues,
           "TITLE": step["env"]["TITLE"], "RUN_URL": "https://example/run"}
    r = subprocess.run(["bash", "-c", step["run"]], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    calls = log.read_text().splitlines()
    assert "state=open&per_page=100" in calls[0] and "labels=" not in calls[0]
    if want is None:
        assert len(calls) == 1, calls
        assert ("nothing drifted" if report is None else "no issue opened") in r.stdout
    else:
        assert any(want in c for c in calls), calls
    if report:
        assert "https://example/run" in (tmp_path / "drift.md").read_text()
        assert "Couldn't check" in summary.read_text() or report is DRIFTED


def test_report_marks_its_counts_on_the_first_line():
    assert DRIFTED.splitlines()[0] == f"{cid.MARKER} drifted=1 errors=0 -->"
    assert ERRORS_ONLY.splitlines()[0] == f"{cid.MARKER} drifted=0 errors=1 -->"
    assert "Nothing drifted in this run." in ERRORS_ONLY


def test_drift_lists_a_reference_two_pins_share_once(monkeypatch, tmp_path, capsys):
    lock = {"images": {}, "pveAssistant": {"baseImage": f"{DEBIAN}@{OLD}"},
            "backupImage": {"base": f"{DEBIAN}@{OLD}"},
            "day0": {"images": {"chronyBase": f"{ROCKY}@{OLD}"}}, }
    _lock(tmp_path, monkeypatch, lock)
    fake = FakeRegistry({DEBIAN: NEW})   # ROCKY: can't be checked
    monkeypatch.setattr(cid, "registry_digest", fake)
    report = tmp_path / "drift.md"
    assert cid.main(["--drift", "--report", str(report)]) == 0
    assert fake.asked.count(DEBIAN) == 1
    text = report.read_text()
    assert f"| `pveAssistant.baseImage`, `backupImage.base` | `{DEBIAN}` | `{OLD}` | `{NEW}` |" in text
    assert text.count(DEBIAN) == 1
    assert f"- `day0.images.chronyBase` (`{ROCKY}`): manifest unknown" in text


def test_an_unpinned_ref_the_registry_doesnt_serve_fails_without_a_traceback(monkeypatch, tmp_path, capsys):
    _lock(tmp_path, monkeypatch, {"images": {"x": "example.org/gone:1"}})
    monkeypatch.setattr(cid, "registry_digest", FakeRegistry({}))
    assert cid.main([]) == 1
    out = capsys.readouterr().out
    assert "images.x: example.org/gone:1 is not pinned (and the registry doesn't serve it: manifest unknown)" in out


# --- #264: retries with backoff on Docker Hub's rate limit, an optional read-only token

LOGIN = "./.github/actions/dockerhub-login"
TOO_MANY = b"reading manifest in docker.io/library/debian: toomanyrequests: You have reached your pull rate limit"


class FakeRun:
    """subprocess.run for skopeo: fails with each error in turn, then serves b"m"."""

    def __init__(self, *errors):
        self.errors, self.calls = list(errors), []

    def __call__(self, cmd, **kw):
        import subprocess
        self.calls.append((cmd, kw))
        if self.errors:
            err = self.errors.pop(0)
            if err == "timeout":
                raise subprocess.TimeoutExpired(cmd, kw["timeout"])
            raise subprocess.CalledProcessError(1, cmd, stderr=err)
        return subprocess.CompletedProcess(cmd, 0, stdout=b"m")


@pytest.fixture(autouse=True)
def fresh_deadline(monkeypatch):
    """Each test starts the run's lookup deadline afresh."""
    monkeypatch.setitem(cid._deadline, "at", None)


@pytest.fixture
def budget(monkeypatch):
    monkeypatch.setitem(cid._budget, "left", cid.RETRY_BUDGET)
    return cid._budget


@pytest.mark.parametrize("err", [TOO_MANY, b"received unexpected HTTP status: 503 Service Unavailable",
                                 b"429 Too Many Requests", b"502 Bad Gateway", "timeout",
                                 b"read tcp 10.1.0.4:41234->44.208.254.194:443: read: connection reset by peer",
                                 b"dial tcp 44.208.254.194:443: i/o timeout",
                                 b"net/http: TLS handshake timeout",
                                 b"pinging container registry registry-1.docker.io: Get \"https://x/v2/\": EOF",
                                 b"dial tcp 127.0.0.1:443: connect: connection refused"])
def test_a_transient_error_is_retried_with_backoff(budget, err):
    run, slept = FakeRun(err, err), []
    assert cid.skopeo_raw(DEBIAN, run=run, sleep=slept.append) == b"m"
    assert slept == list(cid.BACKOFF[:2]) and len(run.calls) == 3
    assert run.calls[0][0] == ["skopeo", "inspect", "--raw", f"docker://{DEBIAN}"]
    assert all(kw["timeout"] == cid.LOOKUP_TIMEOUT for _, kw in run.calls)   # a stalled lookup is bounded
    stalls = 2 * cid.LOOKUP_TIMEOUT if err == "timeout" else 0
    assert budget["left"] == cid.RETRY_BUDGET - sum(cid.BACKOFF[:2]) - stalls


@pytest.mark.parametrize("err", [b"manifest unknown", b"unauthorized: authentication required",
                                 b"name unknown: sha256:500abc"])
def test_a_lasting_error_fails_at_once(budget, err):
    import subprocess
    run, slept = FakeRun(err), []
    with pytest.raises(subprocess.CalledProcessError):
        cid.skopeo_raw(DEBIAN, run=run, sleep=slept.append)
    assert slept == [] and len(run.calls) == 1


def test_retries_give_up_after_the_last_backoff(budget):
    import subprocess
    run, slept = FakeRun(*[TOO_MANY] * 10), []
    with pytest.raises(subprocess.CalledProcessError) as exc:
        cid.skopeo_raw(DEBIAN, run=run, sleep=slept.append)
    assert slept == list(cid.BACKOFF) and len(run.calls) == len(cid.BACKOFF) + 1
    assert b"toomanyrequests" in exc.value.stderr                # the gate prints the registry's reason


def test_one_retry_budget_bounds_the_whole_run(budget):
    """17 rate-limited lookups mustn't outlast the job's timeout: the budget is shared."""
    import subprocess
    slept = []
    for _ in range(17):
        with pytest.raises(subprocess.CalledProcessError):
            cid.skopeo_raw(DEBIAN, run=FakeRun(*[TOO_MANY] * 10), sleep=slept.append)
    assert sum(slept) <= cid.RETRY_BUDGET and budget["left"] >= 0


def test_a_timeout_that_outlasts_the_retries_reads_like_a_registry_error(budget, monkeypatch, tmp_path, capsys):
    """registry_digest() goes through the retries, and gate() reports a give-up as usual."""
    monkeypatch.setattr(cid.subprocess, "run", FakeRun(*["timeout"] * 10))
    monkeypatch.setattr(cid.time, "sleep", lambda s: None)
    _lock(tmp_path, monkeypatch, {"images": {"x": f"example.org/x:1@{OLD}"}})
    assert cid.main([]) == 1
    assert f"doesn't serve {OLD} any more (timed out after {cid.LOOKUP_TIMEOUT}s)" in capsys.readouterr().out


def test_gate_and_drift_jobs_log_in_with_the_optional_token():
    """Both jobs that run the lookups pass the secrets to dockerhub-login, before the lookups."""
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]["image-digests"]["steps"]
    drift = yaml.safe_load((ROOT / ".github/workflows/image-drift.yml").read_text())["jobs"]["drift"]["steps"]
    for steps in (ci, drift):
        uses = [s.get("uses", "") for s in steps]
        login = uses.index(LOGIN)
        run = next(i for i, s in enumerate(steps) if "hack/check_image_digests.py" in s.get("run", ""))
        assert login < run
        assert steps[login]["with"] == {"username": "${{ secrets.DOCKERHUB_USERNAME }}",
                                        "token": "${{ secrets.DOCKERHUB_TOKEN }}"}


def test_drift_job_removes_the_auth_file_whatever_happened():
    steps = yaml.safe_load((ROOT / ".github/workflows/image-drift.yml").read_text())["jobs"]["drift"]["steps"]
    last = steps[-1]
    assert last["if"] == "always()" and last["run"] == 'rm -f "$RUNNER_TEMP/dciab-dockerhub-auth.json"'


FAKE_SKOPEO = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$SKOPEO_LOG"
cat > "$SKOPEO_LOG.stdin"
[[ "$*" == *--password-stdin* && "$*" == *--authfile* ]] || exit 9
exit "${SKOPEO_EXIT:-0}"
"""


@pytest.mark.parametrize("user, token, exit_code, authed", [
    ("", "", 0, False), ("u", "", 0, False), ("", "t", 0, False),   # absent: nothing changes
    ("u", "s3cret-token", 0, True),
    ("u", "s3cret-token", 1, False),                              # a failed login: anonymous, a warning
])
def test_dockerhub_login_action(tmp_path, user, token, exit_code, authed):
    import subprocess
    step = yaml.safe_load((ROOT / ".github/actions/dockerhub-login/action.yml").read_text())["runs"]["steps"][0]
    assert step["env"] == {"DOCKERHUB_USERNAME": "${{ inputs.username }}", "DOCKERHUB_TOKEN": "${{ inputs.token }}"}
    assert "${{" not in step["run"]                                # inputs reach the script only as env
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "skopeo").write_text(FAKE_SKOPEO)
    (bin_dir / "skopeo").chmod(0o755)
    env_file, log = tmp_path / "github_env", tmp_path / "skopeo.log"
    env_file.write_text("")
    r = subprocess.run(["bash", "-c", step["run"]], capture_output=True, text=True,
                       env={"PATH": f"{bin_dir}:/usr/bin:/bin", "RUNNER_TEMP": str(tmp_path),
                            "GITHUB_ENV": str(env_file), "SKOPEO_LOG": str(log), "SKOPEO_EXIT": str(exit_code),
                            "DOCKERHUB_USERNAME": user, "DOCKERHUB_TOKEN": token})
    assert r.returncode == 0, r.stderr
    assert "s3cret" not in r.stdout + r.stderr
    if not (user and token):
        assert not log.exists() and env_file.read_text() == "" and "anonymous" in r.stdout
        return
    args = log.read_text()
    assert "s3cret" not in args                                    # never on the command line
    assert (tmp_path / "skopeo.log.stdin").read_text() == token    # from stdin
    assert f"--authfile {tmp_path}/dciab-dockerhub-auth.json" in args and "docker.io" in args
    if authed:
        assert env_file.read_text() == f"REGISTRY_AUTH_FILE={tmp_path}/dciab-dockerhub-auth.json\n"
    else:
        assert env_file.read_text() == "" and "::warning::" in r.stdout


class Clock:
    """time.monotonic for skopeo_raw, moved by hand."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_lookups_fail_at_once_after_the_runs_deadline(budget, monkeypatch, tmp_path, capsys):
    """The 10-minute job timeout holds: past DEADLINE, every remaining lookup fails without a call,
    and the gate says it wasn't checked (not that the registry lost the digest)."""
    import subprocess
    clock = Clock()
    monkeypatch.setattr(cid.time, "monotonic", clock)
    run = FakeRun()
    assert cid.skopeo_raw(DEBIAN, run=run) == b"m"          # starts the clock
    clock.now += cid.DEADLINE - 10
    cid.skopeo_raw(DEBIAN, run=run)
    assert run.calls[-1][1]["timeout"] == 10                 # a lookup never outlasts the deadline
    clock.now += 10
    with pytest.raises(cid.DeadlinePassed) as exc:
        cid.skopeo_raw(DEBIAN, run=run)
    assert isinstance(exc.value, subprocess.CalledProcessError) and len(run.calls) == 2
    assert f"the run's {cid.DEADLINE}s deadline" in exc.value.stderr.decode()
    monkeypatch.setattr(cid.subprocess, "run", run)
    _lock(tmp_path, monkeypatch, {"images": {"x": f"example.org/x:1@{OLD}", "y": "example.org/y:1"}})
    assert cid.main([]) == 1 and len(run.calls) == 2
    out = capsys.readouterr().out
    assert f"images.x: example.org/x:1@{OLD}: not checked (not looked up: the run's" in out
    assert "images.y: example.org/y:1 is not pinned\n" in out


def test_no_retry_waits_past_the_deadline(budget, monkeypatch):
    import subprocess
    clock = Clock()
    monkeypatch.setattr(cid.time, "monotonic", clock)
    cid.time_left()
    clock.now += cid.DEADLINE - cid.BACKOFF[0] + 1
    run, slept = FakeRun(TOO_MANY, TOO_MANY), []
    with pytest.raises(subprocess.CalledProcessError) as exc:
        cid.skopeo_raw(DEBIAN, run=run, sleep=slept.append)
    assert slept == [] and len(run.calls) == 1 and not isinstance(exc.value, cid.DeadlinePassed)


BIB = "quay.io/centos-bootc/bootc-image-builder"
BOOTC_BASE = "ghcr.io/o/dciab-rocky-bootc-base"


def test_node_image_inputs_are_covered_and_pinned_by_digest():
    """#391: the bootc base and bootc-image-builder are in the gate, pinned by digest."""
    images = cid.pinned_images(LOCK)
    for path in cid.NODE_IMAGE_INPUTS:
        assert path in images, path
    assert re.search(r"@sha256:[0-9a-f]{64}$", images["nodeImages.bootc.bootcImageBuilder"])
    base = images["nodeImages.bootc.baseImage"]
    assert base == "" or re.search(r"@sha256:[0-9a-f]{64}$", base)
    # The bootc base is DCiaB's own build with no upstream tag (digest only, no DRIFT_TAGS entry:
    # left out of --drift); bootc-image-builder follows quay.io's latest.
    assert "nodeImages.bootc.baseImage" not in cid.DRIFT_TAGS
    assert cid.DRIFT_TAGS == {"nodeImages.bootc.bootcImageBuilder": "latest"}


def test_gate_checks_the_node_image_inputs(monkeypatch, tmp_path, capsys):
    lock = {"images": {}, "nodeImages": {"bootc": {"baseImage": f"{BOOTC_BASE}@{OLD}",
                                                   "bootcImageBuilder": f"{BIB}@{OLD}"}}}
    _lock(tmp_path, monkeypatch, lock)
    fake = FakeRegistry({"__digests__": [OLD]})
    monkeypatch.setattr(cid, "registry_digest", fake)
    assert cid.main([]) == 0
    assert f"{BIB}@{OLD}" in fake.asked and f"{BOOTC_BASE}@{OLD}" in fake.asked
    out = capsys.readouterr().out
    assert f"nodeImages.bootc.bootcImageBuilder: {BIB}@{OLD} ok" in out
    # A digest quay.io no longer serves fails, as for any other pin.
    monkeypatch.setattr(cid, "registry_digest", FakeRegistry({"__digests__": []}))
    assert cid.main([]) == 1
    assert "nodeImages.bootc.bootcImageBuilder" in capsys.readouterr().out


def test_gate_an_empty_bootc_base_is_fine_an_unpinned_builder_is_not(monkeypatch, tmp_path, capsys):
    """An empty baseImage means build.sh builds the base from the recipe; bootc-image-builder must
    always be pinned."""
    lock = {"images": {}, "nodeImages": {"bootc": {"baseImage": "", "bootcImageBuilder": f"{BIB}@{OLD}"}}}
    _lock(tmp_path, monkeypatch, lock)
    monkeypatch.setattr(cid, "registry_digest", FakeRegistry({"__digests__": [OLD]}))
    assert cid.main([]) == 0
    assert "nodeImages.bootc.baseImage: empty" in capsys.readouterr().out
    lock["nodeImages"]["bootc"]["bootcImageBuilder"] = ""
    _lock(tmp_path, monkeypatch, lock)
    assert cid.main([]) == 1
    assert "nodeImages.bootc.bootcImageBuilder: not pinned" in capsys.readouterr().out
    lock["nodeImages"]["bootc"]["bootcImageBuilder"] = f"{BIB}:latest"
    _lock(tmp_path, monkeypatch, lock)
    monkeypatch.setattr(cid, "registry_digest", FakeRegistry({f"{BIB}:latest": NEW}))
    assert cid.main([]) == 1
    assert f"{BIB}:latest is not pinned; use {BIB}:latest@{NEW}" in capsys.readouterr().out


def test_drift_follows_bootc_image_builder_latest_and_skips_the_own_base(monkeypatch, tmp_path):
    lock = {"images": {}, "nodeImages": {"bootc": {"baseImage": f"{BOOTC_BASE}@{OLD}",
                                                   "bootcImageBuilder": f"{BIB}@{OLD}"}}}
    _lock(tmp_path, monkeypatch, lock)
    fake = FakeRegistry({f"{BIB}:latest": NEW})
    monkeypatch.setattr(cid, "registry_digest", fake)
    report = tmp_path / "drift.md"
    assert cid.main(["--drift", "--report", str(report)]) == 0
    assert fake.asked == [f"{BIB}:latest"]                               # never the bootc base
    assert f"| `nodeImages.bootc.bootcImageBuilder` | `{BIB}:latest` | `{OLD}` | `{NEW}` |" in report.read_text()


def test_provider_image_overrides_are_checked_but_not_drifted():
    """clusterAPI.imageOverrides (DCiaB's CAPMOX build) is pinned and resolve-checked like any
    image, and left out of --drift like DCiaB's other own images."""
    images = cid.pinned_images(LOCK)
    capmox = "clusterAPI.imageOverrides[ghcr.io/ionos-cloud/cluster-api-provider-proxmox:v0.9.2]"
    assert images[capmox].startswith("ghcr.io/trevorbenson/cluster-api-provider-proxmox:v0.9.2-dciab.1@sha256:")
    assert capmox.startswith(cid.OVERRIDES)
