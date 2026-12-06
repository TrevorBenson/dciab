#!/usr/bin/env python3
"""Build the DCiaB archive's payload from bundle.lock: images, charts and binaries.

    python3 build/archive.py digests  --inventory images.yaml
    python3 build/archive.py images   --inventory images.yaml --out DIR [--only TEXT ...]
    python3 build/archive.py charts   --out DIR [--print-digests]
    python3 build/archive.py providers --out DIR --manifests FOLDER
    python3 build/archive.py binaries --out DIR
    python3 build/archive.py nodes    --out DIR [--oras PATH] [--require-built]
    python3 build/archive.py nodes    --out DIR --local-disk PLATFORM=FILE ...
    python3 build/archive.py sums     --out DIR

- digests: for each image the inventory lists without a digest, resolves its tag at the
  registry and prints the bundle.lock imageDigests line to pin. Review, then paste.
- images: copies every image by digest, all platforms, byte for byte, into one OCI layout
  (DIR/images), then checks each digest in the layout. DIR/images.yaml maps each image to
  its name in the layout, so the site registry can serve it by tag and by digest.
  Refuses unpinned images.
- charts: pulls each chart in bundle.lock that has a chartRepositories entry into
  DIR/charts and checks its sha256 against chartDigests.
- providers: copies the Cluster API, provider and cert-manager manifests that
  hack/fetch_crds.py downloaded and checked (its output folder) into DIR/providers.
- binaries: downloads kind, kubectl, helm, clusterctl, oras and cosign into DIR/bin and checks
  each against bundle.lock.
- nodes: pulls each node disk bundle.lock pins (nodeImages.published.disks) into
  DIR/nodes/<platform>/ and checks its sha256; DIR/nodes/nodes.yaml lists them. A disk not
  published yet is skipped with a note; --require-built refuses a missing Proxmox disk.
  --local-disk lays out a disk built here instead (the lab tests a fresh build of the recipe
  this way), in the same form, with its ref "local:<file name>"; nothing is pulled. It is
  never taken with --require-built: a local disk can't stand in for the pinned one.
- sums: writes DIR/SHA256SUMS for every file in DIR. Signing will sign this file.

Every step is safe to rerun: what is already there and correct is kept. Needs network
access, oras (images: run binaries first and pass --oras DIR/bin/oras), skopeo (digests)
and helm (charts); CI runs it.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

import yaml

ROOT = Path(__file__).resolve().parent.parent
SHA256 = re.compile(r"[0-9a-f]{64}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")

Runner = Callable[[Sequence[str]], subprocess.CompletedProcess]


class ArchiveError(Exception):
    pass


def run(cmd: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(list(cmd), check=True, capture_output=True, text=True)


# A mirror attempt of oras cp may take this long (seconds; DCIAB_ORAS_CP_TIMEOUT overrides it,
# 0 for no bound): a mirror that accepts the request and stalls must give way to the next
# source (#264). The last source for an image (Docker Hub, or the only source of any other
# registry) is never bounded: a large image (caddy, every platform) can take longer than this
# on a slow link, and there is nothing to fall back to.
ORAS_CP_TIMEOUT = 300
ORAS_CP_TIMEOUT_ENV = "DCIAB_ORAS_CP_TIMEOUT"
COPY_ROUNDS = 3
COPY_BACKOFF = (10, 30)   # seconds between rounds: a rate limit needs a pause, not a hammering


def oras_cp_timeout() -> Optional[int]:
    """The mirror attempts' bound in seconds, None for none. ValueError when the setting isn't
    a whole number of seconds (main turns it into a clear error)."""
    raw = os.environ.get(ORAS_CP_TIMEOUT_ENV, "").strip()
    if not raw:
        return ORAS_CP_TIMEOUT
    if not raw.isdigit():
        raise ValueError(f"{ORAS_CP_TIMEOUT_ENV}={raw!r}: give whole seconds (0 for no bound)")
    return int(raw) or None


def run_oras(cmd: Sequence[str], timeout: Optional[float] = None) -> subprocess.CompletedProcess:
    """Like run, optionally bounded: subprocess kills the command when timeout expires."""
    return subprocess.run(list(cmd), check=True, capture_output=True, text=True, timeout=timeout)


def run_bytes(cmd: Sequence[str]) -> subprocess.CompletedProcess:
    """Like run, but stdout stays bytes: a manifest's digest is over its exact bytes."""
    return subprocess.run(list(cmd), check=True, capture_output=True)


