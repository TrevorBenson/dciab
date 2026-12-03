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
    # contents: read only for gh api (main's newest commit); the job never checks out.
    assert PUBLISH["permissions"] == {"packages": "write", "contents": "read"}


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


# --- #250: pve-assistant release tags (<version> and <version>-N), against a fake registry -----

FAKE_SKOPEO = r"""#!/usr/bin/env python3
# A fake skopeo for tests/test_ci_publish.py: a registry kept in the JSON file $FAKE_REGISTRY.
#
# {"tags": {"repo:tag": "sha256:..."}, "manifests": {"sha256:...": {"raw": "...", "labels": {...}}},
#  "hidden": ["repo:tag", ...],      # tags list-tags leaves out (another publish racing this one)
#  "errors": {"repo:tag": "message"}} # inspect of these fails with message (a registry error)
#
# An oci-archive is a JSON file {"raw": "...", "labels": {...}}. Every call is appended to
# $FAKE_REGISTRY.log, one per line.
import hashlib
import json
import os
import sys

state_path = os.environ["FAKE_REGISTRY"]
state = json.load(open(state_path))
args = sys.argv[1:]
with open(state_path + ".log", "a") as log:
    log.write(" ".join(args) + "\n")


def digest(raw):
    return "sha256:" + hashlib.sha256(raw.encode()).hexdigest()


def resolve(ref):
    # (manifest, digest) for docker://ref or oci-archive:path, or exit like skopeo.
    if ref.startswith("oci-archive:"):
        m = json.load(open(ref[len("oci-archive:"):]))
        return m, digest(m["raw"])
    name = ref[len("docker://"):]
    if name in state.get("errors", {}):
        sys.exit(state["errors"][name])
    if "@" in name:
        d = name.split("@", 1)[1]
    else:
        d = state["tags"].get(name)
    if not d or d not in state["manifests"]:
        sys.exit(f"manifest unknown: {name}")
    return state["manifests"][d], d


def save():
    json.dump(state, open(state_path, "w"))


cmd, rest = args[0], args[1:]
if cmd == "login":
    sys.stdin.read()
elif cmd == "inspect":
    raw = "--raw" in rest
    m, d = resolve([a for a in rest if not a.startswith("--")][0])
    if raw:
        sys.stdout.write(m["raw"])
    else:
        print(json.dumps({"Digest": d, "Labels": m.get("labels") or None}))
elif cmd == "list-tags":
    repo = rest[0][len("docker://"):]
    tags = [t.split(":", 1)[1] for t in state["tags"]
            if t.split(":", 1)[0] == repo and t not in state.get("hidden", [])]
    if not tags:
        sys.exit("name unknown: repository name not known to registry")
    print(json.dumps({"Repository": repo, "Tags": sorted(tags)}))
elif cmd == "copy":
    digestfile = None
    pos = []
    i = 0
    while i < len(rest):
        if rest[i] == "--digestfile":
            digestfile = rest[i + 1]
            i += 2
            continue
        if not rest[i].startswith("--"):
            pos.append(rest[i])
        i += 1
    src, dst = pos
    m, d = resolve(src)
    state["manifests"][d] = m
    state["tags"][dst[len("docker://"):]] = d
    save()
    if digestfile:
        open(digestfile, "w").write(d)
else:
    sys.exit(f"fake skopeo: unknown command {cmd}")
"""

# A fake gh: "gh api <path> --jq <filter>" applies the filter (with jq) to the JSON
# $FAKE_GH_RESPONSES holds for <path>; a path it doesn't hold fails like an HTTP error.
FAKE_GH = r"""#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >> "$FAKE_REGISTRY.gh.log"
[[ "$1" == api && "$3" == --jq && $# == 4 ]] || { echo "fake gh: $*" >&2; exit 2; }
body="$(jq -c --arg p "$2" '.[$p] // empty' <<< "$FAKE_GH_RESPONSES")"
[[ -n "$body" ]] || { echo "HTTP 404: $2" >&2; exit 1; }
jq -r "$4" <<< "$body"
"""


def _publish_script() -> str:
    return next(s["run"] for s in PUBLISH["steps"] if s.get("name") == "Publish")


