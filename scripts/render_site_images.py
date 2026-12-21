#!/usr/bin/env python3
"""Render the images that belong to the site itself (run by hand; the results are committed).

    python scripts/render_site_images.py og        # site/og-preview.png, needs Pillow
    python scripts/render_site_images.py engines   # site/images/redaction-*.png, needs uv

``og`` composes the 1200 x 630 link-preview card from the real demo image
``docs/images/demo_figure_replace.png``.  ``engines`` redacts the same line of text with two PyMuPDF
releases and marks where the remaining words were before.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "site"
INK, MUTED, BEFORE, AFTER, DESK = "#15181c", "#4d5762", "#9b1c1c", "#0b7a3b", "#e9edf1"
ENGINES = {"original": "1.28.2", "pymupdf-1.28.2": "1.28.2", "pymupdf-2.3": "2.3"}

ENGINE_SCRIPT = """
import sys
import pymupdf
out, redact = sys.argv[1], sys.argv[2] != "original"
doc = pymupdf.open()
page = doc.new_page(width=430, height=34)
page.insert_text((12, 22), "Signed by Alice Moreau for Northwind Ltd in Lyon, 3 March.", fontname="tiro", fontsize=15)
kept = [page.search_for(w)[0].x0 for w in ("Signed", "for", "in Lyon", "3 March")]
if redact:
    for name in ("Alice Moreau", "Northwind Ltd"):
        page.add_redact_annot(page.search_for(name)[0], fill=False)
    page.apply_redactions()
for x in kept:
    page.draw_line((x, 4), (x, 30), color=(0.18, 0.44, 0.82), width=0.6)
page.get_pixmap(dpi=220, alpha=False).save(out)
"""


def font(size: int, bold: bool = False):
    from PIL import ImageFont

    style = "Liberation Sans:bold" if bold else "Liberation Sans"
    path = subprocess.run(["fc-match", "-f", "%{file}", style], capture_output=True, text=True, check=True).stdout
    return ImageFont.truetype(path, size)


def render_og(out: Path = SITE / "og-preview.png") -> Path:
    from PIL import Image, ImageDraw

    card = Image.new("RGB", (1200, 630), DESK)
    draw = ImageDraw.Draw(card)
    draw.rectangle((0, 0, 1200, 226), fill="#ffffff")
    draw.text((56, 38), "surgical-pdf", font=font(30, True), fill=MUTED)
    draw.text((54, 78), "Pixel-verified in-place PDF editing", font=font(60, True), fill=INK)
    draw.text((56, 160), "Python CLI + MCP server. Fix one thing, prove nothing else changed.", font=font(30), fill=MUTED)

    demo = Image.open(ROOT / "docs" / "images" / "demo_figure_replace.png").convert("RGB")
    size = (532, 336)
    for x, top, label, color in ((56, 107, "BEFORE", BEFORE), (612, 792, "AFTER", AFTER)):
        panel = demo.crop((162, top, 162 + 746, top + 471)).resize(size, Image.LANCZOS)
        y = 262
        card.paste(panel, (x, y))
        draw.rectangle((x - 1, y - 1, x + size[0], y + size[1]), outline="#aab4be")
        draw.rectangle((x, y, x + 122, y + 34), fill=color)
        draw.text((x + 61, y + 17), label, font=font(21, True), fill="#ffffff", anchor="mm")
    card.save(out, optimize=True)
    return out


def render_engines(out_dir: Path = SITE / "images") -> list[Path]:
    paths = []
    for name, version in ENGINES.items():
        path = out_dir / f"redaction-{name}.png"
        cmd = ["uv", "run", "-q", "--no-project", "--python", "3.12", "--with", f"pymupdf=={version}", "python", "-c", ENGINE_SCRIPT]
        subprocess.run([*cmd, str(path), name], check=True)
        paths.append(path)
    return paths


if __name__ == "__main__":
    what = sys.argv[1:]
    if not what or set(what) - {"og", "engines"}:
        sys.exit(__doc__)
    if "og" in what:
        print(render_og())
    if "engines" in what:
        print(*render_engines(), sep="\n")
