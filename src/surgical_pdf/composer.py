"""The surgical composer: applies a PatchSpec to a PDF.

Every page of the source is reused verbatim.  Only the regions the patches name are replaced:

``box_replace``
    the glyphs whose centres lie inside ``target_rect`` are removed (per-glyph micro-redaction:
    neighbours are never touched), the rectangle is painted with its own background colour, and
    the replacement is set inside it, baseline-aligned with the removed text (shrunk to at least
    0.88x when it would not fit).  Nothing else on the page moves.
``slice_replace``
    the page is cut at two whitespace lines ``y0 < y1``; the band between them is replaced by a
    strip typeset at the column width; what follows moves up or down.  A page that grows too long
    is shrunk gently (>= 0.94x) or continued on an extra page.
``figure_replace``
    like either of the above (``target_rect`` or ``slice_y``) with an inline SVG figure; a figure
    that reaches through the page frame to blank old artwork gets the crossed frame rules back.

Page frames (a border around the text area) and footers stay fixed: only the content inside the
frame moves.  The result is checked by :mod:`surgical_pdf.verifier` before it is reported OK.
"""
from __future__ import annotations

import collections
import datetime as _dt
import math
import os
import re
import shutil
import statistics
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from collections.abc import Iterable, Sequence

import pymupdf as fitz

from . import __version__
from .geometry import (PageGeo, analyze_page, box_partial_cuts, cut_collisions, font_class, glyphs_inside,
                       hex_color, open_pdf, rect_list, rgb)
from .renderer import (Chrome, FragRender, FragResult, FragSpec,
                       MarkupError, RenderError, clean_style, clean_svg, find_katex, markup_to_html, needs_katex,
                       render_fragments)
from .schema import Patch, PatchSpec, SpecError, load_spec, load_spec_data, validate_spec_data
from .verifier import (MANIFEST_SUFFIX, Layer, PageRecord, VerifyResult, sha256_file, verify_records)

MIN_PAGE_SHRINK = 0.94          # a spliced page is shrunk at most this much before it continues
CUT_TOL = 0.25                  # pt: a cut line may not enter any ink box deeper than this
MARKER_HEX, MARKER_OPACITY, MARKER_W, MARKER_GAP = "#0D9488", 0.55, 1.5, 3.0
PREVIEW_DPI = 180
MM = 72.0 / 25.4


class ApplyError(RuntimeError):
    """The patches could not be applied (nothing was written)."""


# ============================================================================ content-stream repairs
_CS_TOKEN = re.compile(
    rb"\((?:[^()\\]|\\.)*\)"                       # literal string (MuPDF escapes inner parentheses)
    rb"|<[0-9A-Fa-f\s]*>"                           # hex string
    rb"|(?P<q>(?<![^\s\]>)])[qQ](?![^\s\[<(/]))"
    rb"|/[^\s/<>\[\]()]+\s+(?P<size>[-\d.]+)\s+Tf\b"
    rb"|(?<![\d.])(?P<tr>[0-7])\s+Tr\b(?P<w>\s+[\d.]+\s+w\b)?"
    rb"|(?<![\w.])(?P<lw>\d*\.?\d+)\s+w\b"
    rb"|(?P<show>\bT[Jj]\b|(?<=[\s)\]])'|(?<=[\s)\]])\")", re.S)
STROKED_MODES = (b"1", b"2", b"5", b"6")


@dataclass
class StrokeWidths:
    """Line widths of stroked ("fake bold") text in a source content stream."""

    by_size: dict = field(default_factory=dict)    # font size -> line width
    ratio: float | None = None                     # width / size, when constant

    def width_for(self, size: float) -> float:
        if not self.by_size and self.ratio is None:
            return size / 35.0          # the common word-processor convention for fake bold
        best = self.by_size.get(round(size, 3))
        if best is not None:
            return best
        if self.ratio is not None:
            return size * self.ratio
        return size / 35.0


def stroke_widths_of(data: bytes) -> StrokeWidths:
    """Collect the effective line width of every stroked text run (render modes 1, 2, 5, 6)."""
    size, width, mode = 0.0, 1.0, b"0"
    stack: list = []
    seen: dict[float, collections.Counter] = collections.defaultdict(collections.Counter)
    for m in _CS_TOKEN.finditer(data):
        if m.group("q") == b"q":
            stack.append((size, width, mode))
        elif m.group("q") == b"Q":
            if stack:
                size, width, mode = stack.pop()
        elif m.group("size"):
            size = abs(float(m.group("size")))
        elif m.group("tr"):
            mode = m.group("tr")
            if m.group("w"):
                width = float(m.group("w").split()[0])
        elif m.group("lw"):
            width = float(m.group("lw"))
        elif m.group("show") and mode in STROKED_MODES and size > 0:
            seen[round(size, 3)][round(width, 5)] += 1
    by_size = {s: c.most_common(1)[0][0] for s, c in seen.items()}
    ratios = {round(w / s, 4) for s, w in by_size.items() if s > 0}
    return StrokeWidths(by_size=by_size, ratio=ratios.pop() if len(ratios) == 1 else None)


def stroke_widths_restored(data: bytes, widths: StrokeWidths | None = None) -> bytes:
    """Give every stroked text run its line width back.

    Some MuPDF versions keep the text render mode but drop the ``w`` that goes with a text object
    when they rewrite a redacted stream, so fake-bold glyphs (``2 Tr`` + a thin stroke) would be
    stroked 1 pt wide.  The graphics state is followed (``q``/``Q``, ``w``): a width is inserted only
    where the effective width differs from the original stream's width for that font size, or --
    when the original is unknown -- where no width was ever set (then the size/35 convention)."""
    if b" Tr" not in data:
        return data
    widths = widths or StrokeWidths()
    known = bool(widths.by_size) or widths.ratio is not None
    size, width = 0.0, None                       # width None: never set in this graphics state
    stack: list = []
    out: list = []
    pos = 0
    for m in _CS_TOKEN.finditer(data):
        if m.group("q") == b"q":
            stack.append((size, width))
        elif m.group("q") == b"Q":
            if stack:
                size, width = stack.pop()
        elif m.group("size"):
            size = abs(float(m.group("size")))
        elif m.group("lw"):
            width = float(m.group("lw"))
        elif m.group("tr") is not None:
            if m.group("w"):
                width = float(m.group("w").split()[0])
                continue
            if m.group("tr") not in STROKED_MODES or size <= 0:
                continue
            if not known and width is not None:
                continue
            target = widths.width_for(size)
            if width is not None and abs(width - target) < 1e-4:
                continue
            out += [data[pos:m.end()], b" %.5f w" % target]
            pos = m.end()
            width = target
    if not out:
        return data
    out.append(data[pos:])
    return b"".join(out)


def restore_stroke_widths(page, widths: StrokeWidths | None = None) -> None:
    data = page.read_contents()
    new = stroke_widths_restored(data, widths)
    if new != data:
        doc = page.parent
        xref = page.get_contents()[0]
        doc.update_stream(xref, new)
        page.set_contents(xref)


_ENGINE_OK: bool | None = None


def redaction_keeps_advances() -> bool:
    """Self-check of the installed MuPDF: removing one glyph from the middle of a ``Tj`` run must
    leave every following glyph where it was.

    MuPDF 1.28.5 and later (bundled with PyMuPDF 2.x) drop the removed glyph's advance, so the rest
    of the line slides left.  Micro-redaction is only safe on an engine that passes this check."""
    global _ENGINE_OK
    if _ENGINE_OK is not None:
        return _ENGINE_OK
    doc = fitz.open()
    page = doc.new_page(width=200, height=60)
    font = doc.get_new_xref()
    doc.update_object(font, "<< /Type /Font /Subtype /Type1 /BaseFont /Times-Roman >>")
    doc.xref_set_key(page.xref, "Resources", f"<< /Font << /F1 {font} 0 R >> >>")
    cs = doc.get_new_xref()
    doc.update_object(cs, "<<>>")
    doc.update_stream(cs, b"BT /F1 12 Tf 20 30 Td (ab+cd) Tj ET")
    page.set_contents(cs)
    doc = fitz.open("pdf", doc.tobytes())
    page = doc[0]

    def chars():
        return [(c["c"], c["origin"][0], fitz.Rect(c["bbox"]))
                for b in page.get_text("rawdict")["blocks"] for ln in b["lines"]
                for sp in ln["spans"] for c in sp["chars"]]

    before = chars()
    plus = next(r for c, _, r in before if c == "+")
    _redact_points(page, [((plus.x0 + plus.x1) / 2, (plus.y0 + plus.y1) / 2)])
    after = [(c, round(x, 2)) for c, x, _ in chars() if c.strip()]
    _ENGINE_OK = after == [(c, round(x, 2)) for c, x, _ in before if c.strip() and c != "+"]
    return _ENGINE_OK


