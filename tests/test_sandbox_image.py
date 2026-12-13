"""CRI-O runs every pod with its pause image. CRI-O's packaged default can be another tag than
kubeadm's (pause:3.10.1 vs 3.10.2 on Kubernetes v1.36), which an offline site wouldn't have: lab
run 49043047551's nodes reached for both. So bundle.lock names kubeadm's, the archive holds it,
and every class sets it as CRI-O's pause_image before kubeadm runs."""
import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "build"))
sys.path.insert(0, str(ROOT / "lib"))

from inventory import inventory  # noqa: E402

LOCK = yaml.safe_load((ROOT / "bundle.lock").read_text())
SANDBOX = LOCK["kubernetes"]["sandboxImage"]


def test_bundle_lock_names_kubeadms_pause_image_and_pins_it():
    assert re.fullmatch(r"registry\.k8s\.io/pause:\d+\.\d+(\.\d+)?", SANDBOX)
    assert SANDBOX in LOCK["imageDigests"], "pin it: build/archive.py digests"


def test_the_archive_holds_it_even_without_kubeadms_list():
    found = inventory(LOCK, [], [], None)
    assert any(ref.startswith(SANDBOX + "@") or ref == SANDBOX for ref in found)


@pytest.mark.parametrize("provider", ["proxmox", "vsphere", "metal3"])
def test_every_class_sets_crios_pause_image_before_kubeadm(provider):
    docs = list(yaml.safe_load_all((ROOT / f"charts/capi-clusterclasses/classes/r1/{provider}.yaml").read_text()))
    cc = next(d for d in docs if d and d["kind"] == "ClusterClass")
    variable = next(v for v in cc["spec"]["variables"] if v["name"] == "sandboxImage")
    assert variable["required"] is True
    names = [p["name"] for p in cc["spec"]["patches"]]
    assert names.index("sandboxImage") > names.index("nodeBase")   # nodeBase makes the files list
    patch = cc["spec"]["patches"][names.index("sandboxImage")]
    kinds = {d["selector"]["kind"]: d["jsonPatches"] for d in patch["definitions"]}
    assert set(kinds) == {"KubeadmControlPlaneTemplate", "KubeadmConfigTemplate"}
    for kind, ops in kinds.items():
        file_op, restart = ops
        assert file_op["path"].endswith("/files/-") and restart["path"].endswith("/preKubeadmCommands/-")
        body = yaml.safe_load(file_op["valueFrom"]["template"].replace("{{ .sandboxImage | quote }}", '"x"'))
        assert body["path"].startswith("/etc/crio/crio.conf.d/") and 'pause_image = "x"' in body["content"]
        assert "[crio.image]" in body["content"] and restart["value"] == "systemctl restart crio"


def test_every_cluster_gets_it_from_bundle_lock():
    from conftest import EXAMPLES, load_example
    from dciab_cluster.values import cluster_names, cluster_values
    ca = "-----BEGIN CERTIFICATE-----\nMIIBdummy\n-----END CERTIFICATE-----\n"
    for name in EXAMPLES:
        doc = load_example(name)
        for cluster in cluster_names(doc):
            assert cluster_values(doc, cluster, ca)["nodes"]["sandboxImage"] == SANDBOX
    text = (ROOT / "charts/capi-cluster/templates/cluster.yaml").read_text()
    assert "- name: sandboxImage" in text and "$v.nodes.sandboxImage" in text


def test_the_lab_payload_lists_kubeadms_images():
    """The lab seeds MGMT offline from its own payload: it needs kubeadm's images, as the archive
    has them (lab run 49043047551: kubeadm init's preflight found none)."""
    text = (ROOT / "hack/lab/mgmt.sh").read_text()
    body = text[text.index("\npayload() {"):]
    body = body[:body.index("\n}\n")]
    assert "config images list --kubernetes-version" in body and "--kubeadm-images" in body
    assert "kubeadm.sha256" in body and "sha256sum -c" in body
    key = next(line for line in text.splitlines() if line.startswith("KEY="))
    assert "payload() {" in key   # the cache key covers the recipe


def test_sandbox_image_doesnt_change_the_node_image_id(tmp_path):
    """The node image doesn't read sandboxImage: changing it mustn't publish a new image."""
    import shutil
    import subprocess
    repo = tmp_path / "repo"
    shutil.copytree(ROOT / "images/node-bootc", repo / "images/node-bootc")
    (repo / "hack/lab").mkdir(parents=True)
    shutil.copy(ROOT / "hack/lab/node-image-id.sh", repo / "hack/lab/")
    shutil.copy(ROOT / "bundle.lock", repo / "bundle.lock")
    git = ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run(git[:3] + ["init", "-q"], check=True)
    subprocess.run(git + ["add", "-A"], check=True)
    subprocess.run(git + ["commit", "-qm", "x"], check=True)

    def node_id():
        return subprocess.run(["bash", str(repo / "hack/lab/node-image-id.sh")], capture_output=True,
                              text=True, check=True).stdout.strip()

    before = node_id()
    lock = (repo / "bundle.lock").read_text().replace(SANDBOX, "registry.k8s.io/pause:9.9")
    (repo / "bundle.lock").write_text(lock)
    assert node_id() == before
