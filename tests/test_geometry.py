"""Geometry & typography profiler, safe cut lines, coordinate-grid guides."""
from __future__ import annotations

import pytest

fitz = pytest.importorskip("pymupdf")

from surgical_pdf.geometry import (  # noqa: E402
    analyze_page, box_partial_cuts, cut_collisions, font_class, glyph_report, inspect_document, open_pdf,
    page_json, parse_pages, parse_rect, profile, render_guide_png,
)

from conftest import FRAME, RULE  # noqa: E402


def test_framed_page_rules(normal_pdf):
    geo = analyze_page(open_pdf(normal_pdf[0]), 1)
    fr = geo.frame
    assert fr is not None and fr.style == "rules"
    assert list(fr.outer) == pytest.approx(list(FRAME), abs=0.01)
    assert list(fr.inner) == pytest.approx([FRAME[0] + RULE, FRAME[1] + RULE, FRAME[2] - RULE, FRAME[3] - RULE],
                                           abs=0.01)
    assert len(fr.rules) == 4
    # the page number below the frame is in the footer, never in the content area
    assert geo.footer is not None and geo.footer.y0 >= fr.outer.y1
    assert geo.content_area == fr.inner
    assert geo.bottom_limit() == pytest.approx(fr.inner.y1 - 4)


def test_landscape_single_rect_frame(landscape_pdf):
    geo = analyze_page(open_pdf(landscape_pdf[0]), 1)
    assert geo.landscape
    assert geo.frame is not None and geo.frame.style == "rect"
    assert geo.frame.inner.x0 == pytest.approx(30.5, abs=0.01)


def test_frameless_page_footer_and_column(frameless_pdf):
    geo = analyze_page(open_pdf(frameless_pdf[0]), 1)
    assert geo.frame is None
    assert geo.footer is not None and geo.footer.y0 > 700           # the page number band
    x0, x1 = geo.text_column()
    assert x0 == pytest.approx(72, abs=1) and x1 == pytest.approx(612 - 72, abs=1)   # symmetric margins
    assert geo.bottom_limit() < geo.footer.y0


def test_glyphs_have_font_and_ink_boxes(normal_pdf):
    geo = analyze_page(open_pdf(normal_pdf[0]), 1)
    plus = [g for g in geo.glyphs if g.c == "+"]
    assert len(plus) == 1
    g = plus[0]
    assert g.box.contains(g.ink) and g.ink.height < g.box.height
    assert g.size == pytest.approx(12)
    lines = [ln for ln in geo.lines if ln.text.startswith("def jacobi")]
    assert lines and font_class(lines[0].fonts[0]) == "mono"


def test_safe_gaps_and_cut_collisions(normal_pdf):
    geo = analyze_page(open_pdf(normal_pdf[0]), 1)
    # white space between the last prose line (baseline 170) and the equation (baseline 200)
    assert any(a <= 180 <= b for a, b in geo.gaps)
    assert cut_collisions(geo, 180) == []
    hits = cut_collisions(geo, 196)                 # through the equation
    assert hits and "r" in hits[0]
    # a cut restricted to an x-range that misses the text is fine
    assert cut_collisions(geo, 196, x0=400, x1=500) == []


def test_box_reports(normal_pdf):
    geo = analyze_page(open_pdf(normal_pdf[0]), 1)
    rep = glyph_report(geo, [247, 188, 258, 204])
    assert rep["text"].strip() == "+" and rep["partial_cuts"] == []
    assert rep["runs"] and rep["runs"][0]["size"] == 12.0
    assert box_partial_cuts(geo, [247, 188, 252, 204])           # cuts the '+' in half


def test_page_json_and_inspect(normal_pdf):
    path, _ = normal_pdf
    doc = open_pdf(path)
    d = page_json(analyze_page(doc, 1), doc[0], ["a * A p"])
    assert d["frame"]["style"] == "rules" and d["safe_cut_gaps"]
    assert d["search"][0]["rects"]
    res = inspect_document(path, "1-2", search=["Section"], rect=None)
    assert [p["page"] for p in res["pages"]] == [1, 2]
    assert res["profile"]["body_font"].lower().startswith("times")
    assert res["profile"]["line_pitch_pt"]["serif"]["median"] == pytest.approx(14.0)
    with_box = inspect_document(path, [1], rect=[247, 188, 258, 204])
    assert with_box["pages"][0]["box_report"]["text"].strip() == "+"


def test_profile_counts_classes(normal_pdf):
    p = profile(open_pdf(normal_pdf[0]))
    assert p["pages"] == 3 and set(p["font_classes"]) >= {"serif", "mono", "sans"}
    assert "rules" in next(iter(p["frames"]))


@pytest.mark.parametrize("sel, want", [("1", [1]), ("1,3", [1, 3]), ("2-", [2, 3]), ("all", [1, 2, 3]),
                                       (None, []), ([3, 1, 3], [1, 3]), (2, [2])])
def test_parse_pages(sel, want):
    assert parse_pages(sel, 3) == want


def test_parse_pages_and_rects_reject_garbage():
    with pytest.raises(ValueError):
        parse_pages("4", 3)
    with pytest.raises(ValueError):
        parse_rect("1,2,3")
    assert list(parse_rect("1, 2 3,4")) == [1, 2, 3, 4]


def test_guides(normal_pdf, tmp_path):
    path, _ = normal_pdf
    doc = open_pdf(path)
    geo = analyze_page(doc, 1)
    full = render_guide_png(doc, geo, tmp_path / "g.png", highlights=[{"label": "fix", "rects": [[247, 188, 258, 204]]}])
    crop = render_guide_png(doc, geo, tmp_path / "c.png", crop="180,180,330,240")
    a, b = fitz.Pixmap(str(full)), fitz.Pixmap(str(crop))
    assert a.width > 595 * 150 / 72 and a.height > 842 * 150 / 72        # page + rulers
    assert b.width > 150 * 300 / 72
    with pytest.raises(ValueError):
        render_guide_png(doc, geo, tmp_path / "x.png", crop=[700, 900, 800, 1000])


def test_open_pdf_rejects_non_pdf(tmp_path):
    f = tmp_path / "x.pdf"
    f.write_text("not a pdf")
    with pytest.raises((ValueError, RuntimeError)):
        open_pdf(f)