def _redact_points(page, points) -> None:
    mu = fitz.mupdf
    ppage = page._pdf_page()
    for x, y in points:
        annot = mu.pdf_create_annot(ppage, mu.PDF_ANNOT_REDACT)
        mu.pdf_set_annot_rect(annot, mu.FzRect(x - 0.05, y - 0.05, x + 0.05, y + 0.05))
    opts = mu.PdfRedactOptions()
    opts.black_boxes = 0
    opts.text = fitz.PDF_REDACT_TEXT_REMOVE
    opts.image_method = fitz.PDF_REDACT_IMAGE_NONE
    opts.line_art = fitz.PDF_REDACT_LINE_ART_NONE
    if not mu.pdf_redact_page(ppage.doc(), ppage, opts):
        raise ApplyError("MuPDF could not apply the redactions")


ENGINE_MESSAGE = (
    "the installed MuPDF (PyMuPDF {v}) shifts the text that follows a removed glyph; "
    "install a version that keeps glyph advances: pip install 'pymupdf>=1.24,<2.0'"
)


def remove_glyphs(page, glyphs: Iterable, widths: StrokeWidths | None = None) -> int:
    """Remove exactly these glyphs: one micro-redaction at each glyph's font-box centre.

    Redaction annotations are created and applied through MuPDF directly (PyMuPDF's helpers rescan
    every annotation on each call: quadratic, minutes on a page whose text outside a band is removed
    glyph by glyph).  Images and vector graphics are never touched."""
    if page.rotation:
        raise ApplyError("remove_glyphs needs an unrotated page")
    points = [g.center for g in glyphs]
    if not points:
        return 0
    if not redaction_keeps_advances():
        raise ApplyError(ENGINE_MESSAGE.format(v=fitz.VersionBind))
    _redact_points(page, points)
    restore_stroke_widths(page, widths)
    return len(points)


def background_fill(src, geo: PageGeo, rect) -> str:
    """The colour under a box: a vector fill that covers it, else the dominant light colour of the
    rendered original inside it (pure white when it is close to white)."""
    r = fitz.Rect(rect)
    for d in reversed(geo.drawings):
        if d.fill and d.kind in ("highlight", "path", "white") and not d.stroke:
            q = d.rect & r
            if not q.is_empty and q.width * q.height >= 0.6 * r.width * r.height:
                return d.fill
    pix = src[geo.pno - 1].get_pixmap(clip=r, dpi=144, alpha=False, colorspace=fitz.csRGB)
    cnt = collections.Counter()
    data, n = pix.samples, pix.n
    for k in range(0, len(data) - n + 1, n):
        rr, gg, bb = data[k], data[k + 1], data[k + 2]
        if 0.2126 * rr + 0.7152 * gg + 0.0722 * bb < 170:
            continue
        cnt[(rr, gg, bb)] += 1
    if not cnt:
        return "#FFFFFF"
    (rr, gg, bb), c = cnt.most_common(1)[0]
    if c < 0.25 * sum(cnt.values()) or min(rr, gg, bb) >= 244:
        return "#FFFFFF"
    return f"#{rr:02X}{gg:02X}{bb:02X}"


# ============================================================================ geometry validation
def piece_region(geo: PageGeo) -> tuple[float, float, float, float]:
    """(x0, x1, y_top, y_bottom) of the area whose content may move."""
    W, H = geo.rect.width, geo.rect.height
    if geo.frame:
        i = geo.frame.inner
        return i.x0, i.x1, i.y0, i.y1
    return 0.0, W, 0.0, (geo.footer.y0 if geo.footer is not None else H)


@dataclass
class GeometryReport:
    problems: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    removed: dict = field(default_factory=dict)       # patch id -> glyphs removed


def validate_geometry(spec: PatchSpec, doc, geos: dict[int, PageGeo]) -> GeometryReport:
    v = GeometryReport()
    for p in spec.patches:
        if p.page > doc.page_count:
            v.problems.append(f"{p.id}: page {p.page} does not exist (the PDF has {doc.page_count} pages)")
    for pno, plist in spec.by_page().items():
        geo = geos.get(pno)
        if geo is None:
            continue
        if geo.rotation:
            v.problems.append(f"page {pno}: has /Rotate {geo.rotation}; patching rotated pages is not supported")
            continue
        page_rect = geo.rect
        px0, px1, rtop, rbot = piece_region(geo)
        boxes = [p for p in plist if p.kind == "box"]
        slices = [p for p in plist if p.kind == "slice"]
        for p in boxes:
            r = fitz.Rect(p.target_rect)
            if not page_rect.contains(r):
                v.problems.append(f"{p.id}: target_rect {rect_list(r)} leaves the page {rect_list(page_rect)}")
                continue
            if geo.frame:
                inner, outer = geo.frame.inner, geo.frame.outer
                for q in [r] + [fitz.Rect(x) for x in p.erase_extra]:
                    inside = (q.x0 >= inner.x0 - 0.05 and q.y0 >= inner.y0 - 0.05 and q.x1 <= inner.x1 + 0.05
                              and q.y1 <= inner.y1 + 0.05)
                    if inside or not q.intersects(outer):
                        continue
                    if q is r and p.mode == "figure_replace":
                        continue          # figures may reach through the frame; the rules are put back
                    v.problems.append(
                        f"{p.id}: rect {rect_list(q)} reaches into the page frame -- keep boxes inside x "
                        f"{inner.x0:.2f}..{inner.x1:.2f}, y {inner.y0:.2f}..{inner.y1:.2f} (glyphs are removed "
                        "by their centres, so a box only has to contain the centres)")
            for msg in box_partial_cuts(geo, r):
                (v.warnings if msg.startswith("image") else v.problems).append(
                    f"{p.id}: target_rect cuts through kept content: {msg}")
            for q in p.erase_extra:
                for msg in box_partial_cuts(geo, fitz.Rect(q)):
                    (v.warnings if msg.startswith("image") else v.problems).append(
                        f"{p.id}: erase_extra {rect_list(fitz.Rect(q))} cuts through: {msg}")
            n = len([g for g in glyphs_inside(geo, r) if not g.space])
            v.removed[p.id] = n
            if n == 0 and not p.erase_only:
                v.warnings.append(f"{p.id}: target_rect removes no text (pure insertion)")
        for p in slices:
            y0, y1 = p.slice_y
            if y0 < rtop - 0.01 or y1 > rbot + 0.01:
                v.problems.append(f"{p.id}: slice_y {list(p.slice_y)} leaves the movable area y "
                                  f"{rtop:.2f}..{rbot:.2f}" + (" (inside the page frame)" if geo.frame else
                                                               " (above the footer)" if geo.footer else ""))
            for y, side in ((y0, "y0"), (y1, "y1")):
                hits = cut_collisions(geo, y, CUT_TOL, px0, px1)
                for msg in hits[:4]:
                    v.problems.append(f"{p.id}: cut line {side}={y:g} slices through {msg} -- pick a y inside "
                                      "a safe gap (the green bars of the guide)")
                if len(hits) > 4:
                    v.problems.append(f"{p.id}: cut line {side}={y:g} slices through {len(hits) - 4} more item(s)")
            if p.x_bounds:
                xl, xr = p.x_bounds
                if xl < px0 - 0.01 or xr > px1 + 0.01:
                    v.problems.append(f"{p.id}: x_bounds {list(p.x_bounds)} leave the movable area x "
                                      f"{px0:.2f}..{px1:.2f}")
            n = len([g for g in geo.glyphs if not g.space and y0 <= g.center[1] <= y1 and px0 <= g.center[0] <= px1])
            v.removed[p.id] = n
            band = fitz.Rect(px0, y0, px1, y1)
            if n == 0 and not any(band.contains(im) for im in geo.images) and not any(
                    band.contains(d.rect) for d in geo.drawings if d.kind != "white"):
                v.warnings.append(f"{p.id}: slice removes nothing (pure insertion)")
        if slices and geo.frame:
            first = min(p.slice_y[0] for p in slices)
            i = geo.frame.inner
            for o in geo.obstacles():
                if o.y1 <= first:
                    continue
                for x in (i.x0, i.x1):
                    if o.x0 + 0.3 < x < o.x1 - 0.3:
                        v.problems.append(f"page {pno}: content {rect_list(o)} crosses the frame's inner edge "
                                          f"x={x:.2f} below a slice; it cannot move with the text")
                        break
    return v


