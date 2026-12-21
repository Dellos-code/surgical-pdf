"""Synthetic fixture PDFs, generated on the fly with PyMuPDF (no external files needed).

* ``normal``      A4 portrait, 3 pages, a frame of four filled rules (word-processor style), page
                  numbers below the frame, prose + a monospace listing + a shaded box + a drawing.
* ``landscape``   A4 landscape, 1 page, a frame drawn as one stroked rectangle.
* ``frameless``   US Letter, 2 pages, no frame, centred page numbers in a footer.
* ``fakebold``    A4, fake-bold symbols drawn as stroked text (``2 Tr`` + ``w``) between plain text.
* ``dense``       A4 framed page filled to the bottom (growth forces a continuation page).

All geometry below is exported in ``LAYOUT`` so tests can name exact lines and gaps.
"""
from __future__ import annotations

import os
import shutil
import types
from pathlib import Path

import pytest

fitz = pytest.importorskip("pymupdf")

A4 = (595.28, 841.89)
LETTER = (612.0, 792.0)
FRAME = (24.0, 24.0, 571.28, 817.89)    # outer edges of the rules
RULE = 0.75
BODY_PT, PITCH = 11.0, 14.0

PROSE = [
    "Iterative solvers approximate the solution of a linear system step by step.",
    "Each step improves the current estimate using only matrix-vector products.",
    "For a symmetric positive definite matrix the conjugate gradient method is",
    "the standard choice; preconditioning makes it converge in far fewer steps.",
    "The residual measures how far the current estimate is from satisfying it.",
    "A good stopping rule compares the residual norm with the right-hand side.",
]
CODE = [
    "def jacobi(A, b, x, steps):",
    "    for k in range(steps):",
    "        x = (b - R @ x) / D",
    "    return x",
]


def _rule(page, r):
    page.draw_rect(fitz.Rect(r), color=None, fill=(0, 0, 0), width=0)


def _lines(page, x, y, lines, font="tiro", size=BODY_PT, pitch=PITCH, color=(0, 0, 0)):
    """Insert `lines` with baselines y, y+pitch, ...; return the baselines."""
    out = []
    for i, t in enumerate(lines):
        page.insert_text((x, y + i * pitch), t, fontname=font, fontsize=size, color=color)
        out.append(y + i * pitch)
    return out


def make_normal(path: Path) -> dict:
    doc = fitz.open()
    lay = {"pages": []}
    for k in range(3):
        page = doc.new_page(width=A4[0], height=A4[1])
        x0, y0, x1, y1 = FRAME
        _rule(page, (x0, y0, x1, y0 + RULE))                 # top
        _rule(page, (x0, y1 - RULE, x1, y1))                 # bottom
        _rule(page, (x0, y0, x0 + RULE, y1))                 # left
        _rule(page, (x1 - RULE, y0, x1, y1))                 # right
        info = {}
        info["heading"] = _lines(page, 60, 70, [f"Section {k + 1}. Iterative methods"], font="hebo", size=14)
        info["prose"] = _lines(page, 60, 100, PROSE)
        # equation-like line with a deliberate sign error target ("r_new = r - a A p" -> "+")
        info["equation"] = _lines(page, 200, 200, ["r_new = r + a * A p"], font="tiro", size=12)
        # shaded box with a note
        page.draw_rect(fitz.Rect(56, 222, 540, 262), color=None, fill=(1.0, 0.949, 0.8), width=0)
        info["note"] = _lines(page, 60, 238, ["Note: the step length a minimises the energy norm",
                                              "of the error along the search direction p."])
        info["code"] = _lines(page, 72, 300, CODE, font="cour", size=10, pitch=12)
        info["more_prose"] = _lines(page, 60, 380, PROSE[::-1])
        # a small vector figure: an arrow with a label
        page.draw_line((100, 520), (260, 470), color=(0.1, 0.3, 0.8), width=1.5)
        page.draw_rect(fitz.Rect(90, 460, 280, 530), color=(0.3, 0.3, 0.3), width=0.5)
        info["fig_label"] = _lines(page, 265, 468, ["-g"], font="helv", size=9)
        info["tail"] = _lines(page, 60, 580, PROSE[:4])
        page.insert_text((290, 832), str(k + 1), fontname="tiro", fontsize=10)   # page number below frame
        lay["pages"].append(info)
    doc.set_toc([[1, "Section 1", 1], [1, "Section 2", 2], [1, "Section 3", 3]])
    doc.set_metadata({"title": "Synthetic fixture", "author": "tests"})
    doc.save(str(path))
    return lay


