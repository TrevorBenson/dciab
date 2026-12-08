"""build/inventory.py: the images a site needs."""

import sys

import pytest
import yaml

from conftest import ROOT

sys.path.insert(0, str(ROOT / "build"))

from inventory import BUILT, images_in, inventory, normalize, unpublished  # noqa: E402
from inventory import main as inventory_main  # noqa: E402


def test_normalize_spells_out_docker_hub():
    assert normalize("nginx:1") == "docker.io/library/nginx:1"
    assert normalize("rancher/foo:1") == "docker.io/rancher/foo:1"
    assert normalize("quay.io/a/b:1") == "quay.io/a/b:1"
    assert normalize("localhost/x:1") == "localhost/x:1"
    assert normalize("registry:5000/x:1") == "registry:5000/x:1"
    # The shared rule (dciab_archive.refs, #248): docker.io/<name> and index.docker.io too.
    assert normalize("docker.io/nginx:1") == "docker.io/library/nginx:1"
    assert normalize("index.docker.io/rancher/foo:1") == "docker.io/rancher/foo:1"


def test_images_in_finds_containers_and_init_containers():
    doc = yaml.safe_load("""
    spec:
      template:
        spec:
          initContainers: [{name: a, image: "a:1"}]
          containers: [{name: b, image: "quay.io/b:2"}, {name: c, image: ""}]
    """)
    assert sorted(images_in(doc)) == ["a:1", "quay.io/b:2"]


def test_inventory_records_sources(tmp_path):
    lock = yaml.safe_load((ROOT / "bundle.lock").read_text())
    lock["imageDigests"] = {}  # tag-only images stay tag-only here; pin_tags has its own test
    lock["clusterAPI"]["imageOverrides"] = {}  # these manifests are made up; overrides have their own test
    d = tmp_path / "provider-v1"
    d.mkdir()
    (d / "components.yaml").write_text(
        "kind: Deployment\nspec: {template: {spec: {containers: [{name: m, image: 'registry.k8s.io/x:v1'}]}}}\n")
    extra = tmp_path / "cilium.yaml"
    extra.write_text("kind: DaemonSet\nspec: {template: {spec: {containers: [{name: c, image: 'quay.io/cilium/cilium:v1@sha256:" + "a" * 64 + "'}]}}}\n")
    kubeadm = tmp_path / "kubeadm.txt"
    kubeadm.write_text("registry.k8s.io/kube-apiserver:v1.36.6\nregistry.k8s.io/kube-proxy:v1.36.6\nregistry.k8s.io/pause:3.10\n")
    found = inventory(lock, [d], [extra], kubeadm, ["kindest/node:v1.37.0=kind"])
    assert found["registry.k8s.io/x:v1"] == {"provider-v1/components.yaml"}
    assert found["registry.k8s.io/kube-apiserver:v1.36.6"] == {f"kubeadm {lock['kubernetes']['version']}"}
    assert found["docker.io/kindest/node:v1.37.0"] == {"kind"}
    assert not any("kube-proxy" in ref for ref in found)
    assert any(ref.startswith("quay.io/cilium/cilium") for ref in found)
    assert any(src == {"bundle.lock images.kubeVip"} for src in found.values())


def test_every_digest_pinned_image_in_bundle_lock_is_listed():
    lock = yaml.safe_load((ROOT / "bundle.lock").read_text())
    found = inventory(lock, [], [], None)
    assert any("kindest/node" in ref for ref in found)
    assert any("kube-vip" in ref for ref in found)
    assert all("@sha256:" in ref for ref in found)


BUILD_TIME = ("day0.images.chronyBase", "backupImage.base", "nodeImages.bootc.baseImage",
              "nodeImages.bootc.bootcImageBuilder", "pveAssistant.baseImage")


def test_one_list_of_build_bases_for_the_archive_and_the_digest_check():
    """#249: NOT_SHIPPED leaves out exactly the bases hack/check_image_digests.py checks."""
    import inventory as inv
    import check_image_digests as cid      # hack/ is on sys.path through build/inventory.py
    assert inv.BUILD_INPUTS is cid.BUILD_INPUTS and set(cid.BUILD_INPUTS) == set(BUILD_TIME)
    assert set(inv.NOT_SHIPPED) == {"labRunner", "labTools", "nodeImages.published.disks", *BUILD_TIME}
    lock = yaml.safe_load((ROOT / "bundle.lock").read_text())
    assert set(BUILD_TIME) <= set(cid.pinned_images(lock))