# ============================================================================ fragment specs
def removed_line_stats(geo: PageGeo, glyphs: Sequence) -> dict:
    """Font size / line pitch / first & last baselines / fonts / colour of removed glyphs."""
    g = [x for x in glyphs if not x.space]
    if not g:
        return {}
    # font size / class votes come from glyphs that print something at a plausible size
    voters = [x for x in g if not x.ink.is_empty and x.size >= 3.0] or g
    text = [x for x in voters if font_class(x.font) != "math"]
    pool = text or voters
    sizes = collections.Counter(round(x.size, 1) for x in pool)
    size = sizes.most_common(1)[0][0] if text else max(sizes)
    lines = sorted({x.line for x in g}, key=lambda li: geo.lines[li].baseline)
    main = sorted({round(geo.lines[li].baseline, 2) for li in lines
                   if abs(geo.lines[li].size - size) < 0.6 or geo.lines[li].size >= size})
    merged: list[float] = []
    for b in main:
        if not merged or b - merged[-1] > 0.45 * size:
            merged.append(b)
    pitches = [b - a for a, b in zip(merged, merged[1:]) if 0.9 * size < b - a < 2.4 * size]
    inked = [x for x in g if not x.ink.is_empty]
    classes = collections.Counter(font_class(x.font) for x in pool)
    colors = collections.Counter(x.color for x in pool)
    pitch = None
    if pitches:
        # the mean of the pitches near the median: sources laid out on a pixel grid alternate
        # (12.75, 12.0, 12.75 ... for 12.5 pt), and the median alone would pick one of them
        med = statistics.median(pitches)
        near = [q for q in pitches if abs(q - med) <= 0.08 * med]
        pitch = sum(near) / len(near)
    return {"size": float(size), "pitch": pitch,
            "first_baseline": merged[0] if merged else None, "last_baseline": merged[-1] if merged else None,
            "ink_top": min(x.ink.y0 for x in inked) if inked else None,
            "ink_bottom": max(x.ink.y1 for x in inked) if inked else None, "n_lines": len(merged),
            "ink_left": min(x.ink.x0 for x in inked) if inked else None,
            "ink_right": max(x.ink.x1 for x in inked) if inked else None,
            "font_class": classes.most_common(1)[0][0], "colors": colors.most_common(3), "n": len(pool),
            "bold": sum(1 for x in pool if "bold" in x.font.lower()) > 0.6 * len(pool)}


def band_reference(geo: PageGeo, y0: float, y1: float, x0: float = -1e9, x1: float = 1e9) -> dict:
    """Where the removed content of a slice band starts and ends (ink and baselines)."""
    g = [x for x in geo.glyphs if not x.space and y0 <= x.center[1] <= y1 and x0 <= x.center[0] <= x1]
    st = removed_line_stats(geo, g) if g else {}
    others = [r for r in geo.images if r.y0 >= y0 - 0.5 and r.y1 <= y1 + 0.5 and r.x1 > x0 and r.x0 < x1]
    others += [d.rect for d in geo.drawings if d.kind != "white" and d.rect.y0 >= y0 - 0.5
               and d.rect.y1 <= y1 + 0.5 and d.rect.x1 > x0 and d.rect.x0 < x1]
    top, bottom = st.get("ink_top"), st.get("ink_bottom")
    top_is_text = bottom_is_text = bool(g)
    for r in others:
        if top is None or r.y0 < top - 0.3:
            top, top_is_text = r.y0, False
        if bottom is None or r.y1 > bottom + 0.3:
            bottom, bottom_is_text = r.y1, False
    st.update({"ink_top": top, "ink_bottom": bottom,
               "top_is_text": top_is_text and st.get("first_baseline") is not None,
               "bottom_is_text": bottom_is_text and st.get("last_baseline") is not None})
    return st


def page_body_size(geo: PageGeo) -> float:
    c = collections.Counter()
    for ln in geo.lines:
        if ln.text and font_class(ln.fonts[0] if ln.fonts else "") != "math":
            c[round(ln.size, 1)] += len(ln.text)
    return float(c.most_common(1)[0][0]) if c else 11.0


def slice_x_bounds(p: Patch, geo: PageGeo) -> tuple[float, float]:
    """Left/right edge of a slice strip: `x_bounds` when given, else the text column -- starting
    where the band's own text starts, so an indented listing keeps its indentation."""
    if p.x_bounds:
        return tuple(p.x_bounds)
    x0, x1 = geo.text_column()
    px0, px1, _t, _b = piece_region(geo)
    band = [g for g in geo.glyphs if not g.space and p.slice_y[0] <= g.center[1] <= p.slice_y[1]
            and px0 <= g.center[0] <= px1]
    if not band:
        return x0, x1
    left = min(g.box.x0 for g in band)
    mono = [g for g in band if font_class(g.font) == "mono"]
    if len(mono) >= 0.6 * len(band):
        # a code listing: start where the whole listing starts, so patch code keeps the absolute
        # indentation it is written with (consecutive monospaced lines around the band)
        lines = sorted((ln for ln in geo.lines if ln.text.strip() and ln.fonts
                        and font_class(ln.fonts[0]) == "mono" and px0 <= ln.box.x0 <= px1),
                       key=lambda ln: ln.baseline)
        inband = [i for i, ln in enumerate(lines) if p.slice_y[0] <= ln.baseline <= p.slice_y[1]]
        if inband:
            lo, hi = min(inband), max(inband)
            while lo > 0 and lines[lo].baseline - lines[lo - 1].baseline < 2.6 * lines[lo].size:
                lo -= 1
            while hi < len(lines) - 1 and lines[hi + 1].baseline - lines[hi].baseline < 2.6 * lines[hi].size:
                hi += 1
            left = min(ln.box.x0 for ln in lines[lo:hi + 1])
    if left < x1 - 36:
        x0 = left
    return x0, x1


def frag_specs(patches: Sequence[Patch], geos: dict[int, PageGeo], defaults: dict | None = None) -> list[FragSpec]:
    defaults = defaults or {}
    specs = []
    for i, p in enumerate(patches):
        if p.erase_only:
            continue
        geo = geos[p.page]
        pt, pr, pb, pl = p.padding
        if p.kind == "box":
            r = fitz.Rect(p.target_rect)
            width, height = r.width - pl - pr, r.height - pt - pb
            removed = glyphs_inside(geo, r)
        else:
            xb = slice_x_bounds(p, geo)
            width, height = xb[1] - xb[0] - pl - pr, None
            px0, px1, _t, _b = piece_region(geo)
            removed = [g for g in geo.glyphs if p.slice_y[0] <= g.center[1] <= p.slice_y[1]
                       and px0 <= g.center[0] <= px1]
        if width < 2 or (height is not None and height < 1):
            raise ApplyError(f"{p.id}: the padding leaves no room for the replacement")
        st = removed_line_stats(geo, removed)
        fs = p.font_pt or st.get("size") or defaults.get("font_pt") or page_body_size(geo)
        if p.line_height is not None:
            lh = p.line_height
            if isinstance(lh, (int, float)):
                lh = f"{lh:.3f}pt" if lh > 4 else f"{lh:.3f}"
        elif st.get("pitch") and st.get("n_lines", 0) >= 2:
            lh = f"{st['pitch']:.3f}pt"
        else:
            lh = {"code_block": "1.18", "table": "1.25", "formula_display": "1.3"}.get(p.style, "1.3")
        classes = ["frag", f"s-{p.style}"]
        align = p.align or {"body_prose": "justify", "bullet_item": "justify", "caption": "center"}.get(p.style, "left")
        if align != "left":
            classes.append(align)
        if p.style in ("formula_inline", "heading") and p.kind == "box":
            classes.append("nowrap")
        css_parts = []
        family = p.font_family or defaults.get("font_family")
        if family:
            css_parts.append(f"font-family: {family}")
        elif st.get("font_class") == "sans":
            classes.append("f-sans")
        elif st.get("font_class") == "mono" and p.style != "code_block":
            classes.append("f-mono")
        if defaults.get("mono_family"):
            css_parts.append(f"--mono: {defaults['mono_family']}")
        if p.style == "heading" or (st.get("bold") and p.style not in ("code_block", "figure")):
            css_parts.append("font-weight: 700")
        cols = st.get("colors") or []
        if cols and p.style not in ("code_block", "figure") and cols[0][1] >= 0.8 * st.get("n", 1):
            col = hex_color(cols[0][0])
            if col and col != "#000000":
                css_parts.append(f"color: {col}")
        try:
            if p.css:
                css_parts.append(clean_style(p.css))
            body = ""
            if p.svg:
                body += f'<div class="fig">{clean_svg(p.svg)}</div>'
            if p.content.strip():
                body += markup_to_html(p.content)
        except MarkupError as exc:
            raise ApplyError(f"{p.id}: {exc}") from exc
        css = "; ".join(x for x in css_parts if x)
        specs.append(FragSpec(i=i, pid=p.id, style=p.style, kind=p.kind, width=round(width, 3),
                              height=round(height, 3) if height is not None else None, font_pt=round(fs, 3),
                              line_height=str(lh), classes=classes, css=(css + ";") if css else "", body=body))
    return specs


# ============================================================================ planning
@dataclass
class Strip:
    patch: Patch
    frag: FragResult
    top: float
    part: int
    c0: float | None = None
    c1: float | None = None


@dataclass
class BoxPlace:
    patch: Patch
    frag: FragResult | None
    dy: float
    part: int
    scaled: bool


@dataclass
class PagePlan:
    pno: int
    n_pages: int
    shrink: float
    origin: tuple
    layers: list
    strips: list
    boxes: list
    markers: list               # (part, y0, y1, scaled)
    removed: list               # source rects whose glyphs are removed
    notes: list


