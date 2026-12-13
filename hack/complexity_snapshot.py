"""Compares complexipy-snapshot.json with another copy of it (main's): the snapshot may only
shrink. A function new to it, or with a higher score than before, is refused. hack/complexity.sh
runs it; exits 1 with the reasons, 0 when the snapshot only kept or lowered entries."""
import json
import sys


def entries(path):
    with open(path) as f:
        return {(e["path"], fn["name"]): fn["complexity"] for e in json.load(f) for fn in e["functions"]}


def growth(old, new):
    out = []
    for key, score in sorted(new.items()):
        if key not in old:
            out.append(f"{key[0]}: {key[1]} ({score}) is new to the snapshot")
        elif score > old[key]:
            out.append(f"{key[0]}: {key[1]} went from {old[key]} to {score} in the snapshot")
    return out


if __name__ == "__main__":
    problems = growth(entries(sys.argv[1]), entries(sys.argv[2]))
    for p in problems:
        print(f"hack/complexity.sh: {p}: the snapshot only shrinks; split the function instead", file=sys.stderr)
    sys.exit(1 if problems else 0)
