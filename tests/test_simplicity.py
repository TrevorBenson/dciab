"""Guards against complexity creeping back in: the code's cognitive complexity
(hack/complexity.sh, complexipy) and the length of the operator's pages."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "hack"))

from complexity_snapshot import growth  # noqa: E402

# An operator page (README.md and docs/*.md) stays short; past this, split it. CONFIG.md, the
# generated reference, is exempt until its guided half is split out.
PAGE_LINES = 250
EXEMPT = {"docs/CONFIG.md"}


def test_the_snapshot_only_shrinks():
    old = {("a.py", "f"): 40, ("a.py", "g"): 30}
    assert growth(old, {("a.py", "f"): 35}) == []
    assert growth(old, {("a.py", "f"): 41}) == ["a.py: f went from 40 to 41 in the snapshot"]
    assert growth(old, {("b.py", "h"): 26}) == ["b.py: h (26) is new to the snapshot"]


def test_the_snapshot_holds_only_functions_over_the_limit():
    limit = int(next(line.split("=")[1] for line in (ROOT / "hack/complexity.sh").read_text().splitlines()
                     if line.startswith("LIMIT=")))
    snap = json.loads((ROOT / "complexipy-snapshot.json").read_text())
    scores = [fn["complexity"] for e in snap for fn in e["functions"]]
    assert scores and min(scores) > limit


def test_operator_pages_stay_short():
    pages = [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]
    long = {str(p.relative_to(ROOT)): n for p in pages
            if (n := len(p.read_text().splitlines())) > PAGE_LINES and str(p.relative_to(ROOT)) not in EXEMPT}
    assert long == {}, f"split these pages (over {PAGE_LINES} lines): {long}"


def test_the_check_changes_nothing_and_never_shallows_a_clone():
    text = (ROOT / "hack/complexity.sh").read_text()
    assert "--no-write-fetch-head" in text and "is-shallow-repository" in text
    assert "GIT_TERMINAL_PROMPT=0" in text and "timeout 60 git fetch" in text
    assert 'cp "$tmp/snap.json" "$SNAP"' in text   # complexipy's rewrite is undone