def test_pve_assistant_publishes_release_tags():
    pve = next(m for m in PUBLISH["strategy"]["matrix"]["include"] if m["image"] == "pve-assistant")
    assert pve == {"image": "pve-assistant", "pin": "images.pveAssistant", "releases": True,
                   "inputs": "pveAssistant.inputs", "paths": "images/pve-assistant/ bundle.lock"}
    assert all("releases" not in m and "inputs" not in m and "paths" not in m
               for m in PUBLISH["strategy"]["matrix"]["include"] if m is not pve)
    env = next(s["env"] for s in PUBLISH["steps"] if s.get("name") == "Publish")
    assert env["RELEASES"] == "${{ matrix.releases && 'true' || 'false' }}"
    assert env["INPUTS_PIN"] == "${{ matrix.inputs || '' }}"
    assert env["INPUT_PATHS"] == "${{ matrix.paths || '' }}"
    # The paths build.sh hashes: its own folder (Containerfile, build.sh) and bundle.lock.
    build = (ROOT / "images/pve-assistant/build.sh").read_text()
    assert '"$HERE/Containerfile"' in build and '"$HERE/build.sh"' in build and '"$ROOT/bundle.lock"' in build
    lock = yaml.safe_load((ROOT / "bundle.lock").read_text())
    assert "inputs" in lock["pveAssistant"]   # the key the publish message names


REPO = "ghcr.io/owner/dciab-pve-assistant"


def _manifest(raw: str, inputs=None) -> dict:
    return {"raw": raw, "labels": {"io.dciab.inputs": inputs} if inputs else {}}


def _digest(raw: str) -> str:
    import hashlib
    return "sha256:" + hashlib.sha256(raw.encode()).hexdigest()


INPUTS_A = "sha256:" + "a" * 64
INPUTS_B = "sha256:" + "b" * 64


SHA = "c0ffee" * 6 + "abcd"
NEWER = "f" * 40
DOCS_ONLY = ["docs/VERSIONING.md", "README.md"]


def _gh(main_sha=SHA, newer_files=None, status="ahead"):
    """What gh api answers: main's newest commit and, when it moved, the compare."""
    out = {"repos/Owner/dciab/commits/main": {"sha": main_sha}}
    if newer_files is not None:
        out[f"repos/Owner/dciab/compare/{SHA}...{main_sha}"] = {
            "status": status, "files": [{"filename": f} for f in newer_files]}
    return out


def _run_publish(tmp_path, registry: dict, image: dict, dest=REPO + ":9.2.9", releases="true",
                 image_name="pve-assistant", gh=None):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, text in (("skopeo", FAKE_SKOPEO), ("gh", FAKE_GH)):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    state = tmp_path / "registry.json"
    registry.setdefault("manifests", {})
    for tagged, m in list(registry.pop("by_tag", {}).items()):
        registry["manifests"][_digest(m["raw"])] = m
        registry.setdefault("tags", {})[tagged] = _digest(m["raw"])
    registry.setdefault("tags", {})
    state.write_text(json.dumps(registry))
    pub = tmp_path / "publish"
    pub.mkdir()
    (pub / "dest").write_text(dest + "\n")
    (pub / "image.tar").write_text(json.dumps(image))
    env = {"GITHUB_REPOSITORY_OWNER": "Owner", "GITHUB_ACTOR": "bot", "GH_TOKEN": "t", "IMAGE": image_name,
           "PIN": "images.pveAssistant", "RELEASES": releases, "RUNNER_TEMP": str(tmp_path),
           "INPUTS_PIN": "pveAssistant.inputs" if releases == "true" else "",
           "INPUT_PATHS": "images/pve-assistant/ bundle.lock" if releases == "true" else "",
           "GITHUB_REPOSITORY": "Owner/dciab", "GITHUB_SHA": SHA,
           "FAKE_GH_RESPONSES": json.dumps(_gh() if gh is None else gh),
           "FAKE_REGISTRY": str(state),
           "PATH": f"{bin_dir}:{os.path.dirname(sys.executable)}:/usr/bin:/bin"}
    r = subprocess.run(["bash", "-c", "set -euo pipefail\n" + _publish_script()], env=env,
                       capture_output=True, text=True)
    log = (tmp_path / "registry.json.log").read_text() if (tmp_path / "registry.json.log").exists() else ""
    gh_log = tmp_path / "registry.json.gh.log"
    r.gh_calls = gh_log.read_text().splitlines() if gh_log.exists() else []
    return r, json.loads(state.read_text()), log