def test_build_time_bases_are_not_in_the_archive():
    """#250: build inputs of DCiaB's own images never reach a site; the real lock pins each by digest."""
    lock = yaml.safe_load((ROOT / "bundle.lock").read_text())
    found = inventory(lock, [], [], None)
    sources = {s for srcs in found.values() for s in srcs}
    for path in BUILD_TIME:
        node = lock
        for key in path.split("."):
            node = node[key]
        assert "@sha256:" in node, path
        assert f"bundle.lock {path}" not in sources, path
    assert not any("bootc-image-builder" in r or "rocky-bootc-base" in r or "rockylinux:10-minimal" in r
                   or "debian:trixie-slim" in r for r in found)
    # What the site runs stays: the images built from those bases.
    for path in ("images.pveAssistant", "images.backup", "day0.images.chrony"):
        assert f"bundle.lock {path}" in sources, path


def test_a_release_tagged_pve_assistant_is_listed_and_counts_as_published():
    lock = yaml.safe_load((ROOT / "bundle.lock").read_text())
    ref = "ghcr.io/example/dciab-pve-assistant:9.2.9-2@sha256:" + "e" * 64
    lock["images"]["pveAssistant"] = ref
    assert "images.pveAssistant" not in unpublished(lock)
    assert inventory(lock, [], [], None)[ref] == {"bundle.lock images.pveAssistant"}


def test_unresolved_variables_and_empty_folders_are_errors(tmp_path):
    import pytest

    from inventory import InventoryError

    lock = yaml.safe_load((ROOT / "bundle.lock").read_text())
    with pytest.raises(InventoryError, match="no manifests"):
        inventory(lock, [tmp_path / "missing"], [], None)
    d = tmp_path / "p"
    d.mkdir()
    (d / "c.yaml").write_text("image: registry.k8s.io/x:${NOT_IN_LOCK}\n")
    with pytest.raises(InventoryError, match="NOT_IN_LOCK"):
        inventory(lock, [d], [], None)


def test_lock_pins_every_kubeadm_image():
    """The bundle's control plane images (minus kube-proxy) all have imageDigests."""
    lock = yaml.safe_load((ROOT / "bundle.lock").read_text())
    v = lock["kubernetes"]["version"]
    for name in ("kube-apiserver", "kube-controller-manager", "kube-scheduler"):
        assert f"registry.k8s.io/{name}:{v}" in lock["imageDigests"], f"pin {name}:{v} in imageDigests"


CHRONY = "ghcr.io/example/dciab-day0-chrony:4.6-1.el10-0123456789ab@sha256:" + "c" * 64


def test_pinned_chrony_image_is_in_the_archive():
    """DCiaB's chrony image is built at archive build time and shipped like any pinned image (#67)."""
    lock = yaml.safe_load((ROOT / "bundle.lock").read_text())
    lock["day0"]["images"]["chrony"] = CHRONY
    found = inventory(lock, [], [], None)
    assert found[CHRONY] == {"bundle.lock day0.images.chrony"}
    assert "day0.images.chrony" not in unpublished(lock)


def test_kea_image_is_in_the_archive_and_isnt_built_by_dciab():
    """Day 0 DHCP's image is ISC's own, pinned by digest and shipped like CoreDNS (#210)."""
    lock = yaml.safe_load((ROOT / "bundle.lock").read_text())
    kea = lock["day0"]["images"]["kea"]
    assert kea.startswith("docker.cloudsmith.io/isc/docker/kea-dhcp4:") and "@sha256:" in kea
    assert inventory(lock, [], [], None)[kea] == {"bundle.lock day0.images.kea"}
    assert "day0.images.kea" not in BUILT


def test_unpublished_built_images_block_the_full_archive(capsys):
    lock = yaml.safe_load((ROOT / "bundle.lock").read_text())
    lock["day0"]["images"]["chrony"] = ""
    lock["images"]["pveAssistant"] = "ghcr.io/example/dciab-pve-assistant:9"   # tag only
    lock["images"]["backup"] = ""
    assert unpublished(lock) == ["images.pveAssistant", "images.backup", "day0.images.chrony"]
    assert set(BUILT) == {"images.pveAssistant", "images.backup", "day0.images.chrony"}
    real = yaml.safe_load((ROOT / "bundle.lock").read_text())
    rc = inventory_main(["--require-built"])
    if unpublished(real):
        assert rc == 1 and "not pinned by digest yet" in capsys.readouterr().err
    else:
        assert rc == 0