def load_lock() -> dict:
    return yaml.safe_load((ROOT / "bundle.lock").read_text())


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def replace_dir(staged: Path, dest: Path) -> None:
    """Swap a fully built staging folder in for dest, so dest is never half-replaced."""
    old = dest.with_name(f".{dest.name}.old")
    if old.exists():
        shutil.rmtree(old)
    if dest.exists():
        os.replace(dest, old)
    os.replace(staged, dest)
    if old.exists():
        shutil.rmtree(old)


def staging(out: Path, name: str) -> Path:
    path = out / f".{name}.new"
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True)
    return path


# ---------------------------------------------------------------- images

def split_ref(ref: str):
    """registry/repo[:tag][@sha256:...] -> (repo, tag or None, digest or None)."""
    name, _, digest = ref.partition("@")
    slash = name.rfind("/")
    colon = name.rfind(":")
    if colon > slash:
        return name[:colon], name[colon + 1:], digest or None
    return name, None, digest or None


DOCKER_IO_MIRROR_ENV = "DCIAB_MIRROR_DOCKER_IO"


def mirror_ref(repo: str) -> Optional[str]:
    """repo on the Docker Hub mirror named by $DCIAB_MIRROR_DOCKER_IO (a host such as
    mirror.gcr.io), or None when it isn't set or repo isn't on Docker Hub. Images are
    pinned by digest, so a mirror can only serve the same bytes."""
    host = os.environ.get(DOCKER_IO_MIRROR_ENV, "").strip().rstrip("/")
    for hub in ("docker.io/", "index.docker.io/", "registry-1.docker.io/"):
        if host and repo.startswith(hub):
            return host + "/" + repo[len(hub):]
    return None


def layout_name(ref: str) -> str:
    """The image's tag in the OCI layout: its repository, tag and digest start, as one valid tag.

    images.yaml maps each name back to the source reference; the name only has to be
    unique and readable. Too long for a tag: the middle is replaced by a hash.
    """
    repo, tag, digest = split_ref(ref)
    if not digest:
        raise ArchiveError(f"{ref}: not pinned by digest")
    # The digest's start keeps names unique: two references can sanitize to the same text.
    suffix = "_" + digest.split(":", 1)[1][:12]
    name = re.sub(r"[^A-Za-z0-9._-]", "_", f"{repo}_{tag or 'untagged'}")
    if len(name) + len(suffix) > 128:
        name = name[:128 - len(suffix) - 17] + "_" + hashlib.sha256(name.encode()).hexdigest()[:16]
    return name + suffix


def read_inventory(path: Path) -> List[dict]:
    data = yaml.safe_load(path.read_text()) or {}
    images = data.get("images")
    if not isinstance(images, list):
        raise ArchiveError(f"{path}: no images list (make it with build/inventory.py --format yaml)")
    return images


def layout_digests(layout: Path) -> Dict[str, str]:
    """Name -> manifest digest, from the OCI layout's index.json."""
    index = layout / "index.json"
    if not index.is_file():
        return {}
    out = {}
    for m in json.loads(index.read_text()).get("manifests", []):
        name = (m.get("annotations") or {}).get("org.opencontainers.image.ref.name")
        if name:
            out[name] = m["digest"]
    return out


def blob_ok(layout: Path, digest: str) -> bool:
    """The image's top manifest is in the layout and intact (a rerun then skips it)."""
    blob = layout / "blobs" / "sha256" / digest.split(":", 1)[1]
    return blob.is_file() and "sha256:" + sha256_file(blob) == digest


def resolve_digests(entries: List[dict], runner: Runner = run_bytes) -> List[str]:
    """bundle.lock imageDigests lines for the inventory's images that have no digest."""
    lines = []
    for e in entries:
        if e.get("digest") == "pinned":
            continue
        ref = e["image"]
        raw = runner(["skopeo", "inspect", "--raw", f"docker://{ref}"]).stdout  # tag only: no digest yet
        digest = "sha256:" + hashlib.sha256(raw).hexdigest()
        lines.append(f'  {ref}: "{digest}"')
    return lines


