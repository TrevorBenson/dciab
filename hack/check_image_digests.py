#!/usr/bin/env python3
"""Check the image references bundle.lock pins: images, day0.images, the build bases in
BUILD_BASES, the node image's build inputs in NODE_IMAGE_INPUTS (the bootc base and
bootc-image-builder), and imageDigests (the digests recorded for images other manifests name
by tag).

    python3 hack/check_image_digests.py                         # the PR gate
    python3 hack/check_image_digests.py --drift [--report FILE] # the weekly drift report

The gate checks that every reference is pinned by digest and that the registry still serves
that digest. It doesn't fail when an upstream tag moves: a rebuilt debian:trixie-slim is no
reason to fail every pull request. For an entry without a digest it prints the pinned
reference to use.

--drift compares each pinned digest with what its tag serves now and lists those that moved
(reference, pinned digest, current digest), each reference once with every pin it backs. It
always exits 0 once it has checked them; .github/workflows/image-drift.yml turns the report
into one issue, found by the hidden marker on the report's first line, which also counts what
drifted and what couldn't be checked. DCiaB's own images (OWN)
are left out: their tags don't move upstream, and the pins job tracks them. A reference pinned
by digest alone has no tag to compare, and is left out too unless DRIFT_TAGS names the tag to
follow. nodeImages.bootc.baseImage is left out that way: DCiaB's own build (lab-runner-image.yml), from the
RESF recipe at the commit nodeImages.bootc.sigRecipe pins, with no upstream tag; a new recipe
commit is a reviewed change to bundle.lock, not drift. nodeImages.bootc.bootcImageBuilder stays
image@sha256:<digest> (the node image build scripts require that form, and the images record
the reference as one of their inputs), and its drift is read from quay.io's latest, the only
tag that repository publishes. --report writes the report as Markdown, only when something
drifted or couldn't be checked.

Both need skopeo and registry access, so they run in CI. Every lookup goes through
registry_digest(), which retries a rate limit (429, toomanyrequests), a 5xx, a network error or a
stalled lookup with backoff, within one retry budget for the whole run, and fails every lookup at
once after the run's deadline (DEADLINE), so CI's job timeout holds (#264): hosted runners share
addresses, and Docker Hub limits anonymous pulls per address. Tag lookups stay on Docker Hub, never a
mirror, whose cached tag can be stale. When REGISTRY_AUTH_FILE names an auth file (CI writes
one when the repository has a read-only Docker Hub token), skopeo reads it; otherwise it pulls
anonymously; the quay.io (bootc-image-builder) and ghcr.io repositories it reads are public,
and their lookups get the same retries.
"""

from __future__ import annotations

import argparse
import hashlib
import math
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional, Tuple

import yaml

ROOT = Path(__file__).resolve().parent.parent

# Base images DCiaB builds its own images from (dotted paths into bundle.lock).
BUILD_BASES = ("pveAssistant.baseImage", "backupImage.base")

# The node image's build inputs (images/node-bootc/build.sh), checked when bundle.lock has
# them. An empty baseImage means build.sh builds the base from nodeImages.bootc.sigRecipe.
NODE_IMAGE_INPUTS = ("nodeImages.bootc.baseImage", "nodeImages.bootc.bootcImageBuilder")
UNSET_OK = {"nodeImages.bootc.baseImage": "empty: images/node-bootc/build.sh builds the base from "
                                          "nodeImages.bootc.sigRecipe"}

# Every build-time input DCiaB's own images are made from: the bases above, the chrony image's
# base (checked with day0.images) and the node image's inputs. The one list: build/inventory.py's
# NOT_SHIPPED leaves these out of the archive (#249).
BUILD_INPUTS = (*BUILD_BASES, "day0.images.chronyBase", *NODE_IMAGE_INPUTS)

# Images DCiaB builds and CI publishes (build/inventory.py's BUILT): left out of --drift.
OWN = ("images.pveAssistant", "images.backup", "day0.images.chrony")
# DCiaB's own builds of provider images, also left out of --drift (pushed and pinned together).
OVERRIDES = "clusterAPI.imageOverrides"

# References pinned by digest alone (image@sha256:...) whose drift --drift reads from this tag.
DRIFT_TAGS = {"nodeImages.bootc.bootcImageBuilder": "latest"}


def lookup(lock: dict, dotted: str):
    node = lock
    for key in dotted.split("."):
        node = (node or {}).get(key)
    return node


