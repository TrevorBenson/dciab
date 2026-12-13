"""docs/diagrams: each Excalidraw source has a current PNG beside it, kept small, and shown in a doc."""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "hack"))

from render_diagrams import KEY, png_text, source_sha  # noqa: E402

SOURCES = sorted((ROOT / "docs/diagrams").glob("*.excalidraw"))
MAX_BYTES = 300_000


def test_there_are_diagrams():
    assert {s.stem for s in SOURCES} >= {"site-networks", "day0-run", "design-choices", "trust-and-secrets"}


@pytest.mark.parametrize("src", SOURCES, ids=lambda p: p.stem)
def test_each_png_is_rendered_from_its_current_source(src):
    png = src.with_suffix(".png")
    assert png.is_file(), f"render it: python3 hack/render_diagrams.py ({png.name} is missing)"
    assert png_text(png.read_bytes()).get(KEY.decode()) == source_sha(src), \
        f"{src.name} changed since {png.name} was rendered: python3 hack/render_diagrams.py"
    assert png.stat().st_size <= MAX_BYTES, f"{png.name} is over {MAX_BYTES} bytes"


@pytest.mark.parametrize("src", SOURCES, ids=lambda p: p.stem)
def test_each_diagram_is_shown_in_a_doc(src):
    pages = [ROOT / "README.md", *(ROOT / "docs").glob("*.md")]
    assert any(f"diagrams/{src.stem}.png" in p.read_text() for p in pages), f"link {src.stem}.png from a doc"
