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


# --- #250: pve-assistant release tags (<version> and <version>-N), against a fake registry -----

FAKE_SKOPEO = '#!/usr/bin/env python3\n"""A fake skopeo for tests/test_ci_publish.py: a registry kept in the JSON file $FAKE_REGISTRY.\n\n{"tags": {"repo:tag": "sha256:..."}, "manifests": {"sha256:...": {"raw": "...", "labels": {...}}},\n "hidden": ["repo:tag", ...]}   # tags list-tags leaves out (another publish racing this one)\n\nAn oci-archive is a JSON file {"raw": "...", "labels": {...}}. Every call is appended to\n$FAKE_REGISTRY.log, one per line.\n"""\nimport hashlib\nimport json\nimport os\nimport sys\n\nstate_path = os.environ["FAKE_REGISTRY"]\nstate = json.load(open(state_path))\nargs = sys.argv[1:]\nwith open(state_path + ".log", "a") as log:\n    log.write(" ".join(args) + "\\n")\n\n\ndef digest(raw):\n    return "sha256:" + hashlib.sha256(raw.encode()).hexdigest()\n\n\ndef resolve(ref):\n    """(manifest, digest) for docker://ref or oci-archive:path, or exit like skopeo."""\n    if ref.startswith("oci-archive:"):\n        m = json.load(open(ref[len("oci-archive:"):]))\n        return m, digest(m["raw"])\n    name = ref[len("docker://"):]\n    if "@" in name:\n        d = name.split("@", 1)[1]\n    else:\n        d = state["tags"].get(name)\n    if not d or d not in state["manifests"]:\n        sys.exit(f"manifest unknown: {name}")\n    return state["manifests"][d], d\n\n\ndef save():\n    json.dump(state, open(state_path, "w"))\n\n\ncmd, rest = args[0], args[1:]\nif cmd == "login":\n    sys.stdin.read()\nelif cmd == "inspect":\n    raw = "--raw" in rest\n    m, d = resolve([a for a in rest if not a.startswith("--")][0])\n    if raw:\n        sys.stdout.write(m["raw"])\n    else:\n        print(json.dumps({"Digest": d, "Labels": m.get("labels") or None}))\nelif cmd == "list-tags":\n    repo = rest[0][len("docker://"):]\n    tags = [t.split(":", 1)[1] for t in state["tags"]\n            if t.split(":", 1)[0] == repo and t not in state.get("hidden", [])]\n    if not tags:\n        sys.exit("name unknown: repository name not known to registry")\n    print(json.dumps({"Repository": repo, "Tags": sorted(tags)}))\nelif cmd == "copy":\n    digestfile = None\n    pos = []\n    i = 0\n    while i < len(rest):\n        if rest[i] == "--digestfile":\n            digestfile = rest[i + 1]\n            i += 2\n            continue\n        if not rest[i].startswith("--"):\n            pos.append(rest[i])\n        i += 1\n    src, dst = pos\n    m, d = resolve(src)\n    state["manifests"][d] = m\n    state["tags"][dst[len("docker://"):]] = d\n    save()\n    if digestfile:\n        open(digestfile, "w").write(d)\nelse:\n    sys.exit(f"fake skopeo: unknown command {cmd}")\n'


def _publish_script() -> str:
    return next(s["run"] for s in PUBLISH["steps"] if s.get("name") == "Publish")


def test_pve_assistant_publishes_release_tags():
    pve = next(m for m in PUBLISH["strategy"]["matrix"]["include"] if m["image"] == "pve-assistant")
    assert pve == {"image": "pve-assistant", "pin": "images.pveAssistant", "releases": True}
    assert all("releases" not in m for m in PUBLISH["strategy"]["matrix"]["include"] if m is not pve)
    env = next(s["env"] for s in PUBLISH["steps"] if s.get("name") == "Publish")
    assert env["RELEASES"] == "${{ matrix.releases && 'true' || 'false' }}"


REPO = "ghcr.io/owner/dciab-pve-assistant"


def _manifest(raw: str, inputs=None) -> dict:
    return {"raw": raw, "labels": {"io.dciab.inputs": inputs} if inputs else {}}


def _digest(raw: str) -> str:
    import hashlib
    return "sha256:" + hashlib.sha256(raw.encode()).hexdigest()


INPUTS_A = "sha256:" + "a" * 64
INPUTS_B = "sha256:" + "b" * 64


def _run_publish(tmp_path, registry: dict, image: dict, dest=REPO + ":9.2.9", releases="true",
                 image_name="pve-assistant"):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "skopeo").write_text(FAKE_SKOPEO)
    (bin_dir / "skopeo").chmod(0o755)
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
           "FAKE_REGISTRY": str(state),
           "PATH": f"{bin_dir}:{os.path.dirname(sys.executable)}:/usr/bin:/bin"}
    r = subprocess.run(["bash", "-c", "set -euo pipefail\n" + _publish_script()], env=env,
                       capture_output=True, text=True)
    log = (tmp_path / "registry.json.log").read_text() if (tmp_path / "registry.json.log").exists() else ""
    return r, json.loads(state.read_text()), log


def test_first_build_of_a_version_is_release_1(tmp_path):
    new = _manifest("new", INPUTS_A)
    r, reg, _ = _run_publish(tmp_path, {}, new)
    assert r.returncode == 0, r.stdout + r.stderr
    assert reg["tags"] == {f"{REPO}:9.2.9-1": _digest("new"), f"{REPO}:9.2.9": _digest("new")}
    assert f"pin it as bundle.lock images.pveAssistant: {REPO}:9.2.9-1@{_digest('new')}" in r.stdout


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
