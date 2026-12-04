"""build/archive.py: the archive payload (images, charts, providers, binaries, sums)."""

import hashlib
import re
import io
import json
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "build"))

import archive  # noqa: E402
from inventory import InventoryError, pin_tags  # noqa: E402

D1 = "sha256:" + "a" * 64
D2 = "sha256:" + "b" * 64


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch):
    """copy_images backs off between rounds: not in the tests that don't count the waits."""
    monkeypatch.setattr(archive, "COPY_BACKOFF", (0, 0))


def done(stdout=""):
    return subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")


def test_split_and_layout_names():
    assert archive.split_ref(f"registry.k8s.io/pause:3.10.2@{D1}") == ("registry.k8s.io/pause", "3.10.2", D1)
    assert archive.split_ref("localhost:5000/a/b") == ("localhost:5000/a/b", None, None)
    assert archive.layout_name(f"registry.k8s.io/pause:3.10.2@{D1}") == "registry.k8s.io_pause_3.10.2_" + "a" * 12
    assert archive.layout_name(f"quay.io/x/y@{D1}") == "quay.io_x_y_untagged_" + "a" * 12
    assert archive.layout_name(f"a/b_c:t@{D1}") != archive.layout_name(f"a/b/c:t@{D2}")
    long = archive.layout_name(f"quay.io/cilium/cilium-envoy:{'v' * 140}@{D1}")
    assert len(long) == 128 and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}", long)
    with pytest.raises(archive.ArchiveError):
        archive.layout_name("quay.io/x/y:1")


def test_pin_tags_from_lock():
    found = {"registry.k8s.io/pause:3.10.2": {"kubeadm"}, f"ghcr.io/a/b:1@{D2}": {"lock"}}
    out = pin_tags(found, {"registry.k8s.io/pause:3.10.2": D1})
    assert f"registry.k8s.io/pause:3.10.2@{D1}" in out
    assert f"ghcr.io/a/b:1@{D2}" in out
    with pytest.raises(InventoryError):
        pin_tags(found, {"registry.k8s.io/pause:3.10.2": "latest"})


def test_digests_hash_exact_bytes():
    raw = b'{"schemaVersion":2}\r\n'
    lines = archive.resolve_digests(
        [{"image": "registry.k8s.io/pause:3.10.2", "digest": "resolve"}, {"image": f"x/y@{D1}", "digest": "pinned"}],
        runner=lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout=raw))
    assert lines == [f'  registry.k8s.io/pause:3.10.2: "sha256:{hashlib.sha256(raw).hexdigest()}"']


def fake_oras(layout_digest=None):
    """An oras cp --to-oci-layout that records the image in the layout's index.json."""
    calls = []

    def runner(cmd, **kw):
        calls.append(cmd)
        ref, dest = cmd[-2], cmd[-1]
        path, name = dest.rsplit(":", 1)
        index = Path(path) / "index.json"
        data = json.loads(index.read_text()) if index.is_file() else {"manifests": []}
        data["manifests"] = [m for m in data["manifests"]
                             if m["annotations"]["org.opencontainers.image.ref.name"] != name]
        assert ":" not in ref.split("/")[-1].split("@")[0]  # by digest, no tag
        data["manifests"].append({"digest": layout_digest or ref.rsplit("@", 1)[1],
                                  "annotations": {"org.opencontainers.image.ref.name": name}})
        Path(path).mkdir(parents=True, exist_ok=True)
        index.write_text(json.dumps(data))
        return done()
    return runner, calls


def write_blob(layout, content):
    digest = "sha256:" + hashlib.sha256(content).hexdigest()
    blob = layout / "blobs" / "sha256" / digest.split(":")[1]
    blob.parent.mkdir(parents=True, exist_ok=True)
    blob.write_bytes(content)
    return digest


def test_copy_images_pins_verifies_and_skips(tmp_path):
    D1, D2 = write_blob(tmp_path / "images", b"m1"), write_blob(tmp_path / "images", b"m2")
    entries = [{"image": f"registry.k8s.io/pause:3.10.2@{D1}", "digest": "pinned", "sources": ["kubeadm"]},
               {"image": f"ghcr.io/kube-vip/kube-vip:v1.3.1@{D2}", "digest": "pinned", "sources": ["lock"]}]
    runner, calls = fake_oras()
    archive.copy_images(entries, tmp_path, runner=runner)
    assert len(calls) == 2
    assert calls[0][:3] == ["oras", "cp", "--to-oci-layout"]
    assert calls[0][-2:] == [f"registry.k8s.io/pause@{D1}", f"{tmp_path / 'images'}:registry.k8s.io_pause_3.10.2_{D1[7:19]}"]
    record = yaml.safe_load((tmp_path / "images.yaml").read_text())["images"]
    assert {i["tag"] for i in record} == {"3.10.2", "v1.3.1"}
    # A rerun keeps what is already there.
    runner2, calls2 = fake_oras()
    archive.copy_images(entries, tmp_path, only=["pause"], runner=runner2)
    assert calls2 == []