def pinned_images(lock: dict) -> dict:
    """Every image reference the check covers, by name."""
    images = {f"images.{k}": v for k, v in lock["images"].items()}
    images.update({f"day0.images.{k}": v for k, v in lock.get("day0", {}).get("images", {}).items()})
    images.update({path: lookup(lock, path) for path in BUILD_BASES})
    images.update({path: lookup(lock, path) for path in NODE_IMAGE_INPUTS if lookup(lock, path) is not None})
    # Images DCiaB runs in place of a provider manifest's (render_components.py).
    images.update({f"{OVERRIDES}[{k}]": v for k, v in ((lock.get("clusterAPI") or {}).get("imageOverrides") or {}).items()})
    return images


def split(ref: str) -> Tuple[str, str, str]:
    """registry/repo[:tag][@sha256:...] -> (repo, tag or '', digest or '')."""
    name, _, digest = ref.partition("@")
    repo, tag = name, ""
    if ":" in name.rsplit("/", 1)[-1]:
        repo, tag = name.rsplit(":", 1)
    return repo, tag, digest


# A lookup that may succeed if tried again: a rate limit, a server error or a network error.
# "manifest unknown" or "unauthorized" fails at once.
TRANSIENT = re.compile(rb"toomanyrequests|too many requests|\b429\b|unexpected HTTP status: 5\d\d"
                       rb"|\b50[0234] (?:Internal|Bad Gateway|Service Unavailable|Gateway Time)"
                       rb"|connection reset by peer|connection refused|i/o timeout|TLS handshake timeout"
                       rb"|\bEOF\b", re.I)
LOOKUP_TIMEOUT = 60      # seconds for one skopeo inspect; a stalled lookup counts as transient
BACKOFF = (5, 15, 30)    # seconds before each retry of one lookup
RETRY_BUDGET = 180       # seconds of backoff and stalls all the run's retries may spend together
# Seconds from the run's first lookup after which every lookup fails at once, so the run ends
# inside the CI jobs' timeouts (image-digests: 10 minutes) with its own report, whatever mix of
# slow answers, stalls and retries it met.
DEADLINE = 420

_budget = {"left": RETRY_BUDGET}
_deadline = {"at": None}


class DeadlinePassed(subprocess.CalledProcessError):
    """A lookup not tried because the run's DEADLINE passed."""


def time_left() -> float:
    """Seconds until the run's lookup deadline; the first call starts the clock."""
    now = time.monotonic()
    if _deadline["at"] is None:
        _deadline["at"] = now + DEADLINE
    return _deadline["at"] - now


def skopeo_raw(ref: str, run=None, sleep=None) -> bytes:
    """skopeo inspect --raw docker://ref, retried with backoff while the error is transient, the
    run's retry budget lasts and its deadline hasn't passed. Raises CalledProcessError (a timeout
    becomes one; DeadlinePassed once the deadline has passed) when it gives up."""
    run, sleep = run or subprocess.run, sleep or time.sleep
    cmd = ["skopeo", "inspect", "--raw", f"docker://{ref}"]
    for attempt in range(len(BACKOFF) + 1):
        left = time_left()
        if left <= 0:
            raise DeadlinePassed(124, cmd, stderr=(f"not looked up: the run's {DEADLINE}s deadline for "
                                                   "registry lookups passed").encode())
        timeout = LOOKUP_TIMEOUT if left >= LOOKUP_TIMEOUT else max(1, math.ceil(left))
        try:
            return run(cmd, check=True, capture_output=True, timeout=timeout).stdout
        except subprocess.TimeoutExpired:
            err = subprocess.CalledProcessError(124, cmd, stderr=f"timed out after {timeout}s".encode())
            _budget["left"] -= timeout   # a stall spends the retry budget too
        except subprocess.CalledProcessError as exc:
            err = exc
            if not TRANSIENT.search(exc.stderr or b""):
                raise
        if attempt == len(BACKOFF) or _budget["left"] < BACKOFF[attempt] or time_left() < BACKOFF[attempt]:
            raise err
        wait = BACKOFF[attempt]
        _budget["left"] -= wait
        last = ((err.stderr or b"").decode(errors="replace").strip().splitlines() or ["error"])[-1]
        print(f"{ref}: {last}; retrying in {wait}s", file=sys.stderr)
        sleep(wait)
    raise AssertionError("unreachable")


def registry_digest(ref: str) -> str:
    """The digest the registry serves for ref (repo:tag or repo@digest): the sha256 of the raw
    manifest, an index for a multi-arch tag."""
    return "sha256:" + hashlib.sha256(skopeo_raw(ref)).hexdigest()


def entries(lock: dict) -> List[Tuple[str, str]]:
    """(name, reference) for every reference checked; imageDigests become tag@digest."""
    out = list(pinned_images(lock).items())
    out += [("imageDigests", f"{tagged}@{pinned}") for tagged, pinned in (lock.get("imageDigests") or {}).items()]
    return out


