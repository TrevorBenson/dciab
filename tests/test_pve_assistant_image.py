"""images/pve-assistant: its inputs label, and the release-tagged pin every reader of
bundle.lock images.pveAssistant accepts (#250, docs/VERSIONING.md "Image release tags")."""

import hashlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from conftest import ROOT

sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "build"))

LOCK = yaml.safe_load((ROOT / "bundle.lock").read_text())
BUILD = ROOT / "images" / "pve-assistant" / "build.sh"
D = "sha256:" + "e" * 64
RELEASE_REF = "ghcr.io/trevorbenson/dciab-pve-assistant:9.2.9-2@" + D


def _inputs(build: Path = BUILD) -> dict:
    r = subprocess.run([str(build), "--print-inputs"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return dict(line.split("=", 1) for line in r.stdout.splitlines())


def test_print_inputs_labels_every_input_and_their_sha256():
    labels = _inputs()
    p = LOCK["pveAssistant"]
    containerfile = "sha256:" + hashlib.sha256((BUILD.parent / "Containerfile").read_bytes()).hexdigest()
    build_script = "sha256:" + hashlib.sha256(BUILD.read_bytes()).hexdigest()
    assert labels["io.dciab.inputs.base"] == p["baseImage"]
    assert labels["io.dciab.inputs.keyringSHA256"] == p["keyringSHA256"]
    assert labels["io.dciab.inputs.repository"] == p["repository"]
    assert labels["io.dciab.inputs.version"] == p["version"]
    assert labels["io.dciab.inputs.containerfile"] == containerfile
    assert labels["io.dciab.inputs.buildScript"] == build_script
    text = (f"base={p['baseImage']}\nkeyringURL={p['keyringURL']}\nkeyringSHA256={p['keyringSHA256']}\nrepository={p['repository']}\n"
            f"version={p['version']}\ncontainerfile={containerfile}\nbuildScript={build_script}\n")
    assert labels["io.dciab.inputs"] == "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def _copy_recipe(tmp_path, lock):
    (tmp_path / "images").mkdir()
    shutil.copytree(BUILD.parent, tmp_path / "images" / "pve-assistant")
    (tmp_path / "bundle.lock").write_text(yaml.safe_dump(lock))
    return tmp_path / "images" / "pve-assistant" / "build.sh"


@pytest.mark.parametrize("change", ["base", "containerfile", "build.sh", "version", "same", "recorded inputs"])
def test_the_inputs_label_changes_only_with_an_input(tmp_path, change):
    lock = yaml.safe_load((ROOT / "bundle.lock").read_text())
    if change == "base":
        lock["pveAssistant"]["baseImage"] = lock["pveAssistant"]["baseImage"].split("@")[0] + "@sha256:" + "0" * 64
    elif change == "version":
        lock["pveAssistant"]["version"] = "9.2.10"
    elif change == "recorded inputs":   # pveAssistant.inputs records the label: not an input itself
        lock["pveAssistant"]["inputs"] = "sha256:" + "f" * 64
    build = _copy_recipe(tmp_path, lock)
    if change in ("containerfile", "build.sh"):   # a comment-only edit counts too (docs/VERSIONING.md)
        f = build.parent / ("Containerfile" if change == "containerfile" else "build.sh")
        f.write_text(f.read_text() + "# a change\n")
    before, after = _inputs()["io.dciab.inputs"], _inputs(build)["io.dciab.inputs"]
    assert (before == after) == (change in ("same", "recorded inputs"))


def test_recorded_inputs_are_a_label_value_or_empty():
    """pveAssistant.inputs: io.dciab.inputs of the pinned image, or empty for a build made
    before the label (#250)."""
    recorded = LOCK["pveAssistant"]["inputs"]
    assert recorded == "" or re.fullmatch(r"sha256:[0-9a-f]{64}", recorded), recorded


def test_build_labels_the_image_with_its_inputs():
    text = BUILD.read_text()
    assert '"${label_args[@]}"' in text.split("podman build", 1)[1].split("\n", 1)[0]


def test_pinned_tag_names_the_pinned_assistant_version():
    """The tag is <version> or <version>-N; with -N dropped it is pveAssistant.version."""
    ref = LOCK["images"]["pveAssistant"]
    m = re.fullmatch(r"ghcr\.io/trevorbenson/dciab-pve-assistant:(?P<tag>[A-Za-z0-9_.-]+)@sha256:[0-9a-f]{64}", ref)
    assert m, ref
    assert re.sub(r"-[0-9]+$", "", m["tag"]) == LOCK["pveAssistant"]["version"]


@pytest.mark.pin_lag
def test_pinned_assistant_is_a_release_tag():
    """bundle.lock pins a release (<version>-N), which never moves. Fails after #250 merges
    until the release main publishes is pinned in a follow-up PR."""
    ref = LOCK["images"]["pveAssistant"]
    version = re.escape(LOCK["pveAssistant"]["version"])
    assert re.search(rf":{version}-[0-9]+@sha256:[0-9a-f]{{64}}$", ref), \
        "pin the release tag CI's publish job printed: images.pveAssistant: <repo>:<version>-N@sha256:..."


@pytest.mark.pin_lag
def test_pinned_assistant_is_built_from_these_inputs():
    """pveAssistant.inputs is the pinned image's io.dciab.inputs; it must be what these pins and
    this recipe compute, or the pin is a build of older inputs. Fails after an input changes
    until the release main publishes is pinned: images.pveAssistant and pveAssistant.inputs,
    both from the publish job's message."""
    assert LOCK["pveAssistant"].get("inputs") == _inputs()["io.dciab.inputs"], \
        "images/pve-assistant's inputs changed: pin the release CI publishes on main, " \
        "images.pveAssistant and pveAssistant.inputs (build.sh --print-inputs)"


# --- every reader of images.pveAssistant accepts the release-tagged form ----------------------

def test_preload_takes_a_release_tagged_assistant(tmp_path):
    from dciab_media import preload
    lock = yaml.safe_load((ROOT / "bundle.lock").read_text())
    lock["images"]["pveAssistant"] = RELEASE_REF
    refs = preload.day0_refs(lock)
    assert refs["pveAssistant"] == RELEASE_REF
    (tmp_path / "images.yaml").write_text(yaml.safe_dump({"images": [{"image": RELEASE_REF, "name": "pve-2"}]}))
    found, missing = preload.day0_match(tmp_path, {"pveAssistant": RELEASE_REF})
    assert found == [{"image": RELEASE_REF, "name": "pve-2"}] and not missing


def test_seed_and_hypervisors_find_a_release_tagged_assistant_in_the_payload(tmp_path, monkeypatch):
    from dciab_hypervisors import cli
    from dciab_seed.plan import find_image, payload_images, registry_tag
    (tmp_path / "images").mkdir()
    (tmp_path / "images.yaml").write_text(yaml.safe_dump({"images": [{"image": RELEASE_REF, "name": "pve-2"}]}))
    entry = find_image(payload_images(tmp_path), RELEASE_REF)
    assert entry["tag"] == "9.2.9-2" and registry_tag(entry) == "9.2.9-2"
    monkeypatch.delenv("DCIAB_PVE_ASSISTANT_IMAGE", raising=False)
    monkeypatch.setenv("DCIAB_PAYLOAD", str(tmp_path))
    calls = []

    def podman(cmd):
        calls.append(list(cmd))
        if cmd[:3] == ["podman", "image", "exists"] and not any(c[:2] == ["podman", "tag"] for c in calls):
            raise subprocess.CalledProcessError(1, cmd)
        return subprocess.CompletedProcess(cmd, 0, "sha256:pulled\n", "")
    assert cli.assistant_image(ROOT, {"images": {"pveAssistant": RELEASE_REF}}, run=podman) == "sha256:pulled"
    assert calls[1] == ["podman", "pull", "-q", f"oci:{tmp_path / 'images'}:pve-2"]
    assert calls[2] == ["podman", "tag", "sha256:pulled", RELEASE_REF.partition("@")[0]]
    assert calls[3] == ["podman", "image", "exists", RELEASE_REF]


def test_the_archive_names_a_release_tagged_assistant():
    import archive
    assert archive.split_ref(RELEASE_REF) == ("ghcr.io/trevorbenson/dciab-pve-assistant", "9.2.9-2", D)
    assert archive.layout_name(RELEASE_REF).startswith("ghcr.io_trevorbenson_dciab-pve-assistant_9.2.9-2_")


def test_print_pins_names_the_pinned_base_the_build_used(tmp_path):
    """#249: with a pinned base, --print-pins printed the digest its tag serves now next to the
    version and keyring of an image built from the old pin. It prints the pin it built from."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    (bin_dir / "podman").write_text('#!/bin/bash\necho "podman $*" >>"$CALLS"\n'
                                    'case "$*" in *dpkg-query*) printf 9.9.9;; *sha256sum*) echo "abc  /k";; esac\n')
    (bin_dir / "skopeo").write_text('#!/bin/bash\necho "skopeo $*" >>"$CALLS"\necho moved\n')
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "CALLS": str(calls)}
    r = subprocess.run([str(BUILD), "--print-pins"], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    base = LOCK["pveAssistant"]["baseImage"]
    assert "@sha256:" in base
    assert f'baseImage: "{base}"' in r.stderr and 'version: "9.9.9"' in r.stderr
    assert "skopeo" not in calls.read_text()