def test_copy_retries_then_gives_up(tmp_path):
    calls = []

    def flaky(cmd):
        calls.append(cmd)
        raise subprocess.CalledProcessError(1, cmd)
    with pytest.raises(subprocess.CalledProcessError):
        archive.copy_images([{"image": f"registry.k8s.io/pause:3.10.2@{D1}", "digest": "pinned"}], tmp_path,
                            runner=flaky)
    assert len(calls) == 3


def test_copy_images_refuses_unpinned_and_wrong_digest(tmp_path):
    with pytest.raises(archive.ArchiveError, match="imageDigests"):
        archive.copy_images([{"image": "registry.k8s.io/pause:3.10.2", "digest": "resolve"}], tmp_path)
    runner, _ = fake_oras(layout_digest=D2)
    with pytest.raises(archive.ArchiveError, match="not " + D1):
        archive.copy_images([{"image": f"registry.k8s.io/pause:3.10.2@{D1}", "digest": "pinned"}],
                            tmp_path, runner=runner)


def lock_with(**extra):
    lock = yaml.safe_load((ROOT / "bundle.lock").read_text())
    lock.update(extra)
    return lock


def fake_helm(content=b"chart"):
    def runner(cmd):
        dest = Path(cmd[cmd.index("--destination") + 1])
        (dest / f"{cmd[2]}-{cmd[cmd.index('--version') + 1]}.tgz").write_bytes(content)
        return done()
    return runner


def test_charts_checked_against_lock(tmp_path):
    good = hashlib.sha256(b"chart").hexdigest()
    lock = lock_with(charts={"cilium": "1.0.0"}, chartRepositories={"cilium": "https://x"},
                     chartDigests={"cilium": good})
    archive.pull_charts(lock, tmp_path, runner=fake_helm())
    assert (tmp_path / "charts" / "cilium-1.0.0.tgz").read_bytes() == b"chart"
    lock["chartDigests"]["cilium"] = "0" * 64
    with pytest.raises(archive.ArchiveError, match="sha256"):
        archive.pull_charts(lock, tmp_path, runner=fake_helm())
    lock["chartDigests"]["cilium"] = ""
    with pytest.raises(archive.ArchiveError, match="--print-digests"):
        archive.pull_charts(lock, tmp_path, runner=fake_helm())
    lines = archive.pull_charts(lock, tmp_path, print_digests=True, runner=fake_helm())
    assert lines == [f'  cilium: "{good}"']


def test_every_vendored_chart_has_a_version():
    for name, version, repo, _ in archive.chart_list(yaml.safe_load((ROOT / "bundle.lock").read_text())):
        assert version and repo.startswith("https://"), name


def test_providers_needs_a_complete_folder(tmp_path):
    src = tmp_path / "crds"
    (src / "cluster-api-v1").mkdir(parents=True)
    (src / "cluster-api-v1" / "core-components.yaml").write_text("kind: List\n")
    with pytest.raises(archive.ArchiveError, match="complete"):
        archive.copy_providers(src, tmp_path / "out")
    (src / ".complete").write_text("")
    assert archive.copy_providers(src, tmp_path / "out") == 1
    assert (tmp_path / "out" / "providers" / "cluster-api-v1" / "core-components.yaml").is_file()


