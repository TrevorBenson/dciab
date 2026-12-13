#!/usr/bin/env python3
"""Renders docs/diagrams/*.excalidraw to the PNG beside each, for the docs to show.

The .excalidraw file is the source: open it at https://excalidraw.com (or the VS Code
extension), edit, save it back, then run this. Each PNG records the sha256 of the source it was
rendered from, so tests/test_diagrams.py fails when a source changed without a new PNG.

  python3 hack/render_diagrams.py            render every diagram whose PNG is stale
  python3 hack/render_diagrams.py --all      render them all

Needs: Pillow (optional: smaller PNGs), npm (to fetch @excalidraw/utils at bundle.lock docsTools.excalidrawUtils into
.cache/excalidraw), Python's playwright package, and Chrome or Chromium (CHROME, else
google-chrome or chromium on PATH). Documentation tooling only: nothing in the archive uses it.
"""

import argparse
import base64
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIAGRAMS = ROOT / "docs" / "diagrams"
CACHE = ROOT / ".cache" / "excalidraw"
KEY = b"dciab:source-sha256"


def source_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def png_text(png: bytes) -> dict:
    """The tEXt chunks of a PNG, as {keyword: text}."""
    out, i = {}, 8
    while i < len(png):
        (n,) = struct.unpack(">I", png[i:i + 4])
        kind, data = png[i + 4:i + 8], png[i + 8:i + 8 + n]
        if kind == b"tEXt" and b"\0" in data:
            k, v = data.split(b"\0", 1)
            out[k.decode("latin-1")] = v.decode("latin-1")
        i += 12 + n
    return out


def with_text(png: bytes, key: bytes, value: str) -> bytes:
    """png with a tEXt chunk key=value right after IHDR."""
    data = key + b"\0" + value.encode("latin-1")
    chunk = struct.pack(">I", len(data)) + b"tEXt" + data + struct.pack(">I", zlib.crc32(b"tEXt" + data))
    (ihdr,) = struct.unpack(">I", png[8:12])
    end = 8 + 12 + ihdr
    return png[:end] + chunk + png[end:]


def small(png: bytes) -> bytes:
    """A 64-colour palette PNG: a diagram has few colours, and it's a quarter of the size.
    Without Pillow, the PNG as rendered."""
    try:
        import io
        from PIL import Image
    except ImportError:
        return png
    out = io.BytesIO()
    Image.open(io.BytesIO(png)).convert("RGB").quantize(colors=64, method=Image.Quantize.MEDIANCUT) \
        .save(out, "PNG", optimize=True)
    return out.getvalue()


def utils_js() -> Path:
    import yaml
    version = yaml.safe_load((ROOT / "bundle.lock").read_text())["docsTools"]["excalidrawUtils"]
    js = CACHE / version / "node_modules" / "@excalidraw" / "utils" / "dist" / "excalidraw-utils.min.js"
    if not js.is_file():
        (CACHE / version).mkdir(parents=True, exist_ok=True)
        subprocess.run(["npm", "install", "--silent", "--no-save", "--ignore-scripts", "--prefix", str(CACHE / version),
                        f"@excalidraw/utils@{version}"], check=True)
    return js


def chrome() -> str:
    for c in (os.environ.get("CHROME"), shutil.which("google-chrome"), shutil.which("chromium"),
              shutil.which("chromium-browser")):
        if c:
            return c
    sys.exit("render_diagrams: no Chrome or Chromium: set CHROME")


def render(sources, scale: int = 2) -> None:
    from playwright.sync_api import sync_playwright
    js = utils_js().read_text()
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chrome(), args=["--no-sandbox"])
        page = browser.new_page()
        page.set_content("<html><body></body></html>")
        page.add_script_tag(content=js)
        for src in sources:
            raw = src.read_bytes()   # one snapshot: the scene and its hash come from the same bytes
            scene = json.loads(raw)
            data = page.evaluate("""async ([scene, scale]) => {
              const blob = await ExcalidrawUtils.exportToBlob({
                elements: scene.elements, files: scene.files || {}, mimeType: "image/png",
                appState: {...(scene.appState || {}), exportBackground: true, viewBackgroundColor: "#ffffff"},
                getDimensions: (w, h) => ({width: w * scale, height: h * scale, scale})});
              const buf = new Uint8Array(await blob.arrayBuffer());
              let s = ""; for (const c of buf) s += String.fromCharCode(c); return btoa(s);
            }""", [scene, scale])
            png = with_text(small(base64.b64decode(data)), KEY, hashlib.sha256(raw).hexdigest())
            out = src.with_suffix(".png")
            tmp = out.with_name(f".{out.name}.tmp")
            try:
                tmp.write_bytes(png)
                os.replace(tmp, out)   # never a half-written PNG that looks current
            finally:
                tmp.unlink(missing_ok=True)
            print(f"rendered {src.with_suffix('.png').relative_to(ROOT)}")
        browser.close()


def stale(src: Path) -> bool:
    png = src.with_suffix(".png")
    return not png.is_file() or png_text(png.read_bytes()).get(KEY.decode()) != source_sha(src)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--all", action="store_true", help="render every diagram, not only the stale ones")
    args = ap.parse_args()
    sources = sorted(DIAGRAMS.glob("*.excalidraw"))
    todo = sources if args.all else [s for s in sources if stale(s)]
    if todo:
        render(todo)
    else:
        print("every diagram's PNG is current")
    return 0


if __name__ == "__main__":
    sys.exit(main())
