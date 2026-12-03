#!/usr/bin/env python3
"""Adds a Docker Hub pull-through mirror to Docker's daemon.json (registry-mirrors), keeping
every other setting the file holds (#264). The dockerhub-mirror action runs it on hosted
runners, then restarts Docker: kind (helm/kind-action) pulls docker.io/kindest/node through
Docker's daemon, which doesn't read podman's registries.conf. Docker tries the mirror first and
falls back to Docker Hub itself when the mirror lacks an image.

    python3 hack/ci/docker_registry_mirror.py DAEMON_JSON MIRROR_URL

Prints "changed" when it wrote the file (Docker needs a restart) and "unchanged" when the
mirror was already there. Exits 1, writing nothing, when the file isn't a JSON object.
"""

import json
import os
import sys
from pathlib import Path


def add_mirror(path: Path, mirror: str) -> bool:
    config = json.loads(path.read_text().strip() or "{}") if path.exists() else {}
    if not isinstance(config, dict):
        raise ValueError(f"{path} isn't a JSON object")
    mirrors = config.get("registry-mirrors") or []
    if isinstance(mirrors, str):   # one mirror, written without the list
        mirrors = [mirrors]
    if mirror in mirrors:
        return False
    config["registry-mirrors"] = [mirror] + list(mirrors)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".dciab-tmp")
    tmp.write_text(json.dumps(config, indent=2) + "\n")
    os.replace(tmp, path)
    return True


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2 or not args[1].startswith("https://"):
        print("usage: docker_registry_mirror.py DAEMON_JSON https://MIRROR", file=sys.stderr)
        return 2
    try:
        print("changed" if add_mirror(Path(args[0]), args[1]) else "unchanged")
    except ValueError as exc:   # json.JSONDecodeError is a ValueError
        print(f"docker_registry_mirror.py: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