def test_binaries_checked_and_helm_extracted(tmp_path):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo("linux-amd64/helm")
        info.size = 4
        tar.addfile(info, io.BytesIO(b"helm"))
    obuf = io.BytesIO()
    with tarfile.open(fileobj=obuf, mode="w:gz") as tar:
        info = tarfile.TarInfo("oras")
        info.size = 4
        tar.addfile(info, io.BytesIO(b"oras"))
    abuf = io.BytesIO()
    with tarfile.open(fileobj=abuf, mode="w:gz") as tar:
        for member in ("age/age", "age/age-keygen"):
            info = tarfile.TarInfo(member)
            info.size = len(member)
            tar.addfile(info, io.BytesIO(member.encode()))
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("rclone-v1.76.0-linux-amd64/rclone", b"rclone")
        zf.writestr("rclone-v1.76.0-linux-amd64/README.txt", b"readme")
    blobs = {"kind": b"kind", "kubectl": b"kubectl", "helm": buf.getvalue(), "clusterctl": b"clusterctl",
             "oras": obuf.getvalue(), "age": abuf.getvalue(), "age-keygen": abuf.getvalue(),
             "cosign": b"cosign", "rclone": zbuf.getvalue()}
    sha = {k: hashlib.sha256(v).hexdigest() for k, v in blobs.items()}
    lock = lock_with(bootstrapAppliance={"toolChecksums": {"kind": sha["kind"], "kubectl": sha["kubectl"],
                                                          "helm": sha["helm"]}},
                     binarySHA256={"clusterctl-linux-amd64": sha["clusterctl"],
                                   "oras-linux-amd64.tar.gz": sha["oras"],
                                   "age-linux-amd64.tar.gz": sha["age"],
                                   "cosign-linux-amd64": sha["cosign"],
                                   "rclone-linux-amd64.zip": sha["rclone"]})
    lock["tools"]["rclone"] = "v1.76.0"
    urls = {url: name for name, url, _, _ in archive.binary_list(lock)}

    def fetch(url, dest):
        dest.write_bytes(blobs[urls[url]])
    archive.fetch_binaries(lock, tmp_path, fetch=fetch)
    assert (tmp_path / "bin" / "helm").read_bytes() == b"helm"
    assert (tmp_path / "bin" / "oras").read_bytes() == b"oras"
    assert (tmp_path / "bin" / "age-keygen").read_bytes() == b"age/age-keygen"
    assert (tmp_path / "bin" / "cosign").read_bytes() == b"cosign"
    assert (tmp_path / "bin" / "rclone").read_bytes() == b"rclone"
    assert (tmp_path / "bin" / "kind").stat().st_mode & 0o111
    lock["binarySHA256"]["clusterctl-linux-amd64"] = "1" * 64
    with pytest.raises(archive.ArchiveError, match="clusterctl"):
        archive.fetch_binaries(lock, tmp_path, fetch=fetch)


def test_lock_pins_every_binary():
    for name, url, want, _ in archive.binary_list(yaml.safe_load((ROOT / "bundle.lock").read_text())):
        assert archive.SHA256.fullmatch(want), f"{name}: pin the sha256 of {url}"


def test_sums(tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "kind").write_bytes(b"x")
    (tmp_path / "a.txt").write_bytes(b"y")
    sums = archive.write_sums(tmp_path)
    archive.write_sums(tmp_path)  # does not list itself
    assert sums.read_text().splitlines() == [
        f"{hashlib.sha256(b'y').hexdigest()}  a.txt",
        f"{hashlib.sha256(b'x').hexdigest()}  bin/kind",
    ]


def test_failed_binary_refresh_keeps_the_old_set(tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "kind").write_bytes(b"old")
    lock = lock_with(binarySHA256={"clusterctl-linux-amd64": "1" * 64, "oras-linux-amd64.tar.gz": "2" * 64,
                                   "age-linux-amd64.tar.gz": "5" * 64},
                     bootstrapAppliance={"toolChecksums": {"kind": hashlib.sha256(b"x").hexdigest(),
                                                           "kubectl": "3" * 64, "helm": "4" * 64}})
    with pytest.raises(archive.ArchiveError):
        archive.fetch_binaries(lock, tmp_path, fetch=lambda url, dest: dest.write_bytes(b"x"))
    assert (tmp_path / "bin" / "kind").read_bytes() == b"old"


def test_charts_folder_holds_only_current_charts(tmp_path):
    (tmp_path / "charts").mkdir()
    (tmp_path / "charts" / "cilium-0.9.0.tgz").write_bytes(b"stale")
    lock = lock_with(charts={"cilium": "1.0.0"}, chartRepositories={"cilium": "https://x"},
                     chartDigests={"cilium": hashlib.sha256(b"chart").hexdigest()})
    archive.pull_charts(lock, tmp_path, runner=fake_helm())
    assert sorted(p.name for p in (tmp_path / "charts").iterdir()) == ["cilium-1.0.0.tgz"]


def test_sums_skip_work_files(tmp_path):
    (tmp_path / ".lock").write_text("")
    (tmp_path / ".SHA256SUMS.tmp").write_text("left over")
    (tmp_path / "a").write_bytes(b"a")
    assert archive.write_sums(tmp_path).read_text().split() == [hashlib.sha256(b"a").hexdigest(), "a"]


def test_damaged_layout_image_is_copied_again(tmp_path):
    entries = [{"image": f"registry.k8s.io/pause:3.10.2@{D1}", "digest": "pinned"}]
    runner, calls = fake_oras()
    archive.copy_images(entries, tmp_path, runner=runner)  # the fake writes no blobs
    runner2, calls2 = fake_oras()
    archive.copy_images(entries, tmp_path, runner=runner2)
    assert len(calls2) == 1


def node_lock(**proxmox):
    entry = {"ref": "", "file": "disk.qcow2", "sha256": ""}
    entry.update(proxmox)
    return {"nodeImages": {"published": {"disks": {
        "proxmox": entry, "metal3": {"ref": "", "file": "disk.raw", "sha256": ""}}}}}