def box_offsets(p: Patch, fr, geo: PageGeo) -> tuple[float, float, float, float]:
    """Top-left (x, y) of a fragment inside its box, and the clip size (w, h).

    Horizontal centring uses the fragment's *ink*: content that CSS already centred inside a
    box-wide fragment is not shifted a second time."""
    r = fitz.Rect(p.target_rect)
    pt, pr, pb, pl = p.padding
    inner = fitz.Rect(r.x0 + pl, r.y0 + pt, r.x1 - pr, r.y1 - pb)
    w = min(fr.w, inner.width + 0.01)
    h = fr.h
    st = removed_line_stats(geo, glyphs_inside(geo, r))
    valign = p.valign or ("baseline" if st.get("n_lines", 0) <= 1 and fr.bl0 is not None
                          and st.get("first_baseline") is not None else "top")
    ink_x1 = min(inner.width, max(0.0, (fr.ink.x1 if fr.ink is not None else fr.w)))
    fink_x0 = min(max(0.0, fr.ink.x0), ink_x1) if fr.ink is not None else 0.0
    align = p.align or ("anchor" if st.get("ink_left") is not None and st.get("n_lines", 0) <= 1 else "left")
    if p.style == "figure" and not p.align:
        align = "left"                     # a figure fills its box from the top-left corner
    if align == "anchor":
        # no alignment given: the new ink takes the place of the removed ink -- a short replacement
        # (a sign, a symbol, a number) is centred on it, a longer one starts where it started
        old_l, old_r = st["ink_left"], st["ink_right"]
        if old_r - old_l < 24.0:
            x = (old_l + old_r) / 2 - (fink_x0 + ink_x1) / 2
        else:
            x = old_l - fink_x0
        x = max(inner.x0 - fink_x0, min(x, inner.x1 - ink_x1))
    elif align == "center":
        ink_x0 = min(max(0.0, fr.ink.x0), ink_x1) if fr.ink is not None else 0.0
        x = (inner.x0 + inner.x1) / 2 - (ink_x0 + ink_x1) / 2
    elif align == "right":
        x = inner.x1 - ink_x1
    else:
        x = inner.x0
    if p.style == "figure" and valign in ("baseline", "top"):
        y = inner.y0
    elif p.baseline_y is not None and fr.bl0 is not None and valign in ("baseline", "top"):
        y = p.baseline_y - fr.bl0
    elif valign == "baseline" and fr.bl0 is not None and st.get("first_baseline") is not None:
        y = st["first_baseline"] - fr.bl0
    elif valign == "top" and fr.bl0 is not None and st.get("first_baseline") is not None:
        y = st["first_baseline"] - fr.bl0
        y = max(inner.y0 - fr.bl0 * 0.35, min(y, inner.y1 - h))
    elif valign == "middle":
        y = inner.y0 + (inner.height - h) / 2
        if fr.ink is not None:
            y = inner.y0 + (inner.height - fr.ink.height) / 2 - fr.ink.y0
    elif valign == "bottom":
        y = inner.y1 - (fr.ink.y1 if fr.ink is not None else h)
    else:
        y = inner.y0
    return x + p.nudge[0], y + p.nudge[1], w, h


def _fixed_layers(geo: PageGeo) -> list[Layer]:
    W, H = geo.rect.width, geo.rect.height
    if geo.frame:
        i = geo.frame.inner
        return [Layer(0, fitz.Rect(0, 0, W, i.y0), 0.0, False, "fixed"),
                Layer(0, fitz.Rect(0, i.y1, W, H), 0.0, False, "fixed"),
                Layer(0, fitz.Rect(0, i.y0, i.x0, i.y1), 0.0, False, "fixed"),
                Layer(0, fitz.Rect(i.x1, i.y0, W, i.y1), 0.0, False, "fixed")]
    if geo.footer is not None:
        return [Layer(0, fitz.Rect(0, geo.footer.y0, W, H), 0.0, False, "fixed")]
    return []


def plan_page(geo: PageGeo, patches: Sequence[Patch], frags: dict, *, allow_shrink: bool = True,
              min_shrink: float = MIN_PAGE_SHRINK) -> PagePlan:
    """Decide where every piece of a patched page goes: natural flow, then shrink or paginate."""
    W, H = geo.rect.width, geo.rect.height
    slices = sorted([p for p in patches if p.kind == "slice"], key=lambda p: p.slice_y[0])
    boxes = [p for p in patches if p.kind == "box"]
    notes: list[str] = []
    area = geo.content_area
    origin = ((area.x0 + area.x1) / 2, area.y0)
    px0, px1, region_top, region_bottom = piece_region(geo)
    removed = []
    for b in boxes:
        removed.append(fitz.Rect(b.target_rect))
        removed += [fitz.Rect(q) for q in b.erase_extra]
    removed += [fitz.Rect(px0, p.slice_y[0], px1, p.slice_y[1]) for p in slices]

    if not slices:                 # boxes never move anything: the page is one fixed layer
        layers = [Layer(0, fitz.Rect(0, 0, W, H), 0.0, False, "fixed")]
        places = [BoxPlace(b, frags.get(b.id), 0.0, 0, False) for b in boxes]
        markers = [(0, b.target_rect[1], b.target_rect[3], False) for b in boxes]
        return PagePlan(geo.pno, 1, 1.0, origin, layers, [], places, markers, removed, notes)

    def in_region(o) -> bool:
        cx, cy = (o.x0 + o.x1) / 2, (o.y0 + o.y1) / 2
        return px0 <= cx < px1 and region_top <= cy < region_bottom

    obstacles = [o for o in geo.obstacles() if in_region(o)]
    box_rects = [fitz.Rect(b.target_rect) for b in boxes]
    orig_ink = geo.content_ink()
    limit = geo.bottom_limit()
    fit_limit = max([limit] + [o.y1 for o in obstacles])
    top_target = orig_ink.y0 if orig_ink is not None else area.y0 + 4

    # ---- natural flow: pieces of the original and replacement strips, top to bottom
    elems: list[dict] = []
    cur_dy, prev = 0.0, region_top
    for p in slices:
        y0, y1 = p.slice_y
        fr: FragResult = frags[p.id]
        ref = band_reference(geo, y0, y1, px0, px1)
        elems.append({"t": "orig", "ya": prev, "yb": y0, "dy": cur_dy})
        ink_top = fr.ink.y0 if fr.ink is not None else 0.0
        ink_bot = fr.ink.y1 if fr.ink is not None else fr.h
        pad_t, _pr, pad_b, _pl = p.padding
        if p.baseline_y is not None and fr.bl0 is not None:
            top = p.baseline_y - fr.bl0
        elif ref.get("top_is_text") and fr.bl0 is not None:
            top = ref["first_baseline"] - fr.bl0
        elif ref.get("ink_top") is not None:
            top = ref["ink_top"] - ink_top
        else:
            top = y0 + 1.0 - ink_top
        top = max(top, y0 + 0.4 - ink_top) + pad_t + p.nudge[1]
        if ref.get("bottom_is_text") and fr.bl1 is not None:
            delta = (top + fr.bl1) - ref["last_baseline"]
        elif ref.get("ink_bottom") is not None:
            delta = (top + ink_bot) - ref["ink_bottom"]
        else:
            delta = (top + fr.h) - y1 + 1.0
        delta += pad_b
        # the next kept ink must stay below the strip's ink (unshifted page coordinates)
        nxt = [o.y0 for o in obstacles if o.y0 >= y1 - 0.01]
        if nxt:
            need = (top + ink_bot + 0.8) - min(nxt)
            if need > delta:
                delta = need
        elems.append({"t": "strip", "p": p, "fr": fr, "top": top + cur_dy, "ink_top": top + cur_dy + ink_top,
                      "ink_bot": top + cur_dy + ink_bot, "c0": None, "c1": None})
        cur_dy += delta
        prev = y1
    elems.append({"t": "orig", "ya": prev, "yb": region_bottom, "dy": cur_dy})

    def ink_range(ya: float, yb: float):
        lo = hi = None
        for o in obstacles + box_rects:
            c = (o.y0 + o.y1) / 2
            if ya <= c <= yb:
                lo = o.y0 if lo is None else min(lo, o.y0)
                hi = o.y1 if hi is None else max(hi, o.y1)
        return lo, hi

    for e in elems:
        if e["t"] == "orig":
            lo, hi = ink_range(e["ya"], e["yb"])
            e["ink_top"] = None if lo is None else lo + e["dy"]
            e["ink_bot"] = None if hi is None else hi + e["dy"]

    def bottom_of(es) -> float:
        vals = [e["ink_bot"] for e in es if e.get("ink_bot") is not None]
        return max(vals) if vals else 0.0

    shrink = 1.0
    pages: list[list[dict]] = [elems]
    if bottom_of(elems) > fit_limit + 0.01:
        need = (fit_limit - origin[1]) / max(1e-6, bottom_of(elems) - origin[1])
        if allow_shrink and need >= min_shrink:
            shrink = math.floor(need * 1000) / 1000
            notes.append(f"shrunk to {shrink:.3f}x to stay on one page")
        else:
            pages = _paginate(elems, geo, obstacles, box_rects, limit, top_target, notes)

    layers: list[Layer] = []
    strips: list[Strip] = []
    markers: list = []
    for pi, es in enumerate(pages):
        for e in es:
            if e["t"] == "orig":
                # a piece moved down must not hang over the frame or footer below the movable area:
                # its empty tail is trimmed (never its ink)
                yb = e["yb"]
                if e["dy"] > 0:
                    _lo, hi = ink_range(e["ya"], e["yb"])
                    yb = min(yb, max(region_bottom - e["dy"], (hi or e["ya"]) + 0.5))
                if yb - e["ya"] >= 0.05:               # two slices that touch leave nothing between them
                    layers.append(Layer(pi, fitz.Rect(px0, e["ya"], px1, yb), e["dy"], True, "piece"))
            else:
                strips.append(Strip(e["p"], e["fr"], e["top"], pi, e.get("c0"), e.get("c1")))
                markers.append((pi, e["ink_top"], e["ink_bot"], True))
    layers += _fixed_layers(geo)
    if geo.frame:
        for pi in range(1, len(pages)):
            layers += [Layer(pi, r, 0.0, False, "rule") for r in geo.frame.rules]
    places = []
    for b in boxes:
        c = ((b.target_rect[0] + b.target_rect[2]) / 2, (b.target_rect[1] + b.target_rect[3]) / 2)
        hit = next((L for L in layers if L.kind != "rule" and L.src.x0 <= c[0] < L.src.x1
                    and L.src.y0 <= c[1] < L.src.y1), None)
        if hit is None:
            notes.append(f"{b.id}: box outside every layer (kept unshifted)")
            hit = Layer(0, fitz.Rect(), 0.0, False)
        places.append(BoxPlace(b, frags.get(b.id), hit.dy, hit.part, hit.scaled))
        markers.append((hit.part, b.target_rect[1] + hit.dy, b.target_rect[3] + hit.dy, hit.scaled))
    return PagePlan(geo.pno, len(pages), shrink, origin, layers, strips, places, markers, removed, notes)


