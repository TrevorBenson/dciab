import importlib.util
import os
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "hack" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rc = _load("render_components")
LOCK = yaml.safe_load((ROOT / "bundle.lock").read_text())
CRDS = _load("fetch_crds").cache_dir(LOCK)


def test_both_default_forms_and_explicit_values():
    text, missing = rc.substitute("a=${A:=1} b=${B=\"\"} c=${C} d=${D:=x}", {"C": "3", "D": "set"})
    assert text == 'a=1 b="" c=3 d=set'
    assert missing == []


def test_missing_values_are_reported():
    _, missing = rc.substitute("${NEEDED} ${ALSO}", {})
    assert missing == ["NEEDED", "ALSO"]


def test_environment_overrides_lock_values():
    values = rc.values_from(LOCK, {"VSPHERE_USERNAME": "from-env", "UNRELATED": "x"})
    assert values["VSPHERE_USERNAME"] == "from-env"
    assert "UNRELATED" not in values


def test_cluster_topology_is_enabled_everywhere():
    values = rc.values_from(LOCK, {})
    assert values["CLUSTER_TOPOLOGY"] == "true" and values["ClusterTopology"] == "true"


@pytest.mark.skipif(not CRDS.is_dir() and not os.environ.get("CI"), reason="run hack/fetch_crds.py first")
def test_every_pinned_component_renders_completely():
    values = rc.values_from(LOCK, {})
    files = [p for pattern in ("cluster-api-*/*.yaml", "infrastructure-*/*.yaml", "ipam-*/*.yaml")
             for p in CRDS.glob(pattern)]
    assert files
    for f in files:
        text, missing = rc.substitute(f.read_text(), values)
        assert missing == [], f"{f.name}: {missing}"
        assert not rc.VARIABLE.search(text), f.name
        assert re.findall(r"ClusterTopology=(\w+)", text) in ([], ["true"]), f.name


def test_empty_value_takes_a_colon_equals_default_but_not_an_equals_default():
    text, _ = rc.substitute("${A:=fallback} ${B=fallback}", {"A": "", "B": ""})
    assert text == "fallback "


def test_values_that_could_inject_yaml_are_refused():
    lock = {"clusterAPI": {"variables": {"VSPHERE_PASSWORD": ""}}}
    with pytest.raises(rc.UnsafeValue):
        rc.values_from(lock, {"VSPHERE_PASSWORD": "x\n---\nkind: ClusterRoleBinding"})
    with pytest.raises(rc.UnsafeValue):
        rc.values_from(lock, {"VSPHERE_PASSWORD": "a b"})
    assert rc.values_from(lock, {"VSPHERE_PASSWORD": "s3cr3t@x"})["VSPHERE_PASSWORD"] == "s3cr3t@x"


fc = _load("fetch_crds")


def test_every_downloaded_file_has_a_pinned_checksum():
    keys = {fc.checksum_key(url) for _, _, url in fc.release_files(LOCK)}
    pinned = set(LOCK["checksums"])
    assert keys <= pinned, sorted(keys - pinned)


def test_a_changed_file_is_refused():
    url = next(url for _, _, url in fc.release_files(LOCK))
    with pytest.raises(fc.ChecksumError, match="find out why"):
        fc.verified(url, b"tampered", LOCK["checksums"])
    with pytest.raises(fc.ChecksumError, match="no checksum pinned"):
        fc.verified("https://github.com/x/y/releases/download/v1/z.yaml", b"", LOCK["checksums"])


def test_image_overrides_swap_only_the_named_image():
    ours = "ghcr.io/example/capx:v1-dciab.1@sha256:" + "c" * 64
    text = ("containers:\n- image: ghcr.io/up/capx:v1\n- image: \"ghcr.io/up/capx:v1\"\n"
            "- image: ghcr.io/up/capx:v10\n- image: ghcr.io/up/other:v1\n")
    out, used = rc.replace_images(text, {"ghcr.io/up/capx:v1": ours})
    assert out.count(ours) == 2 and "ghcr.io/up/capx:v10" in out and "ghcr.io/up/other:v1" in out
    assert used == ["ghcr.io/up/capx:v1", "ghcr.io/up/capx:v1"]


def test_image_overrides_must_be_pinned_by_digest():
    lock = {"clusterAPI": {"imageOverrides": {"ghcr.io/up/capx:v1": "ghcr.io/example/capx:v1"}}}
    with pytest.raises(rc.BadOverride, match="ghcr.io/up/capx:v1"):
        rc.overrides_from(lock)


def test_capmox_runs_dciabs_build_with_the_pve_9_2_31_fix():
    """CAPMOX v0.9.2 can't delete VMs on Proxmox VE 9.2.31+ (bundle.lock says why): the pinned
    manifest's image is swapped for DCiaB's build, and the render uses every override."""
    overrides = rc.overrides_from(LOCK)
    capmox = "ghcr.io/ionos-cloud/cluster-api-provider-proxmox:v0.9.2"
    assert overrides[capmox].startswith("ghcr.io/trevorbenson/cluster-api-provider-proxmox:v0.9.2-dciab.1@sha256:")
    files = sorted(CRDS.glob("infrastructure-proxmox-*/*.yaml"))
    if not files:
        pytest.skip("provider manifests not fetched (hack/fetch_crds.py)")
    text, _ = rc.substitute(files[0].read_text(), rc.values_from(LOCK, {}))
    out, used = rc.replace_images(text, overrides)
    assert used and capmox not in out and overrides[capmox] in out


def test_image_overrides_skip_comments_annotations_and_other_keys():
    ours = "ghcr.io/example/capx:v1-dciab.1@sha256:" + "d" * 64
    text = ("# image: ghcr.io/up/capx:v1\nmetadata:\n  annotations:\n    note: \"image: ghcr.io/up/capx:v1\"\n"
            "spec:\n  sidecar-image: ghcr.io/up/capx:v1\n  containers:\n  - name: m\n    image: ghcr.io/up/capx:v1\n")
    out, used = rc.replace_images(text, {"ghcr.io/up/capx:v1": ours})
    assert used == ["ghcr.io/up/capx:v1"] and out.count(ours) == 1 and out.count("ghcr.io/up/capx:v1") == 3