def fake_pull(content=b"qcow2", extra=True):
    calls = []

    def runner(cmd):
        calls.append(list(cmd))
        out = Path(cmd[cmd.index("--output") + 1])
        (out / "disk.qcow2").write_bytes(content)
        if extra:
            (out / "disk.qcow2.sha256").write_text("whatever\n")
        return done()
    return runner, calls


def test_nodes_pulls_checks_and_records(tmp_path):
    want = hashlib.sha256(b"qcow2").hexdigest()
    ref = "ghcr.io/x/dciab-node-disk:v1.36.6-abc@" + D1
    runner, calls = fake_pull()
    record = archive.pull_nodes(node_lock(ref=ref, sha256=want), tmp_path, runner=runner)
    assert calls == [["oras", "pull", "--output", str(tmp_path / ".nodes.new" / "proxmox"), ref]]
    assert [r["platform"] for r in record] == ["proxmox"]
    disk = tmp_path / "nodes" / "proxmox" / "disk.qcow2"
    assert disk.read_bytes() == b"qcow2"
    assert (tmp_path / "nodes" / "proxmox" / "disk.qcow2.sha256sum").read_text() == f"{want}  disk.qcow2\n"
    assert not (tmp_path / "nodes" / "proxmox" / "disk.qcow2.sha256").exists(), "only the disk and its sum stay"
    listed = yaml.safe_load((tmp_path / "nodes" / "nodes.yaml").read_text())["disks"]
    assert listed == [{"platform": "proxmox", "file": "nodes/proxmox/disk.qcow2", "sha256": want, "ref": ref}]
    # The sums step covers the disks.
    sums = archive.write_sums(tmp_path).read_text()
    assert "nodes/proxmox/disk.qcow2" in sums and "nodes/nodes.yaml" in sums


def test_nodes_refuses_a_wrong_disk_and_keeps_the_old_set(tmp_path):
    ref = "ghcr.io/x/dciab-node-disk:t@" + D1
    good = hashlib.sha256(b"qcow2").hexdigest()
    archive.pull_nodes(node_lock(ref=ref, sha256=good), tmp_path, runner=fake_pull()[0])
    with pytest.raises(archive.ArchiveError, match="bundle.lock says"):
        archive.pull_nodes(node_lock(ref=ref, sha256=good), tmp_path, runner=fake_pull(b"other")[0])
    assert (tmp_path / "nodes" / "proxmox" / "disk.qcow2").read_bytes() == b"qcow2"


def test_nodes_skips_unpublished_unless_required(tmp_path, capsys):
    runner, calls = fake_pull()
    assert archive.pull_nodes(node_lock(), tmp_path, runner=runner) == []
    assert calls == [] and "not published yet" in capsys.readouterr().out
    with pytest.raises(archive.ArchiveError, match="proxmox: not published"):
        archive.pull_nodes(node_lock(), tmp_path, runner=runner, require_built=True)


def test_require_built_refuses_a_missing_entry_or_block(tmp_path):
    """A required disk missing from bundle.lock (renamed key, dropped block) counts as missing,
    not as nothing to check (#245 review)."""
    runner, calls = fake_pull()
    no_proxmox = {"nodeImages": {"published": {"disks": {"metal3": {"ref": "", "file": "disk.raw", "sha256": ""}}}}}
    for lock in (no_proxmox, {"nodeImages": {}}, {}):
        with pytest.raises(archive.ArchiveError, match="proxmox: not published"):
            archive.pull_nodes(lock, tmp_path, runner=runner, require_built=True)
    assert calls == []


def test_binaries_only_downloads_the_named_ones(tmp_path, monkeypatch):
    got = []
    monkeypatch.setattr(archive, "load_lock", lambda: {"x": 1})
    monkeypatch.setattr(archive, "binary_list", lambda lock: [("cosign", "u1", "a" * 64, None),
                                                             ("helm", "u2", "b" * 64, None)])
    monkeypatch.setattr(archive, "fetch_binaries", lambda lock, out, print_sums=False, binaries=None: got.append(binaries))
    assert archive.main(["binaries", "--out", str(tmp_path), "--only", "cosign"]) == 0
    assert got == [[("cosign", "u1", "a" * 64, None)]]
    assert archive.main(["binaries", "--out", str(tmp_path), "--only", "nope"]) == 1