def _paginate(elems: list[dict], geo: PageGeo, obstacles, box_rects, limit: float, top_target: float,
              notes: list) -> list[list[dict]]:
    """Split the natural flow at clean whitespace lines; every continuation page starts at the
    height where the original page's own content starts."""
    pages: list[list[dict]] = []
    rest = [dict(e) for e in elems]
    guard = 0
    while rest:
        guard += 1
        if guard > 12:
            raise ApplyError(f"page {geo.pno}: pagination did not converge")
        bottom = max([e["ink_bot"] for e in rest if e.get("ink_bot") is not None] or [0])
        if bottom <= limit + 0.01:
            pages.append(rest)
            break
        cands: list[tuple[float, int, float | None, tuple | None]] = []
        for k, e in enumerate(rest):
            if e["t"] == "orig":
                for a, b in geo.gaps:
                    m = (a + b) / 2
                    if e["ya"] + 0.5 < m < e["yb"] - 0.5 and b - a >= 1.0:
                        if any(r.y0 - 0.5 < m < r.y1 + 0.5 for r in box_rects):
                            continue
                        cands.append((m + e["dy"], k, m, None))
            else:
                cands.append((e["ink_top"] - 0.5, k, None, None))
                c0 = e.get("c0") if e.get("c0") is not None else -1e9
                c1 = e.get("c1") if e.get("c1") is not None else 1e9
                rows = [r for r in e["fr"].rows if r[0] >= c0 - 0.01 and r[1] <= c1 + 0.01]
                for (y, ya, yb, _n) in e["fr"].cuts:
                    if not c0 < y < c1:
                        continue
                    if sum(1 for r in rows if r[1] <= y) >= 2 and sum(1 for r in rows if r[0] >= y) >= 2:
                        cands.append((e["top"] + y, k, None, (y, ya, yb)))
        best = None
        for y_nat, k, y_src, scut in sorted(cands, key=lambda c: c[0]):
            above = []
            for j, e in enumerate(rest[:k + 1]):
                if j < k:
                    above.append(e)
                elif e["t"] == "orig" and y_src is not None:
                    above.append({"ink_bot": _sub_ink(obstacles, box_rects, e["ya"], y_src, e["dy"])[1]})
                elif e["t"] == "strip" and scut is not None:
                    above.append({"ink_bot": e["top"] + scut[1]})
            b_above = max([e["ink_bot"] for e in above if e.get("ink_bot") is not None] or [0])
            if b_above <= limit + 0.01 and any(e.get("ink_bot") is not None for e in above):
                best = (y_nat, k, y_src, scut)
        if best is None:
            raise ApplyError(f"page {geo.pno}: no clean whitespace line to continue the page on")
        _y_nat, k, y_src, scut = best
        page_elems = [dict(e) for e in rest[:k]]
        tail = [dict(e) for e in rest[k:]]
        if scut is not None:
            e = rest[k]
            y, ya, yb = scut
            head = dict(e, c1=y, ink_bot=e["top"] + ya)
            page_elems.append(head)
            tail[0] = dict(e, c0=y, ink_top=e["top"] + yb)
        elif y_src is not None:
            e = rest[k]
            head = {"t": "orig", "ya": e["ya"], "yb": y_src, "dy": e["dy"]}
            head["ink_top"], head["ink_bot"] = _sub_ink(obstacles, box_rects, e["ya"], y_src, e["dy"])
            page_elems.append(head)
            tail[0] = {"t": "orig", "ya": y_src, "yb": e["yb"], "dy": e["dy"]}
            tail[0]["ink_top"], tail[0]["ink_bot"] = _sub_ink(obstacles, box_rects, y_src, e["yb"], e["dy"])
        pages.append(page_elems)
        first = min([e["ink_top"] for e in tail if e.get("ink_top") is not None] or [top_target])
        shift = top_target - first
        for e in tail:
            if e["t"] == "orig":
                e["dy"] += shift
            else:
                e["top"] += shift
            for key in ("ink_top", "ink_bot"):
                if e.get(key) is not None:
                    e[key] += shift
        rest = [e for e in tail if not (e["t"] == "orig" and e.get("ink_top") is None and e is not tail[0])] or tail
        where = (f"source y={y_src:.1f}" if y_src is not None else
                 f"inside a replacement strip at {scut[0]:.1f} pt" if scut is not None else "before a strip")
        notes.append(f"continued on page part {len(pages)} (cut at {where})")
    return pages


def _sub_ink(obstacles, box_rects, ya: float, yb: float, dy: float):
    lo = hi = None
    for o in list(obstacles) + list(box_rects):
        c = (o.y0 + o.y1) / 2
        if ya <= c <= yb:
            lo = o.y0 if lo is None else min(lo, o.y0)
            hi = o.y1 if hi is None else max(hi, o.y1)
    return (None if lo is None else lo + dy), (None if hi is None else hi + dy)