def test_full_archive_requires_the_built_images():
    payload = (ROOT / "build" / "payload.sh").read_text()
    assert "build/inventory.py" in payload and "--require-built" in payload
    assert "nodes" in payload and payload.count("--require-built") >= 2
    for name in ("archive.yml", "release.yml"):
        assert "build/payload.sh" in (ROOT / ".github" / "workflows" / name).read_text(), name


def test_test_tooling_build_bases_and_node_disks_are_not_shipped():
    d = "@sha256:" + "c" * 64
    lock = {
        "images": {"kubeVip": "ghcr.io/kube-vip/kube-vip:v1.3.1" + d},
        "labRunner": {"image": "ghcr.io/x/dciab-lab-runner" + d, "disk": "ghcr.io/x/dciab-lab-runner-disk" + d},
        "pveAssistant": {"baseImage": "docker.io/library/debian:trixie-slim" + d},
        "nodeImages": {"published": {"image": "ghcr.io/x/dciab-node:v1.36.6-abc" + d,
                                     "disks": {"proxmox": {"ref": "ghcr.io/x/dciab-node-disk:v1.36.6-abc" + d}}}},
        "kubernetes": {"version": "v1.36.6"},
        "clusterAPI": {"variables": {}},
    }
    found = inventory(lock, [], [], None)
    assert any("kube-vip" in r for r in found)
    assert any("dciab-node:" in r for r in found), "the published node OCI image ships"
    assert not any("lab-runner" in r or "debian" in r or "dciab-node-disk" in r for r in found)


def test_real_lock_ships_no_lab_runner():
    lock = yaml.safe_load((ROOT / "bundle.lock").read_text())
    assert not any("lab-runner" in ref for ref in inventory(lock, [], [], None))


def test_ipam_images_are_in_the_archive_and_arent_built_by_dciab():
    """Day 0 IPAM's images are upstream's own (netbox-docker, postgres, valkey), pinned by digest
    and shipped like Kea's (ADR 0012)."""
    lock = yaml.safe_load((ROOT / "bundle.lock").read_text())
    found = inventory(lock, [], [], None)
    for key, repo in (("netbox", "docker.io/netboxcommunity/netbox:v4."), ("postgres", "docker.io/library/postgres:"),
                      ("valkey", "docker.io/valkey/valkey:")):
        ref = lock["day0"]["images"][key]
        assert ref.startswith(repo) and "@sha256:" in ref
        assert found[ref] == {f"bundle.lock day0.images.{key}"}
        assert f"day0.images.{key}" not in BUILT


def test_inventory_takes_the_override_not_the_upstream_image(tmp_path):
    """clusterAPI.imageOverrides: the archive carries DCiaB's image, not the one the manifest names,
    and an override no manifest uses stops the build (a provider bump that drops it)."""
    lock = yaml.safe_load((ROOT / "bundle.lock").read_text())
    ours = "ghcr.io/example/capx:v1-dciab.1@sha256:" + "b" * 64
    lock["clusterAPI"]["imageOverrides"] = {"ghcr.io/up/capx:v1": ours}
    d = tmp_path / "infrastructure-x"
    d.mkdir()
    (d / "infrastructure-components.yaml").write_text(
        "kind: Deployment\nspec:\n  template:\n    spec:\n      containers:\n      - name: m\n        image: ghcr.io/up/capx:v1\n")
    found = inventory(lock, [d], [], None)
    assert ours in found and not any(ref.startswith("ghcr.io/up/capx") for ref in found)
    (d / "infrastructure-components.yaml").write_text(
        "kind: Deployment\nspec:\n  template:\n    spec:\n      containers:\n      - name: m\n        image: ghcr.io/up/capx:v2\n")
    from inventory import InventoryError
    with pytest.raises(InventoryError, match="no manifest uses: ghcr.io/up/capx:v1"):
        inventory(lock, [d], [], None)