def test_nodes_refuses_bad_pins(tmp_path):
    good = hashlib.sha256(b"qcow2").hexdigest()
    for bad, msg in ((dict(ref="ghcr.io/x/disk:t", sha256=good), "not pinned by digest"),
                     # #249: the digest is the whole part after @, not somewhere in it.
                     (dict(ref="ghcr.io/x/disk@" + D1 + "0", sha256=good), "not pinned by digest"),
                     (dict(ref="ghcr.io/x/disk@x" + D1, sha256=good), "not pinned by digest"),
                     (dict(ref="ghcr.io/x/disk@" + D1, sha256="nope"), "sha256"),
                     (dict(ref="ghcr.io/x/disk@" + D1, sha256=good, file="../x"), "plain file name")):
        with pytest.raises(archive.ArchiveError, match=msg):
            archive.pull_nodes(node_lock(**bad), tmp_path, runner=fake_pull()[0])


def test_lock_lists_the_node_disks():
    platforms = [p for p, *_ in archive.disk_list(archive.load_lock())]
    assert set(archive.REQUIRED_DISKS) <= set(platforms)


def test_copy_tries_the_docker_hub_mirror_first_then_docker_hub(tmp_path, monkeypatch):
    """CI sets DCIAB_MIRROR_DOCKER_IO: Docker Hub's anonymous pull limit failed hosted jobs."""
    monkeypatch.setenv("DCIAB_MIRROR_DOCKER_IO", "mirror.gcr.io")
    ok, calls = fake_oras()
    attempts = []

    def mirror_misses(cmd, **kw):
        attempts.append(cmd[3])
        if cmd[3].startswith("mirror.gcr.io/"):
            raise subprocess.CalledProcessError(1, cmd)
        return ok(cmd)
    entries = [{"image": f"docker.io/coredns/coredns:1.14.6@{D1}", "digest": "pinned"}]
    archive.copy_images(entries, tmp_path, runner=mirror_misses)
    assert attempts == [f"mirror.gcr.io/coredns/coredns@{D1}", f"docker.io/coredns/coredns@{D1}"]


def test_copy_uses_the_mirror_only_for_docker_hub(tmp_path, monkeypatch):
    monkeypatch.setenv("DCIAB_MIRROR_DOCKER_IO", "mirror.gcr.io")
    runner, calls = fake_oras()
    archive.copy_images([{"image": f"registry.k8s.io/pause:3.10.2@{D1}", "digest": "pinned"}], tmp_path,
                        runner=runner)
    assert [c[3] for c in calls] == [f"registry.k8s.io/pause@{D1}"]
    monkeypatch.delenv("DCIAB_MIRROR_DOCKER_IO")
    assert archive.mirror_ref("docker.io/library/debian") is None


def test_copy_with_a_mirror_still_gives_up_after_three_rounds(tmp_path, monkeypatch):
    monkeypatch.setenv("DCIAB_MIRROR_DOCKER_IO", "mirror.gcr.io")
    calls = []

    def down(cmd, **kw):
        calls.append(cmd)
        raise subprocess.CalledProcessError(1, cmd)
    with pytest.raises(subprocess.CalledProcessError):
        archive.copy_images([{"image": f"docker.io/library/debian:13@{D1}", "digest": "pinned"}], tmp_path,
                            runner=down)
    assert len(calls) == 6


def test_hosted_jobs_that_pull_from_docker_hub_use_the_mirror():
    """Anonymous Docker Hub pulls from hosted runners hit its rate limit (toomanyrequests):
    every hosted job that runs podman, oras or the archive build goes through the mirror,
    right after its checkout."""
    pulls = re.compile(r"\bpodman\b|\boras\b|build/archive\.py(?! binaries)|build/payload\.sh|dciab (services|seed)")
    for name in ("ci.yml", "hypervisors-emulated.yml", "archive.yml", "release.yml"):
        wf = yaml.safe_load((ROOT / ".github/workflows" / name).read_text())
        for job_name, job in wf["jobs"].items():
            if "self-hosted" in str(job.get("runs-on")):
                continue
            steps = job.get("steps", [])
            text = yaml.safe_dump(steps)
            if not pulls.search(text):
                continue
            uses = [s.get("uses", "") for s in steps]
            assert "./.github/actions/dockerhub-mirror" in uses, f"{name}: {job_name} pulls without the mirror"
            first = next(i for i, u in enumerate(uses) if u.startswith("actions/checkout@"))
            assert uses[first + 1] == "./.github/actions/dockerhub-mirror", f"{name}: {job_name}"


def test_dockerhub_mirror_action_works_as_root_and_keeps_tags_on_docker_hub():
    run = yaml.safe_load((ROOT / ".github/actions/dockerhub-mirror/action.yml").read_text())["runs"]["steps"][0]["run"]
    assert '[ "$(id -u)" = 0 ] || SUDO=sudo' in run and "\nsudo " not in "\n" + run  # Rocky job container: root, no sudo
    assert 'pull-from-mirror = \\"digest-only\\"' in run or 'pull-from-mirror = "digest-only"' in run
    assert "$SUDO mkdir -p /etc/containers/registries.conf.d" in run and "| $SUDO tee /etc/containers/" in run


