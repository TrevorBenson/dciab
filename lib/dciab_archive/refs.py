"""Container image references, spelled one way wherever DCiaB compares them.

bundle.lock, the payload's images.yaml, add-on manifests and kubeadm can each spell a Docker Hub
image differently. normalize() is the one rule every reader uses: dciab media's preload, dciab
seed and dciab services (seed.plan.find_image), and the archive's image inventory
(build/inventory.py, which imports it from lib/).
"""


def normalize(ref: str) -> str:
    """Docker Hub's short forms spelled out; any tag or digest is kept. caddy, library/caddy,
    docker.io/caddy and index.docker.io/library/caddy are all docker.io/library/caddy;
    coredns/coredns is docker.io/coredns/coredns. A name whose first part is a registry (it
    has a dot or a port, or is localhost) is left as it is."""
    if ref.startswith("index.docker.io/"):
        ref = "docker.io/" + ref[len("index.docker.io/"):]
    if "/" not in ref:
        return "docker.io/library/" + ref
    first, rest = ref.split("/", 1)
    if first == "docker.io":
        return ref if "/" in rest else "docker.io/library/" + rest
    if "." in first or ":" in first or first == "localhost":
        return ref
    return "docker.io/" + ref
