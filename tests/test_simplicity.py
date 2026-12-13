"""Guards against complexity creeping back in: the code's cognitive complexity
(hack/complexity.sh, complexipy) and the length of the operator's pages."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "hack"))

from complexity_snapshot import growth  # noqa: E402

# A page an operator reads start to finish stays short; past this, split it. Reference pages
# that are generated or looked things up in are exempt, and so is the roadmap.
PAGE_LINES = 250
EXEMPT = {"docs/CONFIG.md", "docs/CLI.md", "docs/ROADMAP.md"}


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