def make_landscape(path: Path) -> dict:
    doc = fitz.open()
    W, H = A4[1], A4[0]
    page = doc.new_page(width=W, height=H)
    page.draw_rect(fitz.Rect(30, 30, W - 30, H - 30), color=(0, 0, 0), width=1.0)   # one stroked rect
    info = {"prose": _lines(page, 60, 80, PROSE * 2), "tail": _lines(page, 60, 300, PROSE[:3])}
    page.insert_text((W / 2 - 3, H - 14), "1", fontname="tiro", fontsize=10)
    doc.save(str(path))
    return {"pages": [info], "size": (W, H)}


def make_frameless(path: Path) -> dict:
    doc = fitz.open()
    lay = {"pages": []}
    for k in range(2):
        page = doc.new_page(width=LETTER[0], height=LETTER[1])
        info = {"prose": _lines(page, 72, 90, PROSE), "code": _lines(page, 84, 200, CODE, font="cour", size=10, pitch=12),
                "tail": _lines(page, 72, 280, PROSE * 3)}
        page.insert_text((303, 760), str(k + 1), fontname="tiro", fontsize=10)
        lay["pages"].append(info)
    doc.save(str(path))
    return lay


def make_fakebold(path: Path) -> dict:
    doc = fitz.open()
    page = doc.new_page(width=A4[0], height=A4[1])
    # plain text with fake-bold (stroked) symbols in between: 2 Tr + line width size/35 ...
    page.insert_text((72, 100), "Plain text before the bold symbols.", fontname="tiro", fontsize=11)
    page.insert_text((72, 130), "SUM", fontname="tiro", fontsize=10.56, render_mode=2, border_width=1 / 35)
    page.insert_text((120, 130), "x + y", fontname="tiro", fontsize=10.56)
    page.insert_text((180, 130), "NORM", fontname="tiro", fontsize=10.56, render_mode=2, border_width=1 / 35)
    page.insert_text((72, 160), "BOLD 14", fontname="tiro", fontsize=14, render_mode=2, border_width=0.05)
    page.insert_text((72, 200), "A word to remove sits here.", fontname="tiro", fontsize=11)
    doc.save(str(path))
    return {"remove_rect": (125.0, 190.0, 155.5, 203.0)}       # the glyphs of "word"


def make_dense(path: Path) -> dict:
    doc = fitz.open()
    page = doc.new_page(width=A4[0], height=A4[1])
    x0, y0, x1, y1 = FRAME
    for r in ((x0, y0, x1, y0 + RULE), (x0, y1 - RULE, x1, y1), (x0, y0, x0 + RULE, y1), (x1 - RULE, y0, x1, y1)):
        _rule(page, r)
    lines = (PROSE * 9)[:52]
    base = _lines(page, 60, 60, lines)
    page.insert_text((290, 832), "7", fontname="tiro", fontsize=10)
    doc.save(str(path))
    return {"baselines": base}


@pytest.fixture(scope="session")
def pdfdir(tmp_path_factory) -> Path:
    return tmp_path_factory.mktemp("fixtures")


@pytest.fixture(scope="session")
def normal_pdf(pdfdir):
    p = pdfdir / "normal.pdf"
    return p, make_normal(p)


@pytest.fixture(scope="session")
def landscape_pdf(pdfdir):
    p = pdfdir / "landscape.pdf"
    return p, make_landscape(p)


@pytest.fixture(scope="session")
def frameless_pdf(pdfdir):
    p = pdfdir / "frameless.pdf"
    return p, make_frameless(p)


@pytest.fixture(scope="session")
def fakebold_pdf(pdfdir):
    p = pdfdir / "fakebold.pdf"
    return p, make_fakebold(p)


@pytest.fixture(scope="session")
def dense_pdf(pdfdir):
    p = pdfdir / "dense.pdf"
    return p, make_dense(p)


# ----------------------------------------------------------------------------- fake fragments
def fake_fragment_doc(sizes):
    """A fragment PDF with one black-bar 'fragment' per (width, height): stands in for Chrome."""
    doc = fitz.open()
    for w, h in sizes:
        doc.new_page(width=w + 4, height=h).draw_rect(fitz.Rect(5, 2, min(w, 300), h - 3), color=None, fill=(0, 0, 0))
    return doc