def test_mirror_survives_sudo_env_in_hosted_jobs():
    """sudo env drops the caller's environment: a step that runs the archive copy under it
    must pass DCIAB_MIRROR_DOCKER_IO on (the Day 0 preload job didn't)."""
    text = (ROOT / ".github/workflows/ci.yml").read_text()
    for line in text.splitlines():
        if "sudo env" in line and "preload-e2e.sh" in line:
            assert '"DCIAB_MIRROR_DOCKER_IO=$DCIAB_MIRROR_DOCKER_IO"' in line


def test_mirror_ref_knows_docker_hub_aliases(monkeypatch):
    monkeypatch.setenv("DCIAB_MIRROR_DOCKER_IO", "mirror.gcr.io")
    for hub in ("docker.io", "index.docker.io", "registry-1.docker.io"):
        assert archive.mirror_ref(f"{hub}/library/debian") == "mirror.gcr.io/library/debian"
    assert archive.mirror_ref("ghcr.io/x/y") is None


# --- #264: backoff between the rounds, and a bound on each oras cp attempt

def test_copy_backs_off_between_rounds_not_after_the_last(tmp_path, monkeypatch):
    monkeypatch.setattr(archive, "COPY_BACKOFF", (10, 30))
    slept, calls = [], []

    def down(cmd):
        calls.append(cmd)
        raise subprocess.CalledProcessError(1, cmd)
    with pytest.raises(subprocess.CalledProcessError):
        archive.copy_images([{"image": f"registry.k8s.io/pause:3.10.2@{D1}", "digest": "pinned"}], tmp_path,
                            runner=down, sleep=slept.append)
    assert slept == [10, 30] and len(calls) == 3


def test_copy_that_succeeds_first_time_never_waits(tmp_path, monkeypatch):
    monkeypatch.setattr(archive, "COPY_BACKOFF", (10, 30))
    runner, _ = fake_oras()
    slept = []
    archive.copy_images([{"image": f"registry.k8s.io/pause:3.10.2@{D1}", "digest": "pinned"}], tmp_path,
                        runner=runner, sleep=slept.append)
    assert slept == []


def test_a_stalled_mirror_falls_back_to_docker_hub(tmp_path, monkeypatch):
    """A mirror that accepts the request and stalls times out; Docker Hub is tried next."""
    monkeypatch.setenv("DCIAB_MIRROR_DOCKER_IO", "mirror.gcr.io")
    ok, _ = fake_oras()
    tried = []

    def mirror_stalls(cmd, **kw):
        tried.append(cmd[3])
        if cmd[3].startswith("mirror.gcr.io/"):
            raise subprocess.TimeoutExpired(cmd, 300)
        return ok(cmd)
    archive.copy_images([{"image": f"docker.io/coredns/coredns:1.14.6@{D1}", "digest": "pinned"}], tmp_path,
                        runner=mirror_stalls)
    assert tried == [f"mirror.gcr.io/coredns/coredns@{D1}", f"docker.io/coredns/coredns@{D1}"]


def test_only_mirror_attempts_are_bounded(tmp_path, monkeypatch):
    """The mirror gets ORAS_CP_TIMEOUT; Docker Hub, the last source, has no bound: a large image
    (caddy, every platform, ~5 GB) outlasts it on the lab's link and has nothing to fall back to."""
    monkeypatch.setenv("DCIAB_MIRROR_DOCKER_IO", "mirror.gcr.io")
    ok, _ = fake_oras()
    seen = []

    def mirror_misses(cmd, **kw):
        seen.append((cmd[3].split("/")[0], kw))
        if cmd[3].startswith("mirror.gcr.io/"):
            raise subprocess.CalledProcessError(1, cmd)
        return ok(cmd)
    archive.copy_images([{"image": f"docker.io/library/caddy:2@{D1}", "digest": "pinned"}], tmp_path,
                        runner=mirror_misses)
    assert seen == [("mirror.gcr.io", {"timeout": archive.ORAS_CP_TIMEOUT}), ("docker.io", {})]


def test_a_single_source_is_never_bounded(tmp_path, monkeypatch):
    """No mirror (the lab), or not Docker Hub: every attempt runs to its end, as before #264."""
    monkeypatch.delenv("DCIAB_MIRROR_DOCKER_IO", raising=False)
    ok, _ = fake_oras()
    seen = []

    def runner(cmd, **kw):
        seen.append(kw)
        return ok(cmd)
    for i, image in enumerate((f"docker.io/library/caddy:2@{D1}", f"ghcr.io/x/y:1@{D2}")):
        archive.copy_images([{"image": image, "digest": "pinned"}], tmp_path / str(i), runner=runner)
    assert seen == [{}, {}]