def test_first_build_of_a_version_is_release_1(tmp_path):
    new = _manifest("new", INPUTS_A)
    r, reg, _ = _run_publish(tmp_path, {}, new)
    assert r.returncode == 0, r.stdout + r.stderr
    assert reg["tags"] == {f"{REPO}:9.2.9-1": _digest("new"), f"{REPO}:9.2.9": _digest("new")}
    assert (f"pin it as bundle.lock images.pveAssistant: {REPO}:9.2.9-1@{_digest('new')}"
            f"  and pveAssistant.inputs: {INPUTS_A}") in r.stdout


def test_a_version_published_before_release_tags_becomes_release_1(tmp_path):
    """Migration: the earlier build keeps a tag (bundle.lock pins it until the new pin lands)."""
    old = _manifest("old")   # no inputs label: built before build.sh labelled its inputs
    r, reg, log = _run_publish(tmp_path, {"by_tag": {f"{REPO}:9.2.9": old}}, _manifest("new", INPUTS_A))
    assert r.returncode == 0, r.stdout + r.stderr
    assert reg["tags"] == {f"{REPO}:9.2.9-1": _digest("old"), f"{REPO}:9.2.9-2": _digest("new"),
                           f"{REPO}:9.2.9": _digest("new")}
    assert _digest("old") in reg["manifests"]
    # -1 is tagged before anything is pushed, and -2 before 9.2.9 moves.
    copies = [line for line in log.splitlines() if line.startswith("copy")]
    assert copies[0].endswith(f"docker://{REPO}:9.2.9-1") and "--preserve-digests" in copies[0]
    assert copies[1].endswith(f"docker://{REPO}:9.2.9-2") and copies[2].endswith(f"docker://{REPO}:9.2.9")


def test_same_inputs_are_already_published(tmp_path):
    cur = _manifest("cur", INPUTS_A)
    r, reg, log = _run_publish(tmp_path, {"by_tag": {f"{REPO}:9.2.9": cur, f"{REPO}:9.2.9-1": cur}},
                               _manifest("rebuilt, other bytes", INPUTS_A))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "already published" in r.stdout
    assert "copy" not in log
    assert set(reg["tags"]) == {f"{REPO}:9.2.9", f"{REPO}:9.2.9-1"}


def test_new_inputs_take_the_next_release_number(tmp_path):
    cur = _manifest("cur", INPUTS_A)
    other = _manifest("other", INPUTS_A)
    r, reg, _ = _run_publish(tmp_path, {"by_tag": {
        f"{REPO}:9.2.9": cur, f"{REPO}:9.2.9-1": other, f"{REPO}:9.2.9-3": cur,
        # Not releases of 9.2.9: ignored.
        f"{REPO}:9.2.9-rc7": other, f"{REPO}:9.2.90-8": other, f"{REPO}:9.2.9-9-x": other, f"{REPO}:9.2.8-5": other,
    }}, _manifest("new", INPUTS_B))
    assert r.returncode == 0, r.stdout + r.stderr
    assert reg["tags"][f"{REPO}:9.2.9-4"] == reg["tags"][f"{REPO}:9.2.9"] == _digest("new")
    assert reg["tags"][f"{REPO}:9.2.9-3"] == _digest("cur") and reg["tags"][f"{REPO}:9.2.9-1"] == _digest("other")


def test_a_release_tag_is_never_overwritten(tmp_path):
    cur = _manifest("cur", INPUTS_A)
    racer = _manifest("racer", INPUTS_B)
    registry = {"by_tag": {f"{REPO}:9.2.9": cur, f"{REPO}:9.2.9-1": cur, f"{REPO}:9.2.9-2": racer},
                "hidden": [f"{REPO}:9.2.9-2"]}   # pushed after this run listed the tags
    r, reg, _ = _run_publish(tmp_path, registry, _manifest("new", INPUTS_B))
    assert r.returncode == 1 and "not overwriting" in r.stdout + r.stderr
    assert reg["tags"][f"{REPO}:9.2.9-2"] == _digest("racer") and reg["tags"][f"{REPO}:9.2.9"] == _digest("cur")


