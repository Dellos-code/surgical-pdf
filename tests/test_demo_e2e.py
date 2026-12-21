"""The shipped demo, end to end: generate -> validate -> apply -> verify (needs Chrome + KaTeX)."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

fitz = pytest.importorskip("pymupdf")

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.chrome


@pytest.fixture(scope="module")
def demo(tmp_path_factory, katex_ok):
    spec = importlib.util.spec_from_file_location("generate_demo", ROOT / "examples" / "generate_demo.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    d = tmp_path_factory.mktemp("demo")
    src = mod.build(d / "demo.pdf")
    from surgical_pdf.composer import Options, apply_patches
    rep = apply_patches(src, ROOT / "examples" / "demo_patches.json", d / "fixed.pdf", Options(),
                        log=lambda *a: None)
    return src, d / "fixed.pdf", rep


def test_demo_is_verified(demo):
    src, out, rep = demo
    assert rep["result"] == "OK", rep["problems"]
    v = rep["verification"]
    assert v["kept_missing"] == v["unexpected"] == v["pixel_clusters"] == 0 and v["kept_glyphs_checked"] > 3000
    from surgical_pdf.verifier import verify_documents
    assert verify_documents(src, out).ok


def _glyphs(pdf, pno, y0, y1):
    from surgical_pdf.geometry import analyze_page, open_pdf
    geo = analyze_page(open_pdf(pdf), pno)
    return [g for g in geo.glyphs if not g.space and y0 <= g.center[1] <= y1]


def test_formula_keeps_size_and_baseline(demo):
    """Regression: KaTeX's zero-width glyphs must not decide the font size, and a box that holds
    only display math aligns on the formula's own baseline."""
    src, out, _ = demo
    before, after = _glyphs(src, 1, 360, 398), _glyphs(out, 1, 360, 398)
    def ops(gs):                      # full-size operators (the "+" of the subscript k+1 is smaller)
        return "".join(g.c for g in gs if g.c in "+-\u2212" and g.size > 10)

    assert ops(before) == "+" and ops(after) in ("\u2212", "-")

    def r_glyph(gs):
        return min((g for g in gs if g.c == "r"), key=lambda g: g.origin[0])

    rb, ra = r_glyph(before), r_glyph(after)
    assert ra.size == pytest.approx(rb.size, abs=0.05)
    assert ra.origin[1] == pytest.approx(rb.origin[1], abs=0.8)          # Chrome snaps layout to 1 px = 0.75 pt
    assert ra.origin[0] == pytest.approx(rb.origin[0], abs=1.0)


def test_listing_keeps_its_indentation_and_grows(demo):
    """The strip starts where the whole listing starts, so the patch code's own indentation is
    reproduced exactly; the extra line pushes the rest of the page down by one line pitch."""
    src, out, _ = demo

    def starts(pdf):
        by_line: dict = {}
        for g in _glyphs(pdf, 2, 150, 800):
            by_line.setdefault(round(g.origin[1], 1), []).append(g)
        return {"".join(g.c for g in sorted(gs, key=lambda g: g.origin[0])): min(g.origin[0] for g in gs)
                for gs in by_line.values()}

    before, after = starts(src), starts(out)
    col = before["importnumpyasnp"]                      # column 0 of the listing
    char = (before["x=x0.copy()"] - col) / 4             # 4-space indent
    z_line = next(k for k in after if k.startswith("z=M_inv(r)#refresh"))
    assert after[z_line] == pytest.approx(col + 8 * char, abs=0.3)
    assert after["returnx,k+1"] == pytest.approx(before["returnx,k+1"], abs=0.3)
    key = next(k for k in before if k.startswith("Eachiterationcosts"))
    moved = [v for k, v in after.items() if k.startswith("Eachiterationcosts")]
    assert moved and moved[0] == pytest.approx(before[key], abs=0.3)
    ys_before = {round(g.origin[1], 1) for g in _glyphs(src, 2, 440, 460) if g.c == "E"}
    ys_after = {round(g.origin[1], 1) for g in _glyphs(out, 2, 440, 480) if g.c == "E"}
    assert min(ys_after) - min(ys_before) == pytest.approx(12.5, abs=0.6)


def test_figure_label_and_patch_file(demo):
    src, out, _ = demo
    text = fitz.open(str(out))[2].get_text()
    assert "\u2212\u2207f" in text and "+\u2207f" not in text
    spec = json.loads((ROOT / "examples" / "demo_patches.json").read_text(encoding="utf-8"))
    assert {p["mode"] for p in spec["patches"]} == {"box_replace", "slice_replace", "figure_replace"}