def test_run_oras_passes_its_bound_on(monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(kw)
        return done()
    monkeypatch.setattr(archive.subprocess, "run", fake_run)
    archive.run_oras(["oras", "cp"])
    assert seen["timeout"] is None and seen["check"] is True
    archive.run_oras(["oras", "cp"], timeout=42)
    assert seen["timeout"] == 42
    assert archive.copy_images.__defaults__[1] is archive.run_oras   # the default runner


@pytest.mark.parametrize("value,want", [(None, 300), ("", 300), ("42", 42), (" 42 ", 42), ("0", None)])
def test_the_mirror_bound_setting(monkeypatch, value, want):
    if value is None:
        monkeypatch.delenv("DCIAB_ORAS_CP_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("DCIAB_ORAS_CP_TIMEOUT", value)
    assert archive.oras_cp_timeout() == want


@pytest.mark.parametrize("value", ["5m", "-1", "1.5", "abc"])
def test_a_bad_mirror_bound_is_a_clear_error(tmp_path, monkeypatch, capsys, value):
    monkeypatch.setenv("DCIAB_ORAS_CP_TIMEOUT", value)
    inv = tmp_path / "images.yaml"
    inv.write_text(yaml.safe_dump({"images": []}))
    assert archive.main(["images", "--inventory", str(inv), "--out", str(tmp_path / "out")]) == 2
    err = capsys.readouterr().err
    assert err.startswith("archive: DCIAB_ORAS_CP_TIMEOUT=") and "Traceback" not in err
    # Other commands don't read it.
    assert archive.main(["sums", "--out", str(tmp_path / "out2")]) == 0


def test_main_passes_the_mirror_bound_on(tmp_path, monkeypatch):
    monkeypatch.setenv("DCIAB_ORAS_CP_TIMEOUT", "0")
    got = {}
    monkeypatch.setattr(archive, "copy_images", lambda *a, **kw: got.update(kw))
    inv = tmp_path / "images.yaml"
    inv.write_text(yaml.safe_dump({"images": []}))
    assert archive.main(["images", "--inventory", str(inv), "--out", str(tmp_path / "out")]) == 0
    assert got["mirror_timeout"] is None


def test_a_stalled_attempt_leaves_no_partial_downloads(tmp_path, monkeypatch):
    """oras killed mid-copy leaves partial blobs in the layout's ingest/ folder: removed."""
    monkeypatch.setenv("DCIAB_MIRROR_DOCKER_IO", "mirror.gcr.io")
    ok, _ = fake_oras()
    ingest = tmp_path / "images" / "ingest"
    seen = []

    def mirror_stalls(cmd, **kw):
        if cmd[3].startswith("mirror.gcr.io/"):
            ingest.mkdir(parents=True, exist_ok=True)
            (ingest / "partial").write_bytes(b"half a layer")
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])
        seen.append(ingest.exists())
        return ok(cmd)
    archive.copy_images([{"image": f"docker.io/library/caddy:2@{D1}", "digest": "pinned"}], tmp_path,
                        runner=mirror_stalls)
    assert seen == [False] and not ingest.exists()


def test_sums_and_package_leave_out_the_layouts_ingest_folder(tmp_path):
    """Belt and braces: an ingest/ folder left in the layout is never summed or shipped. It isn't
    part of the OCI image layout (oci-layout, index.json, blobs/)."""
    (tmp_path / "images" / "ingest").mkdir(parents=True)
    (tmp_path / "images" / "ingest" / "partial").write_bytes(b"x")
    (tmp_path / "images" / "index.json").write_text("{}")
    (tmp_path / "charts" / "ingest").mkdir(parents=True)   # only the layout's ingest/ is a work folder
    (tmp_path / "charts" / "ingest" / "a.tgz").write_bytes(b"y")
    listed = [line.split()[1] for line in archive.write_sums(tmp_path).read_text().splitlines()]
    assert listed == ["charts/ingest/a.tgz", "images/index.json"]
    assert archive.work_file(Path("images/ingest/partial")) and not archive.work_file(Path("images/index.json"))
    assert archive.work_file(Path(".lock"))


def test_a_copy_that_stalls_every_time_fails_cleanly(tmp_path, monkeypatch, capsys):
    """The last timeout reaches main as an error message, not a traceback."""
    def stalls(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 300, stderr=b"partial")
    monkeypatch.setattr(archive.subprocess, "run", stalls)
    inv = tmp_path / "images.yaml"
    inv.write_text(yaml.safe_dump({"images": [{"image": f"registry.k8s.io/pause:3.10.2@{D1}", "digest": "pinned"}]}))
    assert archive.main(["images", "--inventory", str(inv), "--out", str(tmp_path / "out")]) == 1
    captured = capsys.readouterr()
    assert "timed out after 300 seconds" in captured.err and "partial" in captured.err
    assert "stalled: gave up after 300" in captured.out