def copy_images(entries: List[dict], out: Path, only: Optional[List[str]] = None,
                runner: Callable[..., subprocess.CompletedProcess] = run_oras, oras: str = "oras",
                sleep: Callable[[float], None] = time.sleep,
                mirror_timeout: Optional[int] = ORAS_CP_TIMEOUT) -> List[dict]:
    unpinned = [e["image"] for e in entries if e.get("digest") != "pinned"]
    if unpinned:
        raise ArchiveError("not pinned by digest (pin them in bundle.lock imageDigests; "
                           "build/archive.py digests prints the lines):\n  " + "\n  ".join(unpinned))
    chosen = [e for e in entries if not only or any(t in e["image"] for t in only)]
    if not chosen:
        raise ArchiveError(f"no image matches {only}")
    layout = out / "images"
    layout.mkdir(parents=True, exist_ok=True)
    have = layout_digests(layout)
    record = []
    for e in chosen:
        ref = e["image"]
        repo, tag, digest = split_ref(ref)
        name = layout_name(ref)
        if have.get(name) == digest and blob_ok(layout, digest):
            print(f"have  {name}")
        else:
            print(f"copy  {ref}")
            # All platforms, byte for byte: the site pulls the same index digest the
            # manifests name, so the layout must hold that exact index and every image in
            # it. oras copies the graph as is; skopeo can't write a Docker manifest list
            # into an OCI layout without converting it, which changes the digest.
            # A Docker Hub mirror, when set, is tried first on each attempt (CI's shared
            # addresses hit Docker Hub's anonymous pull limit); Docker Hub is the fallback.
            # The digest check below holds either way. A mirror attempt is bounded (a stalled
            # mirror falls through to Docker Hub); the last source isn't. The rounds back off.
            sources = [s for s in (mirror_ref(repo), repo) if s]
            copied = False
            for attempt in range(COPY_ROUNDS):
                if attempt:
                    wait = COPY_BACKOFF[min(attempt, len(COPY_BACKOFF)) - 1]
                    print(f"retry {ref} in {wait}s (round {attempt + 1} of {COPY_ROUNDS})", flush=True)
                    sleep(wait)
                for source in sources:
                    cmd = [oras, "cp", "--to-oci-layout", f"{source}@{digest}", f"{layout}:{name}"]
                    bounded = source != sources[-1] and mirror_timeout
                    try:
                        if bounded:
                            runner(cmd, timeout=mirror_timeout)
                        else:
                            runner(cmd)
                        copied = True
                        break
                    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                        if isinstance(exc, subprocess.TimeoutExpired):
                            # A killed oras leaves its partial downloads in the layout's ingest/
                            # folder (oras-go's work folder, not part of the OCI layout).
                            shutil.rmtree(layout / "ingest", ignore_errors=True)
                            print(f"oras cp {source}@{digest} stalled: gave up after {exc.timeout}s", flush=True)
                        if attempt == COPY_ROUNDS - 1 and source == sources[-1]:
                            raise
                if copied:
                    break
            got = layout_digests(layout).get(name)
            if got != digest:
                raise ArchiveError(f"{ref}: the layout holds {got} under {name}, not {digest}")
        record.append({"image": ref, "name": name, "tag": tag, "digest": digest,
                       "sources": e.get("sources", [])})
    old = {}
    images_yaml = out / "images.yaml"
    if images_yaml.is_file():
        old = {i["image"]: i for i in (yaml.safe_load(images_yaml.read_text()) or {}).get("images", [])}
    old.update({i["image"]: i for i in record})
    write_atomic(images_yaml, yaml.safe_dump({"images": [old[k] for k in sorted(old)]}, sort_keys=False))
    return record


# ---------------------------------------------------------------- charts

def chart_list(lock: dict) -> List[tuple]:
    """(name, version, repository, sha256 or '') for every chart with a repository."""
    repos = lock.get("chartRepositories") or {}
    digests = lock.get("chartDigests") or {}
    return [(n, str(v), repos[n], digests.get(n) or "")
            for n, v in (lock.get("charts") or {}).items() if n in repos]