def test_an_image_without_its_inputs_label_isnt_published(tmp_path):
    r, reg, _ = _run_publish(tmp_path, {}, _manifest("new"))
    assert r.returncode == 1 and "io.dciab.inputs" in r.stdout + r.stderr
    assert reg["tags"] == {}


def test_a_version_ending_in_digits_isnt_published(tmp_path):
    r, reg, _ = _run_publish(tmp_path, {}, _manifest("new", INPUTS_A), dest=REPO + ":9.2-1")
    assert r.returncode == 1 and "ambiguous" in r.stdout + r.stderr
    assert reg["tags"] == {}


@pytest.mark.parametrize("published", [True, False])
def test_other_images_keep_one_tag_per_recipe(tmp_path, published):
    repo = "ghcr.io/owner/dciab-backup"
    reg_in = {"by_tag": {f"{repo}:abc123": _manifest("cur")}} if published else {}
    r, reg, _ = _run_publish(tmp_path, reg_in, _manifest("new"), dest=f"{repo}:abc123", releases="false",
                             image_name="backup")
    assert r.returncode == 0, r.stdout + r.stderr
    assert reg["tags"] == {f"{repo}:abc123": _digest("cur" if published else "new")}
    assert ("already published" in r.stdout) == published


def test_the_build_job_checks_the_inputs_label_and_version():
    dest = next(s for s in JOBS["pve-assistant"]["steps"] if s.get("id") == "dest")["run"]
    assert 'io.dciab.inputs' in dest and "-[0-9]+$" in dest


# --- review fix round: reruns, older runs, registry errors ----------------------------------

def _copies(log: str) -> list:
    return [line for line in log.splitlines() if line.startswith("copy")]


def test_a_rerun_after_dying_between_pushes_only_moves_the_version(tmp_path):
    """M1: -2 was pushed, then the run died before 9.2.9 moved. The re-run pushes no -3."""
    old, a = _manifest("old"), _manifest("A", INPUTS_A)
    r, reg, log = _run_publish(tmp_path, {"by_tag": {f"{REPO}:9.2.9": old, f"{REPO}:9.2.9-1": old,
                                                     f"{REPO}:9.2.9-2": a}},
                               _manifest("rebuilt, same inputs", INPUTS_A))
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"{REPO}:9.2.9-3" not in reg["tags"]
    assert reg["tags"][f"{REPO}:9.2.9"] == reg["tags"][f"{REPO}:9.2.9-2"] == _digest("A")
    assert _digest("rebuilt, same inputs") not in reg["manifests"]   # nothing pushed from the archive
    assert [c for c in _copies(log) if "oci-archive:" in c] == []
    assert f"pin it as bundle.lock images.pveAssistant: {REPO}:9.2.9-2@{_digest('A')}" in r.stdout


def test_a_rerun_after_dying_before_the_first_move_creates_the_version(tmp_path):
    """M1, first publish: -1 was pushed, 9.2.9 never was."""
    r, reg, _ = _run_publish(tmp_path, {"by_tag": {f"{REPO}:9.2.9-1": _manifest("A", INPUTS_A)}},
                             _manifest("rebuilt", INPUTS_A))
    assert r.returncode == 0, r.stdout + r.stderr
    assert reg["tags"] == {f"{REPO}:9.2.9-1": _digest("A"), f"{REPO}:9.2.9": _digest("A")}


def test_an_older_run_publishes_nothing_once_a_newer_commit_changed_the_inputs(tmp_path):
    """M2: the newer commit's run publishes its newer build; this one mustn't move 9.2.9 back."""
    a = _manifest("A", INPUTS_A)
    r, reg, log = _run_publish(tmp_path, {"by_tag": {f"{REPO}:9.2.9": a, f"{REPO}:9.2.9-1": a}},
                               _manifest("older", INPUTS_B),
                               gh=_gh(NEWER, DOCS_ONLY + ["images/pve-assistant/Containerfile"]))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "::notice::" in r.stdout and "images/pve-assistant/Containerfile" in r.stdout
    assert log == ""   # not even a login
    assert set(reg["tags"]) == {f"{REPO}:9.2.9", f"{REPO}:9.2.9-1"}
    assert r.gh_calls[1] == f"api repos/Owner/dciab/compare/{SHA}...{NEWER} --jq " \
        ".status, (.files | length), .files[].filename"


