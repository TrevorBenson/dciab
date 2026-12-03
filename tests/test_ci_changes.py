"""ci.yml's changes job (#305): a pull request that changes only docs skips the jobs that don't
test docs; anything else, and every push or dispatch, runs every job."""

import subprocess

import pytest
import yaml
from conftest import ROOT, shellchecked

SCRIPT = ROOT / "hack" / "ci" / "changes.sh"
CI = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
JOBS = CI["jobs"]
# != 'false' fails safe: an empty or missing output runs the job instead of skipping it.
GATE = "needs.changes.outputs.heavy != 'false'"
ALWAYS = {"changes", "test", "shellcheck", "frozen-classes"}  # test runs the docs tests
SUMMARY = {"publish", "ci-ok"}


def docs(*paths):
    r = subprocess.run([str(SCRIPT), "--docs", *paths], capture_output=True, text=True, check=True)
    return r.stdout.split()


@pytest.mark.parametrize("path", [
    "README.md", "CONTRIBUTING.md", "CLAUDE.md", "docs/ROADMAP.md", "docs/adr/0001-x.md",
    "handoff/tasks/0042.md", "images/lab-runner/README.md", "build/README.md",
])
def test_docs(path):
    assert docs(path) == [path]


@pytest.mark.parametrize("path", [
    ".github/workflows/ci.yml", ".github/actions/dockerhub-mirror/action.yml", ".github/README.md",
    "tests/test_x.py", "tests/README.md", "hack/lint.sh", "hack/redfish/README.md",
    "lib/dciab_validate/cli.py", "lib/README.md", "charts/capi-cluster/README.md",
    "charts/capi-cluster/values.yaml", "addons/cilium/README.md", "addons/cilium/install.sh",
    "schema/dciab.schema.json", "schema/README.md", "bundle.lock", "VERSION", "dciab",
    "examples/proxmox.yaml", "docs.md", "README.md.orig", "images/backup/Containerfile",
])
def test_not_docs(path):
    assert docs(path) == []


def run(tmp_path, event, files):
    """changes.sh in a throwaway repository whose last commit changes <files>."""
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "init", "-q"], check=True)
    (tmp_path / "seed").write_text("x")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "base"], check=True)
    for f in files:
        (tmp_path / f).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / f).write_text("changed")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "change", "--allow-empty"], check=True)
    r = subprocess.run([str(SCRIPT), event], cwd=tmp_path, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout


@pytest.mark.parametrize("event, files, out", [
    ("pull_request", ["README.md", "docs/a.md", "handoff/b.md"], "heavy=false\n"),
    ("pull_request", ["docs/a.md", "hack/lint.sh"], "heavy=true\n"),
    ("pull_request", ["charts/capi-cluster/README.md"], "heavy=true\n"),
    ("pull_request", [], "heavy=true\n"),
    ("push", ["docs/a.md"], "heavy=true\n"),
    ("workflow_dispatch", ["docs/a.md"], "heavy=true\n"),
])
def test_heavy(tmp_path, event, files, out):
    assert run(tmp_path, event, files) == out


def test_a_file_renamed_out_of_docs_is_heavy(tmp_path):
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "init", "-q"], check=True)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("same content")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "base"], check=True)
    subprocess.run([*git, "mv", "docs/a.md", "lib.md"], check=True)
    subprocess.run([*git, "commit", "-qm", "rename"], check=True)
    r = subprocess.run([str(SCRIPT), "pull_request"], cwd=tmp_path, capture_output=True, text=True)
    assert r.stdout == "heavy=true\n"


def test_the_first_non_docs_file_is_printed_quoted(tmp_path):
    """#342: printf %q, so a name with a space or a newline reads as one word."""
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "base"], check=True)
    (tmp_path / "a b\nc.txt").write_text("x")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "change"], check=True)
    r = subprocess.run([str(SCRIPT), "pull_request"], cwd=tmp_path, capture_output=True, text=True)
    assert r.stdout == "heavy=true\n"
    assert r.stderr == "heavy: $'a b\\nc.txt' isn't docs\n"


def test_changes_job_runs_the_script_without_credentials():
    job = JOBS["changes"]
    checkout = job["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"] == {"fetch-depth": 2, "persist-credentials": False}
    assert [s.get("uses") for s in job["steps"][1:]] == [None]  # no third-party action
    step = job["steps"][1]
    assert step["env"] == {"EVENT": "${{ github.event_name }}"}
    assert step["run"] == 'hack/ci/changes.sh "$EVENT" >> "$GITHUB_OUTPUT"'
    assert job["outputs"] == {"heavy": "${{ steps.changes.outputs.heavy }}"}
    assert "hack/ci/changes.sh" in shellchecked()


def test_every_heavy_job_is_gated_and_the_others_always_run():
    for name, job in JOBS.items():
        if name in ALWAYS:
            assert "if" not in job and "needs" not in job, name
        elif name not in SUMMARY:
            assert job["needs"] == "changes" and job["if"] == GATE, name


def test_publish_and_ci_ok_need_changes_too():
    # changes failing skips the heavy jobs; ci-ok must see that failure, not only the skips.
    for name in SUMMARY:
        assert "changes" in JOBS[name]["needs"], name
    assert JOBS["ci-ok"]["if"] == "always()"


def test_hypervisors_emulated_runs_when_a_local_action_changes():
    wf = yaml.safe_load((ROOT / ".github/workflows/hypervisors-emulated.yml").read_text())
    on = wf[True]  # YAML 1.1 reads the key "on" as True
    for event in ("pull_request", "push"):
        assert ".github/actions/**" in on[event]["paths"], event