# --- #264: Docker's daemon through the mirror (kind's docker.io/kindest/node)

spec_mirror = __import__("importlib.util").util.spec_from_file_location(
    "docker_registry_mirror", ROOT / "hack" / "ci" / "docker_registry_mirror.py")
drm = __import__("importlib.util").util.module_from_spec(spec_mirror)
spec_mirror.loader.exec_module(drm)


def test_docker_mirror_is_added_once_keeping_other_settings(tmp_path, capsys):
    daemon = tmp_path / "daemon.json"
    daemon.write_text(json.dumps({"exec-opts": ["native.cgroupdriver=cgroupfs"], "registry-mirrors": ["https://x"]}))
    assert drm.main([str(daemon), "https://mirror.gcr.io"]) == 0
    assert json.loads(daemon.read_text()) == {"exec-opts": ["native.cgroupdriver=cgroupfs"],
                                              "registry-mirrors": ["https://mirror.gcr.io", "https://x"]}
    assert drm.main([str(daemon), "https://mirror.gcr.io"]) == 0
    assert capsys.readouterr().out == "changed\nunchanged\n"
    missing = tmp_path / "new" / "daemon.json"
    assert drm.main([str(missing), "https://mirror.gcr.io"]) == 0
    assert json.loads(missing.read_text()) == {"registry-mirrors": ["https://mirror.gcr.io"]}


def test_docker_mirror_refuses_a_broken_file_and_a_bare_host(tmp_path):
    daemon = tmp_path / "daemon.json"
    daemon.write_text("[1]")
    assert drm.main([str(daemon), "https://mirror.gcr.io"]) == 1
    daemon.write_text("{not json")
    assert drm.main([str(daemon), "https://mirror.gcr.io"]) == 1
    assert daemon.read_text() == "{not json"
    assert drm.main([str(daemon), "mirror.gcr.io"]) == 2


def test_docker_mirror_takes_a_blank_file_and_a_single_mirror_string(tmp_path):
    daemon = tmp_path / "daemon.json"
    daemon.write_text("  \n")
    assert drm.main([str(daemon), "https://mirror.gcr.io"]) == 0
    assert json.loads(daemon.read_text()) == {"registry-mirrors": ["https://mirror.gcr.io"]}
    daemon.write_text(json.dumps({"registry-mirrors": "https://x"}))
    assert drm.main([str(daemon), "https://mirror.gcr.io"]) == 0
    assert json.loads(daemon.read_text()) == {"registry-mirrors": ["https://mirror.gcr.io", "https://x"]}
    daemon.write_text(json.dumps({"registry-mirrors": "https://mirror.gcr.io"}))
    assert drm.main([str(daemon), "https://mirror.gcr.io"]) == 0
    assert json.loads(daemon.read_text()) == {"registry-mirrors": "https://mirror.gcr.io"}   # unchanged


def test_kind_on_docker_goes_through_the_mirror():
    """helm/kind-action pulls kindest/node with Docker: the daemon's mirror is set before it."""
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    for name, job in jobs.items():
        steps = job.get("steps", [])
        uses = [s.get("uses", "") for s in steps]
        kind = [i for i, u in enumerate(uses) if u.startswith("helm/kind-action@")]
        if not kind:
            continue
        mirror = [i for i, s in enumerate(steps) if s.get("uses") == "./.github/actions/dockerhub-mirror"
                  and (s.get("with") or {}).get("docker-daemon") == "true"]
        assert mirror and mirror[0] < kind[0], name
        assert "container" not in job, name


def test_dockerhub_mirror_docker_step_only_on_request():
    action = yaml.safe_load((ROOT / ".github/actions/dockerhub-mirror/action.yml").read_text())
    assert action["inputs"]["docker-daemon"]["default"] == "false"
    step = action["runs"]["steps"][1]
    assert step["if"] == "inputs.docker-daemon == 'true'"
    assert 'hack/ci/docker_registry_mirror.py" /etc/docker/daemon.json "https://$MIRROR"' in step["run"]
    assert "systemctl restart docker" in step["run"] and ".RegistryConfig.Mirrors" in step["run"]
    # No job container asks for it: there's no Docker daemon to restart in one.
    for wf in (ROOT / ".github/workflows").glob("*.yml"):
        for name, job in (yaml.safe_load(wf.read_text())["jobs"] or {}).items():
            for s in job.get("steps", []):
                if s.get("uses") == "./.github/actions/dockerhub-mirror" and (s.get("with") or {}).get("docker-daemon"):
                    assert "container" not in job, f"{wf.name}: {name}"
