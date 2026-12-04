#!/usr/bin/env python3
"""The lab's exact token check (task 0008, #253): the CAPMOX token holds docs/PROXMOX.md's
privileges and nothing else.

    python3 hack/lab/token_exact.py PERMISSIONS.json CONFIG TOKEN_ID

PERMISSIONS.json is the token's own effective permissions, the whole tree (GET
/access/permissions with the token, no path): {path: {privilege: propagate}}. CONFIG is the
lab's site config; its spec.platform.proxmox gives the grants (proxmox_privs.grants, the list
docs/PROXMOX.md is written from). Exits 1 when the token holds a privilege on a path that no
grant gives there (a grant reaches the paths below it only when it propagates), or lacks one a
grant needs. `dciab validate --live` only refuses the too-broad privileges at a site; the lab
refuses every extra one (lab CI only, not in the product).
"""
import json
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))
from dciab_validate.proxmox_privs import grants  # noqa: E402


def allowed(want, path: str) -> set:
    """What the grants give on path: a grant on path itself, or on a parent when it propagates."""
    # The union is the safe direction: Proxmox lets a deeper ACL replace inherited roles, so a
    # path may hold less than this, never more; anything beyond it is reported as extra.
    out = set()
    for g in want:
        if path == g.path or (g.propagate and path.startswith(g.path.rstrip("/") + "/")):
            out.update(g.privileges)
    return out


def findings(want, tree: dict) -> list:
    """Every extra privilege by path, then every missing one; empty when the token is exact."""
    out = []
    for path in sorted(tree):
        extra = sorted(set(tree[path] or {}) - allowed(want, path))
        if extra:
            out.append(f"extra on {path}: {', '.join(extra)}")
    for g in want:
        lacking = [p for p in g.privileges if p not in (tree.get(g.path) or {})]
        if lacking:
            out.append(f"missing on {g.path}: {', '.join(lacking)}")
    return out


def main(argv) -> int:
    if len(argv) != 4:
        print(__doc__.strip().splitlines()[3].strip(), file=sys.stderr)
        return 2
    perms, config, token = argv[1:]
    try:
        tree = json.loads(Path(perms).read_text())
        px = yaml.safe_load(Path(config).read_text())["spec"]["platform"]["proxmox"]
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as e:
        print(f"lab: can't read the token's permissions or the site config ({e})", file=sys.stderr)
        return 1
    if not isinstance(tree, dict) or not all(isinstance(v, dict) for v in tree.values()):
        print(f"lab: {perms} isn't a permission tree ({{path: {{privilege: propagate}}}})", file=sys.stderr)
        return 1
    found = findings(grants(px), tree)
    for f in found:
        print(f"lab: token {token}: {f}", file=sys.stderr)
    if found:
        print(f"lab: token {token} must hold exactly docs/PROXMOX.md's privileges (above)", file=sys.stderr)
        return 1
    print(f"token {token}: exactly docs/PROXMOX.md's privileges on {len(tree)} path(s), nothing more")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