# ============================================================================ composition
class Composer:
    """Builds the patched pages (one or more per source page) in the source page's coordinates."""

    def __init__(self, src, frag_doc, *, edit_marker: str = "none", continuation_label: str = "(cont.)"):
        self.src = src
        self.frag_doc = frag_doc
        self.edit_marker = edit_marker
        self.continuation_label = continuation_label
        self.out = fitz.open()

    def _copy(self, pno: int):
        d = fitz.open()
        d.insert_pdf(self.src, from_page=pno - 1, to_page=pno - 1)
        return d

    def compose(self, geo: PageGeo, patches: Sequence[Patch], frags: dict, fills: dict, *,
                allow_shrink: bool = True) -> PageRecord:
        pno = geo.pno
        W, H = geo.rect.width, geo.rect.height
        plan = plan_page(geo, patches, frags, allow_shrink=allow_shrink)
        rec = PageRecord(source_page=pno, size=(W, H), parts=plan.n_pages, shrink=plan.shrink, origin=plan.origin,
                         layers=plan.layers, removed=plan.removed, patches=[p.id for p in patches],
                         notes=list(plan.notes))
        widths = _stroke_widths(self.src[pno - 1])
        base = self._copy(pno)
        bp = base[0]
        if bp.rotation:
            raise ApplyError(f"page {pno}: rotated pages are not supported")
        # box patches: remove their glyphs, paint their background
        box_rects = [fitz.Rect(p.target_rect) for p in patches if p.kind == "box"]
        box_rects += [fitz.Rect(q) for p in patches if p.kind == "box" for q in p.erase_extra]
        box_glyphs = [g for g in geo.glyphs if any(_closed_contains(r, g.center) for r in box_rects)]
        remove_glyphs(bp, box_glyphs, widths)
        removed_ids = {id(g) for g in box_glyphs}
        inner = geo.frame.inner if geo.frame else None
        for p in patches:
            if p.kind != "box" or fills.get(p.id) in (None, "none"):
                continue
            for q in [fitz.Rect(p.target_rect)] + [fitz.Rect(x) for x in p.erase_extra]:
                if inner is not None and q.intersects(geo.frame.outer):
                    q = q & inner          # never paint over the page frame
                if not q.is_empty:
                    bp.draw_rect(q, color=None, fill=rgb(fills[p.id]), width=0, overlay=True)
        base_bytes = base.tobytes()

        first = self.out.page_count
        for _ in range(plan.n_pages):
            self.out.new_page(width=W, height=H)
        pages = [self.out[first + k] for k in range(plan.n_pages)]   # fetch after adding (PyMuPDF)
        rec.output_pages = list(range(first, first + plan.n_pages))

        # ---- layers: each a copy of the base page holding only its own glyphs, clipped
        owner: dict[int, int] = {}
        for g in geo.glyphs:
            if id(g) in removed_ids:
                continue
            L = rec.layer_of(g.center)
            if L is not None and not rec.is_removed(g.center):
                owner[id(g)] = id(L)
        cache: dict[frozenset, Any] = {}
        for L in plan.layers:
            if L.src.is_empty:
                continue
            drop = frozenset(id(g) for g in geo.glyphs if id(g) not in removed_ids and owner.get(id(g)) != id(L))
            if not drop:
                doc = base
            elif drop in cache:
                doc = cache[drop]
            else:
                doc = fitz.open("pdf", base_bytes)
                remove_glyphs(doc[0], [g for g in geo.glyphs if id(g) in drop], widths)
                cache[drop] = doc
            pages[L.part].show_pdf_page(rec.layer_dest(L), doc, 0, clip=L.src)

        zones: list = []
        # ---- replacement strips
        for s in plan.strips:
            p, fr = s.patch, s.frag
            xb = slice_x_bounds(p, geo)
            x0 = xb[0] + p.padding[3] + p.nudge[0]
            clip_h = max(fr.h, fr.ink.y1 + 0.3 if fr.ink is not None else fr.h)
            clip_y0 = min(0.0, fr.ink.y0 - 0.3) if fr.ink is not None else 0.0
            if s.c0 is not None:
                clip_y0 = s.c0
            if s.c1 is not None:
                clip_h = s.c1
            clip = fitz.Rect(0, clip_y0, fr.spec.width, clip_h)
            dest = rec.transform(fitz.Rect(x0, s.top + clip_y0, x0 + fr.spec.width, s.top + clip_h), 0.0, True)
            pages[s.part].show_pdf_page(dest, self.frag_doc, fr.page_index, clip=clip)
            zones.append((s.part, fitz.Rect(dest.x0 - 2, dest.y0, dest.x1 + 2, dest.y1)))
        # ---- box fragments
        noglyph = None
        for b in plan.boxes:
            p, fr = b.patch, b.frag
            for q in [fitz.Rect(p.target_rect)] + [fitz.Rect(x) for x in p.erase_extra]:
                zones.append((b.part, rec.transform(q, b.dy, b.scaled)))
            for g in glyphs_inside(geo, p.target_rect) + [g for q in p.erase_extra for g in glyphs_inside(geo, q)]:
                zones.append((b.part, rec.transform(g.box, b.dy, b.scaled)))
            if fr is None:
                continue
            x, y, w, h = box_offsets(p, fr, geo)
            # KaTeX ink can leave the measured box (denominators, tall brackets): never clip it
            cy0, cy1 = 0.0, h
            if fr.ink is not None:
                cy0, cy1 = min(0.0, fr.ink.y0 - 0.3), max(h, fr.ink.y1 + 0.3)
                w = max(w, min(fr.spec.width, fr.ink.x1 + 0.3))
            clip = fitz.Rect(0, cy0, w, cy1)
            dest = rec.transform(fitz.Rect(x, y + cy0, x + w, y + cy1), b.dy, b.scaled)
            pages[b.part].show_pdf_page(dest, self.frag_doc, fr.page_index, clip=clip)
            zones.append((b.part, dest))
            if geo.frame is not None:
                if noglyph is None:
                    noglyph = fitz.open("pdf", base_bytes)
                    remove_glyphs(noglyph[0], [g for g in geo.glyphs if id(g) not in removed_ids], widths)
                restore_crossed_rules(pages[b.part], geo, dest, noglyph)
        rec.zones = zones
        # ---- decorations: edit markers, continuation footers
        decorations: list = []
        if self.edit_marker == "bar":
            merged: dict[int, list] = {}
            for part, y0, y1, scaled in sorted(plan.markers, key=lambda m: (m[0], m[1])):
                q = rec.transform(fitz.Rect(0, y0, 1, y1), 0.0, scaled)
                runs = merged.setdefault(part, [])
                if runs and q.y0 <= runs[-1][1] + 3.0:
                    runs[-1][1] = max(runs[-1][1], q.y1)
                else:
                    runs.append([q.y0, q.y1])
            for part, runs in merged.items():
                for y0, y1 in runs:
                    decorations.append((part, self._marker(pages[part], geo, y0, y1)))
        for part in range(1, plan.n_pages):
            decorations.append((part, self._cont_footer(pages[part], geo, part)))
        rec.decorations = decorations
        return rec

    def _marker(self, page, geo: PageGeo, y0: float, y1: float) -> fitz.Rect:
        if geo.frame:
            x = geo.frame.outer.x0 - MARKER_GAP - MARKER_W
        else:
            x = max(1.0, geo.text_column()[0] - 6.0 - MARKER_W)
        rr = fitz.Rect(x, y0 - 0.6, x + MARKER_W, y1 + 0.6)
        page.draw_rect(rr, color=None, fill=rgb(MARKER_HEX), fill_opacity=MARKER_OPACITY, width=0, overlay=True)
        return rr

    def continuation_text(self, geo: PageGeo, part: int) -> str:
        nums = [g for g in geo.glyphs if geo.footer is not None and not g.space
                and geo.footer.contains(fitz.Point(*g.center))]
        label = "".join(g.c for g in nums).strip()
        if not label or len(label) > 12:
            label = str(geo.pno)
        suffix = self.continuation_label
        if part > 1:
            suffix = suffix[:-1] + f" {part})" if suffix.endswith(")") else f"{suffix} {part}"
        return f"{label} {suffix}"

    def _cont_footer(self, page, geo: PageGeo, part: int) -> fitz.Rect:
        text = self.continuation_text(geo, part)
        nums = [g for g in geo.glyphs if geo.footer is not None and not g.space
                and geo.footer.contains(fitz.Point(*g.center))]
        if nums:
            cx = (min(g.box.x0 for g in nums) + max(g.box.x1 for g in nums)) / 2
            base_y, size = nums[0].origin[1], nums[0].size
            font = fitz.Font("helv" if font_class(nums[0].font) == "sans" else "tiro")
        else:
            cx, size = geo.rect.width / 2, 9.0
            base_y = (geo.frame.outer.y1 + geo.rect.height) / 2 + 3 if geo.frame else geo.rect.height - 20
            font = fitz.Font("tiro")
        tl = font.text_length(text, fontsize=size)
        tw = fitz.TextWriter(page.rect)
        tw.append((cx - tl / 2, base_y), text, font=font, fontsize=size)
        tw.write_text(page, color=(0, 0, 0))
        return fitz.Rect(cx - tl / 2 - 1, base_y - size, cx + tl / 2 + 1, base_y + 0.35 * size)


def _closed_contains(r: fitz.Rect, pt) -> bool:
    return r.x0 <= pt[0] <= r.x1 and r.y0 <= pt[1] <= r.y1


def _stroke_widths(page) -> StrokeWidths:
    try:
        return stroke_widths_of(page.read_contents())
    except Exception:  # pragma: no cover
        return StrokeWidths()


def restore_crossed_rules(page, geo: PageGeo, dest, rules_doc) -> list:
    """A drawing that reaches through a frame rule (to blank old artwork outside the frame) covers
    that part of the rule: draw exactly that part of the original rule again on top."""
    if not geo.frame:
        return []
    o = geo.frame.outer
    over = [dest.y0 < o.y0 - 1, dest.y1 > o.y1 + 1, dest.x0 < o.x0 - 1, dest.x1 > o.x1 + 1]
    put = []
    for r, crossed in zip(geo.frame.rules, over):
        part = fitz.Rect(r) & dest
        if crossed and not part.is_empty:
            page.show_pdf_page(part, rules_doc, 0, clip=part)
            put.append(part)
    return put


# ============================================================================ assembly
@dataclass
class Options:
    output: Path | None = None
    gutter_mm: float = 0.0
    duplex: bool = False
    edit_marker: str = "none"           # none | bar
    cover_title: str | None = None
    cover_subtitle: str | None = None
    continuation_label: str = "(cont.)"
    allow_shrink: bool = True
    allow_problems: bool = False
    check_only: bool = False
    chrome: str | None = None
    katex_dir: Path | None = None
    work_dir: Path | None = None
    keep_work: bool = False
    previews_dir: Path | None = None
    preview_dpi: int = PREVIEW_DPI
    report_path: Path | None = None
    manifest_path: Path | None = None
    pixel_dpi: int = 110


def _replace_page_content(doc, page, comp_doc, comp_index: int) -> None:
    """Swap a page's content for a composed page, keeping the page object (links, annotations and
    outline entries that point at it stay valid)."""
    new = doc.get_new_xref()
    doc.update_object(new, "<<>>")
    doc.update_stream(new, b" ")
    page.set_contents(new)
    doc.xref_set_key(page.xref, "Resources", "<<>>")
    page.show_pdf_page(page.rect, comp_doc, comp_index)