def fake_frag(pid, page_index, width, h, bl0=10.0, bl1=None, kind="slice"):
    from surgical_pdf.renderer import FragResult
    spec = types.SimpleNamespace(pid=pid, kind=kind, width=width, style="body_prose")
    return FragResult(spec=spec, w=width, h=h, bl0=bl0, bl1=bl1 if bl1 is not None else h - 5, k=1.0,
                      formula_scale=1.0, overflow_x=0, overflow_l=0, comment_clash=0, fs=10.0,
                      page_index=page_index, ink=fitz.Rect(5, 2, min(width, 300), h - 3), rows=[(2, h - 3)])


@pytest.fixture
def fake():
    return types.SimpleNamespace(doc=fake_fragment_doc, frag=fake_frag)


# ----------------------------------------------------------------------------- Chrome / KaTeX availability
def _chrome():
    from surgical_pdf.renderer import find_chrome
    return find_chrome()


def _katex():
    from surgical_pdf.renderer import find_katex
    return find_katex()


HAVE_CHROME = _chrome() is not None
HAVE_KATEX = _katex() is not None
needs_chrome = pytest.mark.skipif(not HAVE_CHROME, reason="headless Chrome/Chromium not found")
needs_katex = pytest.mark.skipif(not (HAVE_CHROME and HAVE_KATEX),
                                 reason="Chrome and KaTeX needed (run: surgical-pdf fetch-katex)")


def pytest_configure(config):
    config.addinivalue_line("markers", "chrome: needs headless Chrome")


@pytest.fixture(scope="session")
def chrome_ok():
    if not HAVE_CHROME:
        pytest.skip("headless Chrome/Chromium not found")
    return True


@pytest.fixture(scope="session")
def katex_ok(chrome_ok):
    if not HAVE_KATEX:
        if os.environ.get("CI") and shutil.which("surgical-pdf"):
            pytest.fail("KaTeX missing in CI: run `surgical-pdf fetch-katex` first")
        pytest.skip("KaTeX not installed (run: surgical-pdf fetch-katex)")
    return True


# ----------------------------------------------------------------------------- compose without Chrome
def compose_with_fakes(pdf, patches, frags=(), *, out_path, opts=None, damage=None, defaults=None):
    """Run validate -> compose -> assemble -> save -> verify with fake fragments.

    `frags` is a list of (patch id, width, height, kind[, bl0]) -- one fake fragment per patch that
    has content.  Returns a namespace with the verification result and the pieces."""
    from surgical_pdf.composer import Composer, Options, assemble, background_fill, validate_geometry
    from surgical_pdf.geometry import analyze_page, open_pdf
    from surgical_pdf.schema import validate_spec_data
    from surgical_pdf.verifier import verify_records

    rep = validate_spec_data({"version": 1, "patches": patches, **({"defaults": defaults} if defaults else {})})
    assert rep.ok, rep.problems
    spec = rep.spec
    src = open_pdf(pdf)
    geos = {p: analyze_page(src, p) for p in spec.by_page()}
    geom = validate_geometry(spec, src, geos)
    results = {}
    for i, f in enumerate(frags):
        pid, w, h, kind = f[:4]
        results[pid] = fake_frag(pid, i, w, h, bl0=f[4] if len(f) > 4 else 10.0, kind=kind)
    fdoc = fake_fragment_doc([(f[1], f[2]) for f in frags])
    fills = {p.id: p.fill or background_fill(src, geos[p.page], fitz.Rect(p.target_rect))
             for p in spec.patches if p.kind == "box"}
    opts = opts or Options()
    comp = Composer(src, fdoc, edit_marker=opts.edit_marker, continuation_label=opts.continuation_label)
    records = {pno: comp.compose(geos[pno], pl, results, fills, allow_shrink=opts.allow_shrink)
               for pno, pl in spec.by_page().items()}
    out, page_map, placements = assemble(Path(pdf), comp, records, opts)
    out.save(str(out_path), garbage=3, deflate=True)
    out.close()
    out = open_pdf(out_path)
    if damage:
        damage(out)
        out.save(str(out_path) + ".damaged.pdf")
        out = open_pdf(str(out_path) + ".damaged.pdf")
    v = verify_records(src, out, list(records.values()), page_map, gutter_placements=placements,
                       forbidden=spec.forbidden_regexes())
    return types.SimpleNamespace(v=v, out=out, src=src, records=records, page_map=page_map,
                                 placements=placements, spec=spec, geos=geos, geom=geom)


@pytest.fixture
def build(tmp_path):
    counter = iter(range(10_000))

    def run(pdf, patches, frags=(), **kw):
        kw.setdefault("out_path", tmp_path / f"out{next(counter)}.pdf")
        return compose_with_fakes(pdf, patches, frags, **kw)
    return run