def pull_charts(lock: dict, out: Path, print_digests: bool = False, runner: Runner = run) -> List[str]:
    dest = staging(out, "charts")
    unpinned = []
    lines = []
    for name, version, repo, want in chart_list(lock):
        with tempfile.TemporaryDirectory() as tmp:
            runner(["helm", "pull", name, "--repo", repo, "--version", version, "--destination", tmp])
            pulled = sorted(Path(tmp).glob("*.tgz"))
            if len(pulled) != 1:
                raise ArchiveError(f"helm pull {name} {version}: expected one .tgz, got {len(pulled)}")
            got = sha256_file(pulled[0])
            lines.append(f'  {name}: "{got}"')
            if want and got != want:
                raise ArchiveError(f"chart {name} {version}: sha256 {got}, bundle.lock chartDigests says {want}")
            if not want:
                unpinned.append(name)
            shutil.copy2(pulled[0], dest / pulled[0].name)
            print(f"chart {pulled[0].name} {got}")
    if print_digests:
        print("chartDigests:\n" + "\n".join(lines))
        shutil.rmtree(dest)
    elif unpinned:
        shutil.rmtree(dest)
        raise ArchiveError(f"no bundle.lock chartDigests for {', '.join(unpinned)} "
                           "(run with --print-digests, review, pin)")
    else:
        replace_dir(dest, out / "charts")  # only the charts the lock lists now
    return lines


# ---------------------------------------------------------------- providers

def copy_providers(manifests: Path, out: Path) -> int:
    """Copy hack/fetch_crds.py's checked output folder into DIR/providers."""
    if not (manifests / ".complete").is_file():
        raise ArchiveError(f"{manifests}: not a complete hack/fetch_crds.py output folder")
    files = sorted(f for f in manifests.rglob("*") if f.is_file() and f.name != ".complete")
    if not files:
        raise ArchiveError(f"{manifests}: no manifests there")
    dest = staging(out, "providers")
    for f in files:
        target = dest / f.relative_to(manifests)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, target)
    replace_dir(dest, out / "providers")
    print(f"providers {len(files)} files")
    return len(files)


# ---------------------------------------------------------------- binaries

def binary_list(lock: dict) -> List[tuple]:
    """(file name in bin/, URL, sha256 of the download, member to extract or None)."""
    k8s = lock["kubernetes"]["version"]
    tools = lock["tools"]
    capi = lock["clusterAPI"]["core"]["version"]
    t = (lock.get("bootstrapAppliance") or {}).get("toolChecksums") or {}
    b = lock.get("binarySHA256") or {}
    return [
        ("kind", f"https://github.com/kubernetes-sigs/kind/releases/download/{tools['kind']}/kind-linux-amd64",
         t.get("kind", ""), None),
        ("kubectl", f"https://dl.k8s.io/release/{k8s}/bin/linux/amd64/kubectl", t.get("kubectl", ""), None),
        ("helm", f"https://get.helm.sh/helm-{tools['helm']}-linux-amd64.tar.gz", t.get("helm", ""),
         "linux-amd64/helm"),
        ("clusterctl", f"https://github.com/kubernetes-sigs/cluster-api/releases/download/{capi}/clusterctl-linux-amd64",
         b.get("clusterctl-linux-amd64", ""), None),
        # Copies images into the archive's OCI layout, and from it into the site registry.
        ("oras", f"https://github.com/oras-project/oras/releases/download/{tools['oras']}/"
                 f"oras_{tools['oras'].lstrip('v')}_linux_amd64.tar.gz",
         b.get("oras-linux-amd64.tar.gz", ""), "oras"),
        # dciab seed encrypts the generated platform CA key with age; age-keygen makes identities.
        ("age", f"https://github.com/FiloSottile/age/releases/download/{tools['age']}/age-{tools['age']}-linux-amd64.tar.gz",
         b.get("age-linux-amd64.tar.gz", ""), "age/age"),
        ("age-keygen", f"https://github.com/FiloSottile/age/releases/download/{tools['age']}/age-{tools['age']}-linux-amd64.tar.gz",
         b.get("age-linux-amd64.tar.gz", ""), "age/age-keygen"),
        # Uploads dciab mgmt's CAPI exports to an S3 site target (docs/BACKUP.md).
        ("rclone", f"https://github.com/rclone/rclone/releases/download/{tools['rclone']}/"
                   f"rclone-{tools['rclone']}-linux-amd64.zip",
         b.get("rclone-linux-amd64.zip", ""), f"rclone-{tools['rclone']}-linux-amd64/rclone"),
        # Checks the archive's signed MANIFEST at the site (dciab verify-archive).
        ("cosign", f"https://github.com/sigstore/cosign/releases/download/{tools['cosign']}/cosign-linux-amd64",
         b.get("cosign-linux-amd64", ""), None),
    ]