def test_a_newer_bundle_lock_change_counts_as_an_input_change(tmp_path):
    r, reg, log = _run_publish(tmp_path, {}, _manifest("older", INPUTS_B), gh=_gh(NEWER, ["bundle.lock"]))
    assert r.returncode == 0 and "::notice::" in r.stdout and log == "", r.stdout + r.stderr


@pytest.mark.parametrize("files", [DOCS_ONLY, ["lib/dciab_seed/plan.py", "images/pve-assistant2/x",
                                               "images/backup/Containerfile", "bundle.lock.bak"]])
def test_an_older_run_still_publishes_when_newer_commits_left_the_inputs_alone(tmp_path, files):
    """A docs-only (or otherwise unrelated) newer commit: this run's build is still the newest."""
    r, reg, _ = _run_publish(tmp_path, {}, _manifest("new", INPUTS_A), gh=_gh(NEWER, files))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "no newer commit changed this image's inputs" in r.stdout
    assert reg["tags"] == {f"{REPO}:9.2.9-1": _digest("new"), f"{REPO}:9.2.9": _digest("new")}


def test_more_files_than_the_compare_lists_count_as_an_input_change(tmp_path):
    r, reg, log = _run_publish(tmp_path, {}, _manifest("new", INPUTS_A),
                               gh=_gh(NEWER, [f"docs/{i}.md" for i in range(300)]))
    assert r.returncode == 0 and "more than 300" in r.stdout and log == "", r.stdout + r.stderr


@pytest.mark.parametrize("gh", [
    {},                                                        # can't read main
    _gh(NEWER),                                                # main moved, compare fails
    _gh(NEWER, DOCS_ONLY, status="diverged"),                  # main isn't ahead of this commit
])
def test_publish_fails_when_it_cant_tell_whether_main_moved_on(tmp_path, gh):
    r, reg, log = _run_publish(tmp_path, {}, _manifest("new", INPUTS_A), gh=gh)
    assert r.returncode != 0 and reg["tags"] == {} and log == "", r.stdout


def test_images_without_releases_publish_whatever_main_is_at(tmp_path):
    """Their tag names the recipe and never moves, so an older run can't roll anything back."""
    repo = "ghcr.io/owner/dciab-backup"
    r, reg, _ = _run_publish(tmp_path, {}, _manifest("new"), dest=f"{repo}:abc123", releases="false",
                             image_name="backup", gh={})
    assert r.returncode == 0, r.stdout + r.stderr
    assert reg["tags"] == {f"{repo}:abc123": _digest("new")} and r.gh_calls == []


def test_a_revert_to_an_earlier_releases_inputs_publishes_a_new_release(tmp_path):
    """A revert on main (A was -2, B is -3 and 9.2.9, main is back on A) publishes -4 and moves
    9.2.9 to it, with a pin line: main's own recipe is always the newest release. Older runs are
    stopped by the compare guard, not here."""
    old, a, b = _manifest("old"), _manifest("A", INPUTS_A), _manifest("B", INPUTS_B)
    r, reg, log = _run_publish(tmp_path, {"by_tag": {f"{REPO}:9.2.9": b, f"{REPO}:9.2.9-1": old,
                                                     f"{REPO}:9.2.9-2": a, f"{REPO}:9.2.9-3": b}},
                               _manifest("A again", INPUTS_A))
    assert r.returncode == 0, r.stdout + r.stderr
    assert reg["tags"][f"{REPO}:9.2.9-4"] == _digest("A again")
    assert reg["tags"][f"{REPO}:9.2.9"] == _digest("A again")
    assert reg["tags"][f"{REPO}:9.2.9-2"] == _digest("A") and "pin it as" in r.stdout


