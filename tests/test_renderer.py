"""Markup, code highlighting, SVG cleaning, and (with Chrome + KaTeX) typesetting pre-flight."""
from __future__ import annotations

import pytest

fitz = pytest.importorskip("pymupdf")

from surgical_pdf.renderer import (  # noqa: E402
    MarkupError, _lang, clean_style, clean_svg, code_block_html, find_chrome, highlight_line, markup_to_html,
    normalize_tex,
)

SIGN_BOX = [247, 188, 258, 204]


# ----------------------------------------------------------------------------- markup
def test_markup_inline_elements():
    h = markup_to_html("Hello **bold**, *it*, `code` and $x^2$.")
    assert "<b>bold</b>" in h and "<i>it</i>" in h and "<code>code</code>" in h
    assert 'class="math" data-tex="x^2"' in h


def test_markup_paragraphs_bullets_tables_display_math():
    h = markup_to_html("- one\n- two\n\nPara\n\n1. first")
    assert h.count('class="li"') == 3 and "<p>Para</p>" in h
    assert 'class="math display"' in markup_to_html("$$\\frac{a}{b}$$")
    t = markup_to_html("| a | b |\n|---|--:|\n| 1 | 2 |")
    assert "<table" in t and "text-align:right" in t


@pytest.mark.parametrize("bad", ["<script>x</script>", "<span onclick='x'>a</span>", "<iframe src='x'>",
                                 "<span style='background:url(x)'>a</span>", "<a href='x'>a</a>"])
def test_markup_rejects_unsafe_html(bad):
    with pytest.raises(MarkupError):
        markup_to_html(bad)


def test_markup_escapes_what_it_does_not_understand():
    assert "&lt;img src=x&gt;" in markup_to_html("<img src=x>")
    assert "a &lt; b" in markup_to_html("a < b")


def test_css_whitelist():
    assert clean_style("color: red; font-weight: 700") == "color: red; font-weight: 700"
    with pytest.raises(MarkupError):
        clean_style("behavior: url(x.htc)")


def test_code_listing_controls():
    h = code_block_html("python", "def f(x):\n    return x  # done")
    assert '<span class="kw">def</span>' in h and '<span class="cm"># done</span>' in h
    plain = code_block_html("python plain", "def f(x): pass")
    assert '<span class="kw">' not in plain
    assert "lang-matlab" in code_block_html("matlab", "y = A';  % transpose")


def test_highlighter_keeps_strings_and_transposes():
    m = _lang("matlab")
    out = highlight_line("x = A' * b;  % note", m)
    assert '<span class="cm">% note</span>' in out and "A'" in out
    py = highlight_line("s = '# not a comment'", _lang("python"))
    assert 'class="cm"' not in py


def test_svg_cleaning_and_point_units():
    s = clean_svg("<?xml version='1.0'?><svg xmlns='http://www.w3.org/2000/svg' width='214' height='78'>"
                  "<rect width='1' height='1'/></svg>")
    assert s.startswith("<svg") and "width='214pt'" in s and 'viewBox="0 0 214 78"' in s
    for bad in ("<svg><script>1</script></svg>", "<svg><image href='x.png'/></svg>",
                "<svg><rect onload='x()'/></svg>", "<svg><rect fill='url(http://x)'/></svg>", "<div/>"):
        with pytest.raises(MarkupError):
            clean_svg(bad)
    assert "url(#g)" in clean_svg("<svg><rect fill='url(#g)'/></svg>")


def test_normalize_tex():
    assert normalize_tex(" a \u2212 b \u2264 c ") == r"a - b \le  c"


# ----------------------------------------------------------------------------- Chrome + KaTeX
@pytest.mark.chrome
def test_preflight_catches_katex_errors(normal_pdf, katex_ok):
    from surgical_pdf.composer import check_spec
    res = check_spec(normal_pdf[0], {"version": 1, "patches": [
        {"id": "bad", "page": 1, "mode": "box_replace", "target_rect": SIGN_BOX, "content": r"$\frac{a$"}]},
        preflight=True)
    assert not res["ok"]
    assert res["preflight"]["katex_errors"] >= 1 or any("KaTeX" in p for p in res["problems"])


@pytest.mark.chrome
def test_preflight_catches_overflow(normal_pdf, katex_ok):
    from surgical_pdf.composer import check_spec
    res = check_spec(normal_pdf[0], {"version": 1, "patches": [
        {"id": "long", "page": 1, "mode": "box_replace", "target_rect": SIGN_BOX,
         "content": "a replacement that is far too long for an eleven point wide box"}]}, preflight=True)
    assert not res["ok"], res


@pytest.mark.chrome
def test_preflight_catches_raw_tex_leaks(normal_pdf, katex_ok):
    from surgical_pdf.composer import check_spec
    res = check_spec(normal_pdf[0], {"version": 1, "patches": [
        {"id": "leak", "page": 1, "mode": "slice_replace", "slice_y": [280, 360],
         "content": r"the step \alpha_k is chosen by \frac{r^T r}{p^T A p}"}]}, preflight=True)
    assert not res["ok"] and res["preflight"]["raw_leaks"] >= 1