def download(url: str, dest: Path) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "dciab-archive"})
    with urllib.request.urlopen(req, timeout=300) as resp, dest.open("wb") as f:
        shutil.copyfileobj(resp, f)


def fetch_binaries(lock: dict, out: Path, fetch: Callable[[str, Path], None] = download,
                   print_sums: bool = False, binaries: Optional[List[tuple]] = None,
                   folder: str = "bin") -> List[str]:
    """Download binary_list(lock) (or the given binaries) into DIR/<folder>, each checked."""
    dest = staging(out, folder)
    lines = []
    for name, url, want, member in (binary_list(lock) if binaries is None else binaries):
        if not print_sums and not SHA256.fullmatch(want or ""):
            raise ArchiveError(f"{name}: no sha256 pinned in bundle.lock for {url} (run with --print-sums, review, pin)")
        with tempfile.TemporaryDirectory() as tmp:
            got_file = Path(tmp) / "download"
            fetch(url, got_file)
            got = sha256_file(got_file)
            lines.append(f"{name}: {got}  {url}")
            if print_sums:
                print(lines[-1])
                continue
            if got != want:
                raise ArchiveError(f"{name}: {url} has sha256 {got}, bundle.lock says {want}")
            if member:
                with (Path(tmp) / name).open("wb") as f:
                    if url.endswith(".zip"):
                        with zipfile.ZipFile(got_file) as zf:
                            try:
                                src = zf.open(member)
                            except KeyError:
                                raise ArchiveError(f"{name}: {member} is not a file in {url}") from None
                            with src:
                                shutil.copyfileobj(src, f)
                    else:
                        with tarfile.open(got_file) as tar:
                            src = tar.extractfile(member)
                            if src is None:
                                raise ArchiveError(f"{name}: {member} is not a file in {url}")
                            shutil.copyfileobj(src, f)
                got_file = Path(tmp) / name
            target = dest / name
            shutil.move(str(got_file), target)
            # For a run from the payload folder itself; the archive's tar takes its modes from the
            # content (verify.is_program: these are ELF), not from this bit (#442).
            target.chmod(0o755)
            print(f"bin   {name} {want}")
    if print_sums:
        shutil.rmtree(dest)
    else:
        replace_dir(dest, out / folder)  # all verified, or the old set stays
    return lines


# ---------------------------------------------------------------- node disks

# Platforms a full archive can't ship without (--require-built). vSphere and Metal3 disks
# join once their lanes build them.
REQUIRED_DISKS = ("proxmox",)
DISK_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def disk_list(lock: dict) -> List[tuple]:
    """(platform, ref, file, sha256) for every node disk entry in bundle.lock."""
    disks = (((lock.get("nodeImages") or {}).get("published") or {}).get("disks") or {})
    out = []
    for platform, entry in disks.items():
        entry = entry or {}
        out.append((platform, entry.get("ref") or "", entry.get("file") or "", entry.get("sha256") or ""))
    return out


def local_nodes(disks: Dict[str, Path], out: Path) -> List[dict]:
    """Lay out disks built on this host (platform -> file) as pull_nodes does, without bundle.lock:
    DIR/nodes/<platform>/<file>, its .sha256sum and nodes.yaml."""
    dest = staging(out, "nodes")
    record = []
    for platform, src in sorted(disks.items()):
        if not re.fullmatch(r"[a-z0-9]+", platform):
            raise ArchiveError(f"--local-disk {platform}=...: not a platform name")
        if not src.is_file() or not DISK_FILE.fullmatch(src.name):
            raise ArchiveError(f"--local-disk {platform}={src}: not a file with a plain name")
        folder = dest / platform
        folder.mkdir()
        disk = folder / src.name
        shutil.copyfile(src, disk)
        got = sha256_file(disk)
        (folder / f"{src.name}.sha256sum").write_text(f"{got}  {src.name}\n")
        record.append({"platform": platform, "file": f"nodes/{platform}/{src.name}", "sha256": got,
                       "ref": f"local:{src.name}"})
        print(f"nodes {platform} {src.name} {got} (local)")
    (dest / "nodes.yaml").write_text(yaml.safe_dump({"disks": record}, sort_keys=False))
    replace_dir(dest, out / "nodes")
    return record