def assemble(input_path: Path, composer: Composer, records: dict[int, PageRecord], opts: Options):
    """The output document: the source with patched pages swapped in and continuation pages added.
    Returns (doc, page_map, gutter placements)."""
    out = fitz.open(str(input_path))
    page_map: list[dict] = [{"source": i} for i in range(out.page_count)]
    for pno in sorted(records, reverse=True):
        rec = records[pno]
        local = list(rec.output_pages)
        i = pno - 1
        _replace_page_content(out, out[i], composer.out, local[0])
        if len(local) > 1:
            out.insert_pdf(composer.out, from_page=local[1], to_page=local[-1], start_at=i + 1)
        page_map[i:i + 1] = [{"record": pno, "part": k} for k in range(len(local))]
    placements: dict[int, fitz.Rect] = {}
    if opts.gutter_mm > 0:
        g = opts.gutter_mm * MM
        book = fitz.open()
        for j in range(out.page_count):
            p = out[j]
            w, h = p.rect.width, p.rect.height
            left = (j % 2 == 0) if opts.duplex else True
            ox = g if left else 0.0
            np_ = book.new_page(width=w + g, height=h)
            dest = fitz.Rect(ox, 0, ox + w, h)
            np_.show_pdf_page(dest, out, j)
            if "source" in page_map[j]:
                placements[j] = dest
            else:
                rec = records[page_map[j]["record"]]
                rec.offset = (ox, 0.0)
                rec.out_size = (w + g, h)
        toc = out.get_toc(simple=False)
        if toc:
            try:
                book.set_toc(toc)
            except Exception:  # pragma: no cover
                pass
        book.set_metadata(out.metadata)
        out = book
    if opts.cover_title:
        first = out[0].rect if out.page_count else fitz.paper_rect("a4")
        cov = out.new_page(0, width=first.width, height=first.height)
        _draw_cover(cov, opts.cover_title, opts.cover_subtitle)
        page_map.insert(0, {"inserted": "cover"})
        placements = {k + 1: v for k, v in placements.items()}
    for j, m in enumerate(page_map):
        if "record" in m:
            rec = records[m["record"]]
            if m["part"] == 0:
                rec.output_pages = [0] * rec.parts
            rec.output_pages[m["part"]] = j
    return out, page_map, placements


def _draw_cover(page, title: str, subtitle: str | None) -> None:
    W, H = page.rect.width, page.rect.height
    page.insert_textbox(fitz.Rect(0.12 * W, 0.30 * H, 0.88 * W, 0.45 * H), title, fontname="hebo",
                        fontsize=min(30, W / 18), align=fitz.TEXT_ALIGN_LEFT)
    if subtitle:
        page.insert_textbox(fitz.Rect(0.12 * W, 0.46 * H, 0.88 * W, 0.60 * H), subtitle, fontname="helv",
                            fontsize=min(14, W / 40), color=(0.25, 0.25, 0.25))


