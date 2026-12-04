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

Each grant's propagate flag is compared too (#408): at a grant's own path the tree's value is the
effective propagate flag for that privilege (ORed across the roles granted at the path, ANDed
between the user's and the token's), so a grant set with --propagate 1 where docs/PROXMOX.md says
0 (SDN.Use on every VLAN of a bridge, say) shows there. Until a lab run confirms the lab's tokens were set
with docs/PROXMOX.md's flags, a mismatch is a warning, not a failure (STRICT_PROPAGATE).
"""
import json
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))
from dciab_validate.proxmox_privs import grants  # noqa: E402

# False: a propagate mismatch is printed as a ::warning:: and the check still passes. Set it to
# True once a lab run of lab-mgmt.yml shows no "propagate on" warning (#408).
STRICT_PROPAGATE = False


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


def propagate_findings(want, tree: dict) -> list:
    """Every privilege a grant gives whose effective propagate flag at the grant's own path isn't
    the grant's (tree[g.path][p] == int(g.propagate)); a missing one is findings()' to report.

    The tree's value is the effective flag, not one ACL's: ORed across the roles that grant the
    privilege at the path, ANDed between the user's and the token's ACLs."""
    out = []
    for g in want:
        held = tree.get(g.path) or {}
        wrong = [p for p in g.privileges if p in held and held[p] != int(g.propagate)]
        if wrong:
            out.append(f"propagate on {g.path}: {', '.join(wrong)} held with propagate"
                       f" {held[wrong[0]]}, docs/PROXMOX.md says {int(g.propagate)}")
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
    want = grants(px)
    found = findings(want, tree)
    propagate = propagate_findings(want, tree)
    if STRICT_PROPAGATE:
        found += propagate
    else:
        for f in propagate:
            print(f"::warning::lab: token {token}: {f} (a warning for now, #408)")
    for f in found:
        print(f"lab: token {token}: {f}", file=sys.stderr)
    if found:
        print(f"lab: token {token} must hold exactly docs/PROXMOX.md's privileges (above)", file=sys.stderr)
        return 1
    flags = "and propagate flags" if not propagate else f"({len(propagate)} propagate flag(s) differ, above)"
    print(f"token {token}: exactly docs/PROXMOX.md's privileges {flags} on {len(tree)} path(s), nothing more")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