def pull_nodes(lock: dict, out: Path, runner: Runner = run, oras: str = "oras",
               require_built: bool = False) -> List[dict]:
    """Pull every pinned node disk into DIR/nodes/<platform>/ and check it against bundle.lock."""
    disks = disk_list(lock)
    refs = {p: ref for p, ref, _f, _s in disks}
    # Every required disk must be listed and pinned: a missing key or a missing block counts.
    missing = [p for p in REQUIRED_DISKS if not refs.get(p)]
    if require_built and missing:
        raise ArchiveError(f"nodeImages.published.disks.{', '.join(missing)}: not published and pinned yet "
                           "(lab-node-image.yml publishes them on main; pin the digests it prints)")
    dest = staging(out, "nodes")
    record = []
    for platform, ref, file, want in disks:
        if not ref:
            print(f"nodes {platform}: not published yet, skipped")
            continue
        if not DIGEST.fullmatch(ref.partition("@")[2]):
            raise ArchiveError(f"nodeImages.published.disks.{platform}.ref: {ref} is not pinned by digest")
        if not DISK_FILE.fullmatch(file):
            raise ArchiveError(f"nodeImages.published.disks.{platform}.file: {file!r} is not a plain file name")
        if not SHA256.fullmatch(want):
            raise ArchiveError(f"nodeImages.published.disks.{platform}.sha256: pin the disk's sha256 (64 hex)")
        folder = dest / platform
        folder.mkdir()
        runner([oras, "pull", "--output", str(folder), ref])
        disk = folder / file
        if not disk.is_file() or disk.is_symlink():
            raise ArchiveError(f"{ref}: the artifact has no {file}")
        got = sha256_file(disk)
        if got != want:
            raise ArchiveError(f"{ref}: {file} has sha256 {got}, bundle.lock says {want}")
        # Metal3 and the template step check <disk>.sha256sum next to the disk.
        (folder / f"{file}.sha256sum").write_text(f"{got}  {file}\n")
        for extra in folder.iterdir():
            if extra.name not in (file, f"{file}.sha256sum"):
                if extra.is_dir() and not extra.is_symlink():
                    shutil.rmtree(extra)
                else:
                    extra.unlink()
        record.append({"platform": platform, "file": f"nodes/{platform}/{file}", "sha256": got, "ref": ref})
        print(f"nodes {platform} {file} {got}")
    (dest / "nodes.yaml").write_text(yaml.safe_dump({"disks": record}, sort_keys=False))
    replace_dir(dest, out / "nodes")  # all verified, or the old set stays
    return record


# ---------------------------------------------------------------- sums

def work_file(rel: Path) -> bool:
    """A file under the payload that isn't part of it: dot files are this tool's own work files
    (staging, temporary writes, the lock), and images/ingest/ is oras's work folder in the OCI
    layout (partial downloads; the layout itself is oci-layout, index.json and blobs/)."""
    return any(part.startswith(".") for part in rel.parts) or rel.parts[:2] == ("images", "ingest")


def write_sums(out: Path) -> Path:
    sums = out / "SHA256SUMS"
    lines = []
    for path in sorted(p for p in out.rglob("*") if p.is_file() and p != sums
                       and not work_file(p.relative_to(out))):
        lines.append(f"{sha256_file(path)}  {path.relative_to(out).as_posix()}")
    write_atomic(sums, "\n".join(lines) + "\n")
    print(f"sums  {len(lines)} files")
    return sums


# ---------------------------------------------------------------- main