@pytest.mark.chrome
def test_preflight_ok_for_clean_content(normal_pdf, katex_ok):
    from surgical_pdf.composer import check_spec
    res = check_spec(normal_pdf[0], {"version": 1, "patches": [
        {"id": "sign", "page": 1, "mode": "box_replace", "target_rect": SIGN_BOX, "content": "$-$"},
        {"id": "tall", "page": 1, "mode": "slice_replace", "slice_y": [280, 360],
         "content": r"$$\alpha_k = \frac{r_k^\top r_k}{p_k^\top A\, p_k}$$"}]}, preflight=True)
    assert res["ok"], res["problems"]
    assert res["preflight"]["katex_errors"] == 0 and res["preflight"]["raw_leaks"] == 0


@pytest.mark.chrome
def test_full_build_with_chrome(normal_pdf, katex_ok, tmp_path):
    """Formula box, code slice that grows, SVG figure: verified, with BEFORE/AFTER previews."""
    from surgical_pdf.composer import Options, apply_patches
    from surgical_pdf.geometry import analyze_page, open_pdf
    spec = {"version": 1, "patches": [
        {"id": "sign", "page": 1, "mode": "box_replace", "target_rect": SIGN_BOX, "content": "$-$"},
        {"id": "code", "page": 1, "mode": "slice_replace", "slice_y": [280, 360],
         "content": "```python\ndef jacobi(A, b, x, steps):\n    D = A.diagonal()\n    R = A - np.diag(D)\n"
                    "    for k in range(steps):\n        x = (b - R @ x) / D\n    return x\n```"},
        {"id": "fig", "page": 1, "mode": "figure_replace", "target_rect": [86, 456, 300, 534],
         "svg": "<svg xmlns='http://www.w3.org/2000/svg' width='214' height='78'><line x1='14' y1='64' "
                "x2='170' y2='16' stroke='#1a4dcc' stroke-width='1.5'/><text x='176' y='14' "
                "font-family='Liberation Sans, Arial, sans-serif' font-size='9'>+g</text></svg>"},
        {"id": "tall", "page": 2, "mode": "box_replace", "target_rect": [56, 226, 400, 260],
         "content": r"Note: the step $\alpha_k = \frac{r_k^\top r_k}{p_k^\top A p_k}$ minimises the energy norm."},
    ]}
    out = tmp_path / "fixed.pdf"
    rep = apply_patches(normal_pdf[0], spec, out, Options(previews_dir=tmp_path / "prev"), log=lambda *a: None)
    assert rep["result"] == "OK", rep["problems"]
    assert rep["preflight"]["katex_errors"] == 0 and rep["verification"]["pixel_clusters"] == 0
    assert len(rep["previews"]) == 6
    doc = open_pdf(out)
    text = doc[0].get_text()
    assert "D = A.diagonal()" in text and "+g" in text and "-g" not in text
    # the listing keeps its indentation: it starts where the original listing started
    geo = analyze_page(doc, 1)
    line = next(ln for ln in geo.lines if ln.text.startswith("def jacobi"))
    assert line.box.x0 == pytest.approx(72.0, abs=1.5)
    # the minus sits where the plus was (centred on the removed ink)
    minus = [g for g in geo.glyphs if g.c in "\u2212-" and 240 < g.origin[0] < 265 and 185 < g.origin[1] < 206]
    assert minus and abs((minus[0].ink.x0 + minus[0].ink.x1) / 2 - 253.9) < 1.5


@pytest.mark.chrome
def test_centred_box_with_chrome(normal_pdf, chrome_ok, tmp_path):
    from surgical_pdf.composer import Options, apply_patches
    from surgical_pdf.geometry import analyze_page, open_pdf
    spec = {"version": 1, "patches": [{"id": "c", "page": 3, "mode": "box_replace", "target_rect": [56, 56, 540, 76],
                                       "content": "Centred heading", "align": "center", "fill": "#FFFFFF"}]}
    out = tmp_path / "c.pdf"
    rep = apply_patches(normal_pdf[0], spec, out, Options(), log=lambda *a: None)
    assert rep["result"] == "OK", rep["problems"]
    geo = analyze_page(open_pdf(out), 3)
    ln = next(ln for ln in geo.lines if ln.text.startswith("Centred"))
    assert (ln.ink.x0 + ln.ink.x1) / 2 == pytest.approx(298.0, abs=0.8)


def test_find_chrome_honours_environment(monkeypatch, tmp_path):
    fake = tmp_path / "my-chrome"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    monkeypatch.setenv("CHROME_PATH", str(fake))
    assert find_chrome() == str(fake)
    monkeypatch.delenv("CHROME_PATH")
    monkeypatch.setenv("CHROME_BIN", str(fake))
    assert find_chrome() == str(fake)