def gate(lock: dict) -> int:
    failed = False
    for name, ref in entries(lock):
        if not ref:
            if name in UNSET_OK:
                print(f"{name}: {UNSET_OK[name]}")
            elif name in NODE_IMAGE_INPUTS:
                print(f"{name}: not pinned; pin it as image@sha256:<digest>")
                failed = True
            else:
                # Published by DCiaB's own CI, then pinned (e.g. images.pveAssistant).
                print(f"{name}: not published yet; pin it once CI has published it")
            continue
        repo, tag, pinned = split(ref)
        if not pinned:
            try:
                use = f"; use {ref}@{registry_digest(ref)}"
            except DeadlinePassed:
                use = ""
            except subprocess.CalledProcessError as exc:
                use = f" (and the registry doesn't serve it: {(exc.stderr or b'').decode(errors='replace').strip()})"
            print(f"{name}: {ref} is not pinned{use}")
            failed = True
            continue
        try:
            actual = registry_digest(f"{repo}@{pinned}")
        except subprocess.CalledProcessError as exc:
            err = (exc.stderr or b"").decode(errors="replace").strip()
            if isinstance(exc, DeadlinePassed):
                print(f"{name}: {ref}: not checked ({err})")
            else:
                print(f"{name}: {ref}: the registry doesn't serve {pinned} any more ({err})")
            failed = True
            continue
        if actual != pinned:
            print(f"{name}: {ref}: the registry served {actual} for {pinned}")
            failed = True
        else:
            print(f"{name}: {ref} ok")
    return 1 if failed else 0


def drift(lock: dict) -> Tuple[List[Tuple[str, str, str, str]], List[Tuple[str, str, str]]]:
    """([(names, tagged ref, pinned, current)] that moved, [(names, ref, error)] not checked).
    A reference several pins share is looked up once; names lists them all ("a, b")."""
    moved, errors = [], []
    by_ref = {}
    for name, ref in entries(lock):
        if not ref or name in OWN or name.startswith(OVERRIDES):
            continue
        repo, tag, pinned = split(ref)
        tag = tag or DRIFT_TAGS.get(name, "")
        if not tag or not pinned:
            continue   # nothing to compare: pinned by digest alone, or unpinned (the gate's job)
        by_ref.setdefault((f"{repo}:{tag}", pinned), []).append(name)
    for (tagged, pinned), names in by_ref.items():
        name = ", ".join(names)
        try:
            current = registry_digest(tagged)
        except subprocess.CalledProcessError as exc:
            errors.append((name, tagged, (exc.stderr or b"").decode(errors="replace").strip()))
            continue
        if current != pinned:
            moved.append((name, tagged, pinned, current))
            print(f"{name}: {tagged} is pinned to {pinned}; the tag now serves {current}")
        else:
            print(f"{name}: {tagged} unchanged")
    return moved, errors


MARKER = "<!-- dciab:image-drift"   # image-drift.yml finds its issue by it, whatever its title or labels


def names_md(names: str) -> str:
    return ", ".join(f"`{n}`" for n in names.split(", "))


def report(moved, errors) -> str:
    lines = [f"{MARKER} drifted={len(moved)} errors={len(errors)} -->", "",
             "Pinned references in `bundle.lock` whose upstream tag now serves another digest. "
             "Re-pin them in a PR once the new build is reviewed; rebuild the images built from a "
             "base that moved (`hack/check_image_digests.py --drift`).", ""]
    if moved:
        lines += ["| bundle.lock | Reference | Pinned digest | Current digest |", "| --- | --- | --- | --- |"]
        lines += [f"| {names_md(n)} | `{t}` | `{p}` | `{c}` |" for n, t, p, c in moved]
    else:
        lines += ["Nothing drifted in this run."]
    if errors:
        lines += ["", "Couldn't check:", ""] + [f"- {names_md(n)} (`{t}`): {e or 'error'}" for n, t, e in errors]
    return "\n".join(lines) + "\n"


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--drift", action="store_true", help="report pins whose upstream tag moved (never fails on drift)")
    p.add_argument("--report", type=Path, help="with --drift: write the Markdown report here when anything drifted")
    args = p.parse_args(argv)
    lock = yaml.safe_load((ROOT / "bundle.lock").read_text())
    if not args.drift:
        return gate(lock)
    moved, errors = drift(lock)
    if args.report and (moved or errors):
        args.report.write_text(report(moved, errors))
    print(f"{len(moved)} drifted, {len(errors)} not checked")
    return 0


if __name__ == "__main__":
    sys.exit(main())