def test_a_registry_error_on_the_release_tag_fails_the_job(tmp_path):
    """Minor 2: only "manifest unknown"/"not found" means the next release tag is free."""
    cur = _manifest("cur", INPUTS_A)
    registry = {"by_tag": {f"{REPO}:9.2.9": cur, f"{REPO}:9.2.9-1": cur},
                "errors": {f"{REPO}:9.2.9-2": "unauthorized: authentication required"}}
    r, reg, log = _run_publish(tmp_path, registry, _manifest("new", INPUTS_B))
    assert r.returncode == 1 and "can't tell whether" in r.stdout + r.stderr
    assert f"{REPO}:9.2.9-2" not in reg["tags"] and reg["tags"][f"{REPO}:9.2.9"] == _digest("cur")
    assert _copies(log) == []


@pytest.mark.parametrize("failing", ["9.2.9", "9.2.9-1"])
def test_a_registry_error_reading_a_digest_fails_the_job(tmp_path, failing):
    """Minor 1: digest_of fails the job instead of comparing an empty digest."""
    a = _manifest("A", INPUTS_A)
    registry = {"by_tag": {f"{REPO}:9.2.9": a, f"{REPO}:9.2.9-1": a},
                "errors": {f"{REPO}:{failing}": "received unexpected HTTP status: 500"}}
    r, reg, log = _run_publish(tmp_path, registry, _manifest("new", INPUTS_B))
    assert r.returncode != 0, r.stdout
    assert set(reg["tags"]) == {f"{REPO}:9.2.9", f"{REPO}:9.2.9-1"} and _copies(log) == []


def test_a_move_that_doesnt_land_fails_the_job(tmp_path):
    """move_to checks the moved tag's digest."""
    registry = {"errors": {f"{REPO}:9.2.9": "received unexpected HTTP status: 500"}}
    r, reg, _ = _run_publish(tmp_path, registry, _manifest("new", INPUTS_A))
    assert r.returncode != 0
    assert reg["tags"][f"{REPO}:9.2.9-1"] == _digest("new")   # the release stays; a re-run moves 9.2.9


def test_no_command_substitution_is_echoed_or_compared_inline():
    """Minor 1: a failure inside "$(...)" in an echo or a [[ ]] wouldn't fail the step."""
    for line in _publish_script().splitlines():
        if re.search(r"\$\((?!\()", line):   # $(...), not $((...))
            assert re.match(r'\s*(local )?\w+="\$\(', line) or "if ! tags=" in line, line


INPUTS_READ = """| jq -r '.Labels["io.dciab.inputs"] // ""'"""


def test_the_build_job_reads_the_saved_label_as_publish_does():
    """Minor 3: every PR reads io.dciab.inputs back from the archive the way publish does."""
    save = next(s for s in JOBS["pve-assistant"]["steps"] if s.get("name", "").startswith("Save the tested image"))
    assert f'skopeo inspect "oci-archive:$RUNNER_TEMP/publish/image.tar" {INPUTS_READ}' in save["run"]
    assert "podman image inspect" in save["run"] and '[[ "$saved" == "$built" ]]' in save["run"]
    script = _publish_script()
    assert f'skopeo inspect "$1" {INPUTS_READ}' in script
    assert 'inputs="$(inputs_of "oci-archive:$dir/image.tar")"' in script


def test_a_revert_after_a_run_died_before_moving_publishes_a_new_release(tmp_path):
    """CodeRabbit on #390: 9.2.9 and -1 hold A, a run pushed -2 (B) and died before moving
    9.2.9, then main reverted to A. The alias still holds A, but it isn't the newest release,
    so this is a new release (-3), not "already published"."""
    a, b = _manifest("A", INPUTS_A), _manifest("B", INPUTS_B)
    r, reg, log = _run_publish(tmp_path, {"by_tag": {f"{REPO}:9.2.9": a, f"{REPO}:9.2.9-1": a,
                                                     f"{REPO}:9.2.9-2": b}},
                               _manifest("A again", INPUTS_A))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "already published" not in r.stdout
    assert reg["tags"][f"{REPO}:9.2.9-3"] == _digest("A again") == reg["tags"][f"{REPO}:9.2.9"]