# ============================================================================ previews
def make_previews(src, out, records: dict[int, PageRecord], spec: PatchSpec, out_dir: Path, *,
                  dpi: int = PREVIEW_DPI) -> list[str]:
    """Per patch: a BEFORE/AFTER crop; per page: a side-by-side of the whole page(s)."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    by_page = spec.by_page()
    for pno, rec in records.items():
        f = out_dir / f"page{pno:03d}_side_by_side.png"
        side_by_side(src, pno, out, rec.output_pages, dpi=dpi).save(f)
        written.append(str(f))
        W, H = rec.size
        ox, oy = rec.offset
        for p in by_page.get(pno, []):
            if p.kind == "box":
                r = fitz.Rect(p.target_rect)
                before = fitz.Rect(max(0, r.x0 - 60), max(0, r.y0 - 24), min(W, r.x1 + 60), min(H, r.y1 + 24))
                L = rec.layer_of(((r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2))
                after = rec.transform(before, L.dy if L else 0.0, L.scaled if L else False)
                part = L.part if L else 0
            else:
                y0, y1 = p.slice_y
                before = fitz.Rect(0, max(0, y0 - 28), W, min(H, y1 + 28))
                strip_zones = [(part, r) for part, r in rec.zones if r.width > 0.5 * W] or \
                    [(0, fitz.Rect(0, y0, W, y1))]
                # the strip that replaced this band: the zone closest to the band's top
                part, z = min(strip_zones, key=lambda pr: abs(pr[1].y0 - y0) + 1000 * pr[0])
                after = fitz.Rect(0, max(0, z.y0 - 28), W, min(H, z.y1 + 28))
            after = fitz.Rect(after.x0 + ox, after.y0 + oy, after.x1 + ox, after.y1 + oy)
            img = compare_image(src, pno, before, out, rec.output_pages[part], after, p, dpi=dpi)
            f = out_dir / f"page{pno:03d}_{p.id}_before_after.png"
            img.save(f)
            written.append(str(f))
    return written


def side_by_side(src, pno: int, out_doc, out_indexes: Sequence[int], dpi: int = PREVIEW_DPI):
    sp = src[pno - 1].rect
    ow = max(out_doc[i].rect.width for i in out_indexes)
    gap = 16
    n = len(out_indexes)
    d = fitz.open()
    pg = d.new_page(width=sp.width + n * ow + (n + 2) * gap, height=sp.height + 2 * gap + 6)
    labels = ["BEFORE"] + ["AFTER" if i == 0 else f"AFTER (continued {i})" for i in range(n)]
    x = gap
    for i in range(n + 1):
        if i == 0:
            r = fitz.Rect(x, gap + 6, x + sp.width, gap + 6 + sp.height)
            pg.show_pdf_page(r, src, pno - 1)
        else:
            orect = out_doc[out_indexes[i - 1]].rect
            r = fitz.Rect(x, gap + 6, x + orect.width, gap + 6 + orect.height)
            pg.show_pdf_page(r, out_doc, out_indexes[i - 1])
        pg.insert_text((x, gap), labels[i], fontname="hebo", fontsize=9,
                       color=(0.6, 0.1, 0.1) if i == 0 else (0.05, 0.45, 0.2))
        sh = pg.new_shape()
        sh.draw_rect(r)
        sh.finish(color=(0.6, 0.6, 0.6), width=0.5)
        sh.commit()
        x = r.x1 + gap
    return pg.get_pixmap(dpi=dpi)


def compare_image(src, pno: int, before, out_doc, out_index: int, after, p: Patch, dpi: int = PREVIEW_DPI):
    gap = 18
    w = max(before.width, after.width)
    h = before.height + after.height + 3 * gap
    d = fitz.open()
    pg = d.new_page(width=w + 8, height=h)
    pg.insert_text((4, gap - 5), f"BEFORE  ·  page {pno}  ·  {p.id}  ({p.mode})", fontname="hebo", fontsize=7.5,
                   color=(0.6, 0.1, 0.1))
    pg.show_pdf_page(fitz.Rect(4, gap, 4 + before.width, gap + before.height), src, pno - 1, clip=before)
    y2 = gap + before.height + 2 * gap
    pg.insert_text((4, y2 - 5), "AFTER", fontname="hebo", fontsize=7.5, color=(0.05, 0.45, 0.2))
    pg.show_pdf_page(fitz.Rect(4, y2, 4 + after.width, y2 + after.height), out_doc, out_index, clip=after)
    sh = pg.new_shape()
    sh.draw_rect(fitz.Rect(4, gap, 4 + before.width, gap + before.height))
    sh.draw_rect(fitz.Rect(4, y2, 4 + after.width, y2 + after.height))
    sh.finish(color=(0.6, 0.6, 0.6), width=0.4)
    sh.commit()
    return pg.get_pixmap(dpi=dpi)


# ============================================================================ the pipeline
def check_spec(input_pdf, spec_source, *, preflight: bool = False, chrome: str | None = None,
               katex_dir=None) -> dict:
    """Schema + geometry validation (and, with `preflight`, the Chrome/KaTeX layout pre-flight)."""
    data = load_spec_data(spec_source)
    srep = validate_spec_data(data)
    res: dict = {"ok": False, "problems": list(srep.problems), "warnings": list(srep.warnings), "removed": {}}
    if srep.spec is None:
        return res
    spec = srep.spec
    src = open_pdf(input_pdf)
    try:
        geos = {pno: analyze_page(src, pno) for pno in spec.by_page() if pno <= src.page_count}
        g = validate_geometry(spec, src, geos)
        res["problems"] += g.problems
        res["warnings"] += g.warnings
        res["removed"] = g.removed
        if preflight and not res["problems"]:
            work = Path(tempfile.mkdtemp(prefix="surgical-pdf-check-"))
            try:
                specs = frag_specs(spec.patches, geos, spec.defaults)
                kdir = find_katex(katex_dir)
                fr = render_fragments(specs, Chrome(chrome), work, kdir, print_pdf=False,
                                      katex_scale=float(spec.defaults.get("katex_scale") or 1.0))
                res["problems"] += fr.problems
                res["warnings"] += fr.warnings
                res["preflight"] = _katex_summary(fr)
            except (ApplyError, RenderError) as exc:
                res["problems"].append(str(exc))
            finally:
                shutil.rmtree(work, ignore_errors=True)
    finally:
        src.close()
    res["ok"] = not res["problems"]
    res["patches"] = len(spec.patches)
    return res


def _katex_summary(fr: FragRender) -> dict:
    kat = fr.report
    return {"fragments": len(fr.results), "formulas": kat.get("total", 0),
            "katex_errors": len(kat.get("errors", [])), "katex_error_nodes": kat.get("katexErrorNodes", 0),
            "raw_leaks": len(kat.get("rawLeaks", [])), "katex_version": kat.get("katexVersion"),
            "min_box_scale": min([r.k for r in fr.results.values() if r.spec.kind == "box"] or [1.0])}


def apply_patches(input_pdf, spec_source, output_pdf=None, opts: Options | None = None, log=print) -> dict:
    """Apply a PatchSpec to `input_pdf` and verify the result.  Returns the build report.

    Raises :class:`ApplyError` when nothing could be written (invalid spec, geometry problems,
    pre-flight failures -- unless ``allow_problems``)."""
    t0 = time.time()
    opts = opts or Options()
    input_pdf = Path(input_pdf)
    output_pdf = Path(output_pdf or opts.output or input_pdf.with_name(input_pdf.stem + ".patched.pdf"))
    if output_pdf.resolve() == input_pdf.resolve():
        raise ApplyError("the output must not overwrite the input PDF")
    if opts.edit_marker not in ("none", "bar"):
        raise ApplyError("edit_marker must be 'none' or 'bar'")
    if opts.gutter_mm < 0 or opts.gutter_mm > 60:
        raise ApplyError("gutter_mm must be within 0..60")
    try:
        spec = spec_source if isinstance(spec_source, PatchSpec) else load_spec(spec_source)
    except SpecError as exc:
        raise ApplyError(str(exc)) from exc
    sha_before = sha256_file(input_pdf)
    src = open_pdf(input_pdf)
    work = Path(opts.work_dir) if opts.work_dir else Path(tempfile.mkdtemp(prefix="surgical-pdf-"))
    work.mkdir(parents=True, exist_ok=True)
    try:
        by_page = spec.by_page()
        log(f"[1/6] {len(spec.patches)} patch(es) on {len(by_page)} page(s) of {input_pdf.name} "
            f"({src.page_count} pages)")
        geos = {pno: analyze_page(src, pno) for pno in by_page if pno <= src.page_count}
        g = validate_geometry(spec, src, geos)
        problems, warns = list(g.problems), list(g.warnings)
        log(f"[2/6] geometry: {len(problems)} problem(s), {len(warns)} warning(s)")
        for m in problems[:40]:
            log(f"   PROBLEM {m}")
        for m in warns[:20]:
            log(f"   warning {m}")
        report: dict = {"tool": "surgical-pdf", "version": __version__,
                        "built": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
                        "input": str(input_pdf), "output": str(output_pdf), "patches": len(spec.patches),
                        "options": {"gutter_mm": opts.gutter_mm, "duplex": opts.duplex,
                                    "edit_marker": opts.edit_marker, "cover": bool(opts.cover_title),
                                    "allow_shrink": opts.allow_shrink},
                        "source_sha256_before": sha_before, "problems": problems, "warnings": warns}
        if problems and not opts.allow_problems:
            report["result"] = "FAILED"
            raise ApplyError(f"{len(problems)} geometry problem(s) -- nothing written:\n  " + "\n  ".join(problems[:20]))
        try:
            specs = frag_specs(spec.patches, geos, spec.defaults)
        except ApplyError as exc:
            raise ApplyError(f"markup problem: {exc}") from exc
        chrome = Chrome(opts.chrome)
        if specs and not chrome.available():
            raise ApplyError("no Chrome/Chromium found: install one or set CHROME_PATH")
        kdir = find_katex(opts.katex_dir)
        if specs and needs_katex(specs) and kdir is None:
            raise ApplyError("the patches contain math but KaTeX is not installed: run `surgical-pdf fetch-katex`")
        fr = render_fragments(specs, chrome, work, kdir, print_pdf=not opts.check_only,
                              katex_scale=float(spec.defaults.get("katex_scale") or 1.0))
        problems += fr.problems
        warns += fr.warnings
        report["preflight"] = _katex_summary(fr)
        log(f"[3/6] fragments: {len(specs)} typeset, {report['preflight']['formulas']} formula(s), "
            f"{report['preflight']['katex_errors']} KaTeX error(s), {report['preflight']['raw_leaks']} raw leak(s), "
            f"min box scale {report['preflight']['min_box_scale']:.2f}")
        for m in fr.problems[:30]:
            log(f"   PROBLEM {m}")
        if opts.check_only or (problems and not opts.allow_problems):
            report["result"] = "CHECKED" if not problems else "FAILED"
            if problems and not opts.allow_problems:
                raise ApplyError(f"{len(problems)} problem(s) -- nothing written:\n  " + "\n  ".join(problems[:20]))
            return report

        # ---- compose
        fills = {}
        for p in spec.patches:
            if p.kind == "box":
                fills[p.id] = p.fill or background_fill(src, geos[p.page], fitz.Rect(p.target_rect))
        composer = Composer(src, fr.doc, edit_marker=opts.edit_marker, continuation_label=opts.continuation_label)
        records: dict[int, PageRecord] = {}
        for pno, plist in by_page.items():
            records[pno] = composer.compose(geos[pno], plist, fr.results, fills, allow_shrink=opts.allow_shrink)
        cont = sum(r.parts - 1 for r in records.values())
        shrunk = {pno: r.shrink for pno, r in records.items() if r.shrink < 1}
        log(f"[4/6] composed {len(records)} page(s): +{cont} continuation page(s), {len(shrunk)} shrunk page(s)")
        for pno, r in records.items():
            for note in r.notes:
                log(f"   note page {pno}: {note}")

        # ---- assemble and save
        out, page_map, placements = assemble(input_pdf, composer, records, opts)
        output_pdf.parent.mkdir(parents=True, exist_ok=True)
        tmp = output_pdf.with_name(output_pdf.name + ".tmp")
        out.save(str(tmp), garbage=3, deflate=True)
        out.close()
        os.replace(tmp, output_pdf)
        log(f"[5/6] wrote {output_pdf} ({output_pdf.stat().st_size / 1e3:.0f} kB, {len(page_map)} pages)")

        # ---- verify the file that was written
        out = open_pdf(output_pdf)
        ver: VerifyResult = verify_records(src, out, list(records.values()), page_map,
                                           gutter_placements=placements, forbidden=spec.forbidden_regexes(),
                                           dpi=opts.pixel_dpi)
        out.close()
        problems += ver.problems
        s = ver.summary
        log(f"[6/6] verification: untouched pages verbatim {s['untouched_verbatim']}/{s['untouched_total']}; "
            f"kept glyphs {s['kept_glyphs_checked']} checked, {s['kept_missing']} missing, {s['unexpected']} "
            f"unexpected; pixel clusters outside patches: {s['pixel_clusters']}")
        for m in ver.problems[:20]:
            log(f"   PROBLEM {m}")
        sha_after = sha256_file(input_pdf)
        if sha_after != sha_before:
            problems.append("the source PDF changed during the build!")
        manifest = {"tool": "surgical-pdf", "version": __version__,
                    "source": {"sha256": sha_before, "pages": src.page_count},
                    "output": {"sha256": sha256_file(output_pdf), "pages": len(page_map)},
                    "options": report["options"], "forbidden_patterns": list(spec.forbidden_patterns),
                    "page_map": page_map,
                    "gutter_placements": {str(k): rect_list(v, 4) for k, v in placements.items()},
                    "pages": [r.as_json() for r in records.values()]}
        mpath = Path(opts.manifest_path) if opts.manifest_path else Path(str(output_pdf) + MANIFEST_SUFFIX)
        mpath.write_text(_json(manifest), encoding="utf-8")
        report.update({
            "result": "OK" if not problems else "PROBLEMS",
            "problems": problems, "warnings": warns, "manifest": str(mpath),
            "output_pages": len(page_map), "continuation_pages": cont, "shrunk_pages": shrunk,
            "verification": ver.summary, "pages": ver.pages,
            "modes": dict(collections.Counter(p.mode for p in spec.patches)),
            "source_sha256_after": sha_after, "output_sha256": manifest["output"]["sha256"],
        })
        if opts.previews_dir:
            pdoc = open_pdf(output_pdf)
            try:
                report["previews"] = make_previews(src, pdoc, records, spec, Path(opts.previews_dir),
                                                   dpi=opts.preview_dpi)
            finally:
                pdoc.close()
        report["seconds"] = round(time.time() - t0, 2)
        if opts.report_path:
            Path(opts.report_path).write_text(_json(report), encoding="utf-8")
        log(f"{'OK' if not problems else 'FINISHED WITH PROBLEMS'} in {report['seconds']:.1f} s")
        return report
    finally:
        src.close()
        if not opts.keep_work and not opts.work_dir:
            shutil.rmtree(work, ignore_errors=True)


def _json(d: dict) -> str:
    import json
    return json.dumps(d, ensure_ascii=False, indent=1, default=str)