def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("digests", help="print imageDigests lines for unpinned images")
    d.add_argument("--inventory", type=Path, required=True)
    i = sub.add_parser("images", help="copy images by digest into DIR/images")
    i.add_argument("--inventory", type=Path, required=True)
    i.add_argument("--out", type=Path, required=True)
    i.add_argument("--only", action="append", help="copy only images whose reference contains this text")
    i.add_argument("--oras", default="oras", help="the oras binary (archive.py binaries puts one in DIR/bin)")
    c = sub.add_parser("charts", help="pull charts into DIR/charts")
    c.add_argument("--out", type=Path, required=True)
    c.add_argument("--print-digests", action="store_true", help="print chartDigests lines instead of failing")
    v = sub.add_parser("providers", help="copy hack/fetch_crds.py's manifests into DIR/providers")
    v.add_argument("--out", type=Path, required=True)
    v.add_argument("--manifests", type=Path, required=True, help="hack/fetch_crds.py's output folder")
    b = sub.add_parser("binaries", help="download pinned binaries into DIR/bin")
    b.add_argument("--out", type=Path, required=True)
    b.add_argument("--print-sums", action="store_true", help="print each download's sha256 instead of checking")
    b.add_argument("--only", action="append", default=[], metavar="NAME",
                   help="download only this binary (repeatable), e.g. the release job's cosign")
    n = sub.add_parser("nodes", help="pull the pinned node disks into DIR/nodes")
    n.add_argument("--out", type=Path, required=True)
    n.add_argument("--oras", default="oras", help="the oras binary (archive.py binaries puts one in DIR/bin)")
    # One or the other: a local disk is never checked against bundle.lock, so it can't stand in
    # for the published, pinned disk a full archive requires.
    pick = n.add_mutually_exclusive_group()
    pick.add_argument("--require-built", action="store_true",
                      help="refuse while a required node disk isn't published and pinned (the full archive)")
    pick.add_argument("--local-disk", action="append", default=[], metavar="PLATFORM=FILE",
                      help="lay out a disk built on this host instead of pulling the pinned ones (repeatable; "
                           "not with --require-built)")
    s = sub.add_parser("sums", help="write DIR/SHA256SUMS")
    s.add_argument("--out", type=Path, required=True)
    args = p.parse_args(argv)

    mirror_timeout = None
    if args.cmd == "images":
        try:
            mirror_timeout = oras_cp_timeout()
        except ValueError as exc:
            print(f"archive: {exc}", file=sys.stderr)
            return 2

    out = getattr(args, "out", None)
    if out is not None:
        out.mkdir(parents=True, exist_ok=True)
        # One run at a time per payload: they share the layout, images.yaml and SHA256SUMS.
        lock_file = (out / ".lock").open("w")
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"archive: another archive.py run is using {out}", file=sys.stderr)
            return 1
    try:
        if args.cmd == "digests":
            lines = resolve_digests(read_inventory(args.inventory))
            print("imageDigests:\n" + "\n".join(lines) if lines else "every image is pinned")
        elif args.cmd == "images":
            copy_images(read_inventory(args.inventory), args.out, args.only, oras=args.oras,
                        mirror_timeout=mirror_timeout)
        elif args.cmd == "charts":
            pull_charts(load_lock(), args.out, args.print_digests)
        elif args.cmd == "providers":
            copy_providers(args.manifests, args.out)
        elif args.cmd == "binaries":
            lock = load_lock()
            chosen = None
            if args.only:
                chosen = [b for b in binary_list(lock) if b[0] in args.only]
                unknown = sorted(set(args.only) - {b[0] for b in chosen})
                if unknown:
                    raise ArchiveError(f"--only: no such binary: {', '.join(unknown)}")
            fetch_binaries(lock, args.out, print_sums=args.print_sums, binaries=chosen)
        elif args.cmd == "nodes" and args.local_disk:
            pairs = [d.partition("=") for d in args.local_disk]
            if any(not sep or not f for _, sep, f in pairs):
                raise ArchiveError("--local-disk takes PLATFORM=FILE")
            local_nodes({p: Path(f) for p, _, f in pairs}, args.out)
        elif args.cmd == "nodes":
            pull_nodes(load_lock(), args.out, oras=args.oras, require_built=args.require_built)
        elif args.cmd == "sums":
            write_sums(args.out)
    except (ArchiveError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        detail = getattr(exc, "stderr", "") or ""
        if isinstance(detail, bytes):   # a TimeoutExpired keeps bytes even in text mode
            detail = detail.decode(errors="replace")
        print(f"archive: {exc}{(': ' + detail.strip()) if detail else ''}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
