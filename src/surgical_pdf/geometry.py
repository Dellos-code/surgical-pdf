"""Page geometry & typography profiling.

Everything here only *reads* a PDF.  The model of a page (:class:`PageGeo`) is what the composer
and the verifier reason about:

* glyphs with their font box (what a redaction tests against) and their accurate ink box,
* text lines (baseline, size, fonts, colour), images and vector drawings,
* an optional page frame (a border drawn around the text area: four separate rules or one stroked
  rectangle); pages without one work just as well,
* an optional footer band (the page-number line below the frame, or below the text on a
  frameless page) that stays put when content moves,
* full-width whitespace bands: the horizontal lines where a cut is safe.

Coordinates are PDF points in the page's unrotated space: x to the right, y down, origin at the
top-left corner.
"""
from __future__ import annotations

import collections
import re
import shutil
import statistics
import subprocess
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Iterable, Sequence

warnings.filterwarnings("ignore", category=FutureWarning)
import pymupdf as fitz  # noqa: E402

TEXT_FLAGS = (fitz.TEXT_PRESERVE_LIGATURES | fitz.TEXT_PRESERVE_WHITESPACE | fitz.TEXT_MEDIABOX_CLIP)
INK_FLAGS = TEXT_FLAGS | fitz.TEXT_ACCURATE_BBOXES

WHITE_HEX = "#FFFFFF"
ZERO_WIDTH = "\u200b\u200c\u200d\u2060\ufeff"
MONO_RE = re.compile(r"mono|courier|consol|code|menlo|typewriter", re.I)
SANS_RE = re.compile(r"sans|arial|helvetica|calibri|verdana|segoe|roboto|open ?sans|inter\b", re.I)
MATH_RE = re.compile(r"math|symbol|cmsy|cmmi|cmex|katex_(?!main)", re.I)


# ----------------------------------------------------------------------------- small helpers
def rect_list(r, nd: int = 2) -> list[float]:
    return [round(float(v), nd) for v in (r[0], r[1], r[2], r[3])] if not isinstance(r, fitz.Rect) else \
        [round(float(v), nd) for v in (r.x0, r.y0, r.x1, r.y1)]


def hex_color(c) -> str | None:
    """PyMuPDF colour (int sRGB or float tuple, gray/RGB/CMYK) -> '#RRGGBB'."""
    if c is None:
        return None
    if isinstance(c, int):
        return f"#{c:06X}"
    if isinstance(c, (tuple, list)):
        if len(c) == 0:
            return None
        if len(c) == 1:
            c = (c[0], c[0], c[0])
        if len(c) == 4:      # CMYK -> RGB (naive)
            k = c[3]
            c = tuple((1 - min(1.0, v + k)) for v in c[:3])
        return "#" + "".join(f"{max(0, min(255, round(v * 255))):02X}" for v in c[:3])
    return None


def rgb(hexstr: str) -> tuple[float, float, float]:
    h = hexstr.lstrip("#")
    return tuple(int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))  # type: ignore[return-value]


def is_light(hexstr: str) -> bool:
    r, g, b = (v * 255 for v in rgb(hexstr))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b > 140


def is_dark(color) -> bool:
    h = hex_color(color)
    if h is None:
        return False
    r, g, b = (v * 255 for v in rgb(h))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b < 110


def parse_rect(value) -> fitz.Rect:
    if isinstance(value, (list, tuple)):
        parts = [float(v) for v in value]
    else:
        parts = [float(v) for v in re.split(r"[,\s]+", str(value).strip()) if v]
    if len(parts) != 4:
        raise ValueError("a rect is x0,y0,x1,y1")
    return fitz.Rect(*parts)


def open_pdf(path) -> fitz.Document:
    doc = fitz.open(str(path))
    if not doc.is_pdf:
        raise ValueError(f"{path} is not a PDF")
    if doc.needs_pass:
        raise ValueError(f"{path} is encrypted (a password is needed)")
    return doc


# ----------------------------------------------------------------------------- page model
@dataclass
class Frame:
    """A border drawn around the text area."""

    outer: fitz.Rect            # outer edge of the rules' ink
    inner: fitz.Rect            # the area inside the rules
    parts: list                   # the drawn rules as rects (ink extents)
    style: str = "rules"          # rules | rect

    @property
    def rules(self) -> list:
        """The four bands between ``outer`` and ``inner``: top, bottom, left, right."""
        o, i = self.outer, self.inner
        return [fitz.Rect(o.x0, o.y0, o.x1, i.y0), fitz.Rect(o.x0, i.y1, o.x1, o.y1),
                fitz.Rect(o.x0, i.y0, i.x0, i.y1), fitz.Rect(i.x1, i.y0, o.x1, i.y1)]

    def as_json(self) -> dict:
        return {"style": self.style, "outer": rect_list(self.outer), "inner": rect_list(self.inner),
                "parts": [rect_list(p) for p in self.parts]}


@dataclass
class Glyph:
    c: str
    box: fitz.Rect       # font box (ascender/descender): what MuPDF redaction tests against
    ink: fitz.Rect       # accurate ink box (empty for white space)
    origin: tuple
    font: str
    size: float
    color: int
    line: int              # index into PageGeo.lines

    @property
    def space(self) -> bool:
        """White space or an invisible format character (zero-width space/joiners, BOM)."""
        return not self.c.strip(ZERO_WIDTH + " \t\n\r\f\v\u00a0")

    @property
    def center(self) -> tuple[float, float]:
        return ((self.box.x0 + self.box.x1) / 2, (self.box.y0 + self.box.y1) / 2)


@dataclass
class Line:
    i: int
    box: fitz.Rect
    ink: fitz.Rect | None
    baseline: float
    size: float
    fonts: list
    color: str
    bold: bool
    text: str
    block: int

    def as_json(self) -> dict:
        return {"i": self.i, "block": self.block, "box": rect_list(self.box),
                "ink": rect_list(self.ink) if self.ink else None,
                "baseline": round(self.baseline, 2), "size": round(self.size, 2),
                "fonts": self.fonts, "color": self.color, "bold": self.bold, "text": self.text}


@dataclass
class Drawing:
    rect: fitz.Rect
    fill: str | None
    stroke: str | None
    kind: str              # highlight | line | path | white

    def as_json(self) -> dict:
        d = {"rect": rect_list(self.rect), "kind": self.kind}
        if self.fill:
            d["fill"] = self.fill
        if self.stroke:
            d["stroke"] = self.stroke
        return d


@dataclass
class PageGeo:
    pno: int                       # 1-based
    rect: fitz.Rect
    rotation: int
    frame: Frame | None
    glyphs: list
    lines: list
    images: list                   # fitz.Rect
    drawings: list                 # Drawing (frame parts excluded)
    gaps: list = field(default_factory=list)    # [(y0, y1)] full-width whitespace bands
    footer: fitz.Rect | None = None

    @property
    def landscape(self) -> bool:
        return self.rect.width > self.rect.height

    @property
    def content_area(self) -> fitz.Rect:
        """Inside of the frame, or the page above its footer band."""
        if self.frame:
            return fitz.Rect(self.frame.inner)
        r = fitz.Rect(self.rect)
        if self.footer is not None:
            r.y1 = self.footer.y0
        return r

    @property
    def footer_area(self) -> fitz.Rect | None:
        return fitz.Rect(self.footer) if self.footer is not None else None

    def obstacles(self, include_frame: bool = False) -> list:
        """Everything with ink: glyph ink boxes, images, visible drawings."""
        out = [g.ink for g in self.glyphs if not g.space and not g.ink.is_empty]
        out += list(self.images)
        out += [d.rect for d in self.drawings if d.kind != "white"]
        if include_frame and self.frame:
            out += list(self.frame.parts)
        return out

    def content_ink(self) -> fitz.Rect | None:
        """Union of all ink inside the content area."""
        area = self.content_area
        r = None
        for o in self.obstacles():
            if not fitz.Rect(o).intersects(area):
                continue
            q = fitz.Rect(o) & area
            r = q if r is None else r | q
        return r

    def text_column(self) -> tuple[float, float]:
        """Horizontal extent of the page's text column (the default width of a slice strip).

        Lines inside the content area give the left edge; the right edge assumes symmetric margins
        (inside the frame, when there is one), so ragged or short lines do not narrow the column."""
        area = self.content_area
        boxes = [ln.box for ln in self.lines if ln.text.strip() and ln.box.intersects(area)]
        if not boxes:
            if self.frame:
                return area.x0 + 0.9, area.x1 - 0.9
            return 0.1 * self.rect.width, 0.9 * self.rect.width
        x0, x1 = min(b.x0 for b in boxes), max(b.x1 for b in boxes)
        x1 = max(x1, area.x0 + area.x1 - x0)
        if self.frame:
            x0, x1 = max(x0, area.x0 + 0.9), min(x1, area.x1 - 0.9)
        return x0, x1

    def bottom_limit(self, clearance: float = 4.0) -> float:
        """Lowest y content may reach after a slice grows (before shrinking or continuing)."""
        ink = self.content_ink()
        if self.frame:
            limit = self.frame.inner.y1 - clearance
        else:
            top_margin = ink.y0 if ink is not None else 0.08 * self.rect.height
            limit = self.rect.height - max(18.0, top_margin)
            if self.footer is not None:
                limit = min(limit, self.footer.y0 - clearance)
        if ink is not None:
            limit = max(limit, ink.y1)
        return limit


# ----------------------------------------------------------------------------- frame detection
def _thin(r: fitz.Rect, horizontal: bool, max_t: float) -> bool:
    return (r.height <= max_t) if horizontal else (r.width <= max_t)


def detect_frame(page) -> Frame | None:
    """A page border: four long thin dark rules near the page edges (filled rects or stroked
    lines), or one stroked rectangle near the page edges.  ``None`` when the page has neither."""
    W, H = page.rect.width, page.rect.height
    mx, my = 0.16 * W, 0.16 * H
    top = bottom = left = right = None
    rect_frame = None
    for d in page.get_drawings():
        r = fitz.Rect(d["rect"])
        fill, stroke = d.get("fill"), d.get("color")
        lw = float(d.get("width") or 0)
        items = d.get("items") or []
        if stroke is not None and is_dark(stroke) and lw > 0 and len(items) == 1 and items[0][0] == "re" \
                and fill is None:
            if (r.width >= 0.6 * W and r.height >= 0.6 * H and r.x0 < mx and r.y0 < my
                    and r.x1 > W - mx and r.y1 > H - my and lw <= 4):
                ink = fitz.Rect(r.x0 - lw / 2, r.y0 - lw / 2, r.x1 + lw / 2, r.y1 + lw / 2)
                inner = fitz.Rect(r.x0 + lw / 2, r.y0 + lw / 2, r.x1 - lw / 2, r.y1 - lw / 2)
                parts = [fitz.Rect(ink.x0, ink.y0, ink.x1, inner.y0), fitz.Rect(ink.x0, inner.y1, ink.x1, ink.y1),
                         fitz.Rect(ink.x0, inner.y0, inner.x0, inner.y1), fitz.Rect(inner.x1, inner.y0, ink.x1, inner.y1)]
                rect_frame = Frame(outer=ink, inner=inner, parts=parts, style="rect")
            continue
        if fill is not None and is_dark(fill) and stroke is None:
            q = r
        elif stroke is not None and is_dark(stroke) and fill is None and lw > 0 and all(
                it[0] == "l" for it in items) and len(items) == 1:
            q = fitz.Rect(r.x0 - lw / 2, r.y0 - lw / 2, r.x1 + lw / 2, r.y1 + lw / 2)
        else:
            continue
        horiz = _thin(q, True, 3.0) and q.width >= 0.6 * W
        vert = _thin(q, False, 3.0) and q.height >= 0.6 * H
        if horiz and q.y1 < my:
            top = q
        elif horiz and q.y0 > H - my:
            bottom = q
        elif vert and q.x1 < mx:
            left = q
        elif vert and q.x0 > W - mx:
            right = q
    if top and bottom and left and right:
        outer = fitz.Rect(top) | bottom | left | right
        inner = fitz.Rect(left.x1, top.y1, right.x0, bottom.y0)
        if inner.width > 0.5 * W and inner.height > 0.5 * H:
            return Frame(outer=outer, inner=inner, parts=[top, bottom, left, right], style="rules")
    return rect_frame


# ----------------------------------------------------------------------------- text / images / drawings
def iter_chars(page, flags=TEXT_FLAGS):
    for bi, b in enumerate(page.get_text("rawdict", flags=flags)["blocks"]):
        if b.get("type") != 0:
            continue
        for ln in b["lines"]:
            for s in ln["spans"]:
                for c in s["chars"]:
                    yield bi, ln, s, c


def page_glyphs(page) -> tuple[list, list]:
    """Glyphs (font box + accurate ink box) and text lines of a page."""
    plain = list(iter_chars(page, TEXT_FLAGS))
    # the accurate pass drops some white space, so pair the two passes by (char, origin)
    ink_of: dict[tuple, list] = collections.defaultdict(list)
    for _bi, _l, _s, c in iter_chars(page, INK_FLAGS):
        ink_of[(c["c"], round(c["origin"][0], 1), round(c["origin"][1], 1))].append(fitz.Rect(c["bbox"]))
    glyphs: list[Glyph] = []
    lines: list[Line] = []
    line_key: dict[int, int] = {}
    for bi, ln, s, c in plain:
        lid = id(ln)
        if lid not in line_key:
            line_key[lid] = len(lines)
            stext = {id(sp): "".join(ch["c"] for ch in sp["chars"]) for sp in ln["spans"]}
            spans = [sp for sp in ln["spans"] if stext[id(sp)].strip()] or ln["spans"]
            big = max(spans, key=lambda sp: sp["size"])
            fonts = list(dict.fromkeys(sp["font"] for sp in spans))
            lines.append(Line(i=len(lines), box=fitz.Rect(ln["bbox"]), ink=None,
                              baseline=float(big["origin"][1]), size=float(big["size"]),
                              fonts=fonts, color=hex_color(big["color"]) or "#000000",
                              bold=bool(big["flags"] & 16) or "bold" in big["font"].lower(),
                              text="".join(stext[id(sp)] for sp in ln["spans"]).strip(), block=bi))
        li = line_key[lid]
        box = fitz.Rect(c["bbox"])
        if not c["c"].strip():
            ink = fitz.Rect()
        else:
            cands = ink_of.get((c["c"], round(c["origin"][0], 1), round(c["origin"][1], 1)))
            ink = cands.pop(0) if cands else fitz.Rect(box)
        g = Glyph(c=c["c"], box=box, ink=ink, origin=(float(c["origin"][0]), float(c["origin"][1])),
                  font=s["font"], size=float(s["size"]), color=int(s["color"]), line=li)
        glyphs.append(g)
        if not g.space and not ink.is_empty:
            line = lines[li]
            line.ink = fitz.Rect(ink) if line.ink is None else line.ink | ink
    return glyphs, lines


def page_images(page) -> list:
    out = []
    for info in page.get_image_info():
        r = fitz.Rect(info["bbox"])
        if not r.is_empty and r.width > 0.5 and r.height > 0.5:
            out.append(r & page.rect)
    return out


def page_drawings(page, frame: Frame | None) -> list:
    frame_parts = [fitz.Rect(p) for p in frame.parts] if frame else []
    frame_outer = frame.outer if frame else None
    out = []
    for d in page.get_drawings():
        r = fitz.Rect(d["rect"])
        w = float(d.get("width") or 0)
        if d.get("color") is not None and w > 0:
            r = fitz.Rect(r.x0 - w / 2, r.y0 - w / 2, r.x1 + w / 2, r.y1 + w / 2)
        if any(abs(r.x0 - p.x0) < 0.05 and abs(r.y0 - p.y0) < 0.05 and abs(r.x1 - p.x1) < 0.05
               and abs(r.y1 - p.y1) < 0.05 for p in frame_parts):
            continue
        if frame is not None and frame.style == "rect" and frame_outer is not None and \
                max(abs(r.x0 - frame_outer.x0), abs(r.y0 - frame_outer.y0), abs(r.x1 - frame_outer.x1),
                    abs(r.y1 - frame_outer.y1)) < 0.05:
            continue
        if r.is_empty and r.width < 0.01 and r.height < 0.01:
            continue
        fill, stroke = hex_color(d.get("fill")), hex_color(d.get("color"))
        if fill == WHITE_HEX and stroke is None:
            kind = "white"
        elif fill and stroke is None and r.height <= 40 and fill != "#000000":
            kind = "highlight" if is_light(fill) else "path"
        elif r.height <= 2.0 or r.width <= 2.0:
            kind = "line"
        else:
            kind = "path"
        clipped = r & page.rect
        out.append(Drawing(rect=clipped if not clipped.is_empty else r, fill=fill, stroke=stroke, kind=kind))
    return out


def whitespace_gaps(geo: PageGeo, min_height: float = 0.6, area: fitz.Rect | None = None) -> list:
    """Horizontal bands of `area` (default: the content area) that no ink touches across the
    full page width."""
    area = area or geo.content_area
    ivs = sorted((max(area.y0, o.y0), min(area.y1, o.y1)) for o in geo.obstacles()
                 if o.y1 > area.y0 and o.y0 < area.y1)
    gaps: list[tuple[float, float]] = []
    cur = area.y0
    for a, b in ivs:
        if a > cur + min_height:
            gaps.append((round(cur, 2), round(a, 2)))
        cur = max(cur, b)
    if area.y1 > cur + min_height:
        gaps.append((round(cur, 2), round(area.y1, 2)))
    return gaps


def detect_footer(geo: PageGeo) -> fitz.Rect | None:
    """The band holding the page number / running footer.

    Framed page: everything below the frame.  Frameless page: the last whitespace gap in the
    bottom 15 % of the page, when at most two short text lines lie below it."""
    W, H = geo.rect.width, geo.rect.height
    if geo.frame:
        return fitz.Rect(0, geo.frame.outer.y1 + 0.15, W, H)
    page_area = fitz.Rect(geo.rect)
    gaps = whitespace_gaps(geo, min_height=6.0, area=page_area)
    for a, b in reversed(gaps):
        if b >= H - 0.5:                      # the empty bottom margin itself
            continue
        if b < 0.85 * H:
            break
        below = [ln for ln in geo.lines if ln.text and ln.ink is not None and ln.ink.y0 >= b - 0.5]
        above = [ln for ln in geo.lines if ln.text and ln.ink is not None and ln.ink.y1 <= a + 0.5]
        if not below or not above or len({round(ln.baseline) for ln in below}) > 2:
            break
        if any(ln.box.width > 0.6 * W for ln in below):
            break
        img_below = [r for r in geo.images if r.y1 > b]
        if img_below:
            break
        return fitz.Rect(0, round(max((a + b) / 2, b - 12.0), 2), W, H)
    return None


def analyze_page(doc, pno: int) -> PageGeo:
    """`pno` is 1-based."""
    page = doc[pno - 1]
    frame = detect_frame(page)
    glyphs, lines = page_glyphs(page)
    geo = PageGeo(pno=pno, rect=fitz.Rect(page.rect), rotation=page.rotation, frame=frame,
                  glyphs=glyphs, lines=lines, images=page_images(page),
                  drawings=page_drawings(page, frame))
    geo.footer = detect_footer(geo)
    geo.gaps = whitespace_gaps(geo)
    return geo


# ----------------------------------------------------------------------------- geometry queries
def glyphs_inside(geo: PageGeo, rect) -> list:
    """Glyphs whose font-box centre lies inside `rect` (these are the ones a box patch removes)."""
    r = fitz.Rect(rect)
    return [g for g in geo.glyphs if r.contains(fitz.Point(*g.center))]


def glyphs_in_band(geo: PageGeo, y0: float, y1: float, x0: float = -1e9, x1: float = 1e9) -> list:
    return [g for g in geo.glyphs if y0 <= g.center[1] <= y1 and x0 <= g.center[0] < x1]


def cut_collisions(geo: PageGeo, y: float, tol: float = 0.25, x0: float = -1e9, x1: float = 1e9) -> list[str]:
    """Things whose ink a horizontal cut at `y` (between x0 and x1) would slice through."""
    out = []
    for g in geo.glyphs:
        if g.space or g.ink.is_empty or g.ink.x1 < x0 or g.ink.x0 > x1:
            continue
        if g.ink.y0 + tol < y < g.ink.y1 - tol:
            out.append((f"line «{geo.lines[g.line].text[:40]}»",
                        f"glyph {g.c!r} of line «{geo.lines[g.line].text[:40]}» ink y={g.ink.y0:.2f}..{g.ink.y1:.2f}"))
    for r in geo.images:
        if r.y0 + tol < y < r.y1 - tol and r.x1 > x0 and r.x0 < x1:
            out.append((f"image {rect_list(r)}", f"image {rect_list(r)}"))
    for d in geo.drawings:
        if d.kind == "white" or d.rect.x1 < x0 or d.rect.x0 > x1:
            continue
        if d.rect.y0 + tol < y < d.rect.y1 - tol:
            out.append((f"drawing {rect_list(d.rect)}", f"drawing ({d.kind}) {rect_list(d.rect)}"))
    seen, uniq = set(), []
    for key, msg in out:            # one message per text line is enough
        if key not in seen:
            seen.add(key)
            uniq.append(msg)
    return uniq


def box_partial_cuts(geo: PageGeo, rect, tol: float = 0.35) -> list[str]:
    """Kept things (centre outside `rect`) whose ink `rect` would partly paint over."""
    r = fitz.Rect(rect)
    out = []
    for g in geo.glyphs:
        if g.space or g.ink.is_empty or r.contains(fitz.Point(*g.center)):
            continue
        q = g.ink & r
        if not q.is_empty and q.width > tol and q.height > tol:
            out.append(f"glyph {g.c!r} (line «{geo.lines[g.line].text[:40]}») ink {rect_list(g.ink)}")
    for im in geo.images:
        q = im & r
        if not q.is_empty and q.width > tol and q.height > tol and not r.contains(im):
            out.append(f"image {rect_list(im)} only partly inside (its pixels under the box are painted over)")
    return out


def search_hits(page, needles: Iterable[str]) -> list[dict]:
    out = []
    for n in needles:
        if n:
            out.append({"text": n, "rects": [rect_list(h) for h in page.search_for(n)]})
    return out


def page_json(geo: PageGeo, page=None, search: Sequence[str] = ()) -> dict:
    ink = geo.content_ink()
    d = {
        "page": geo.pno,
        "page_size": [round(geo.rect.width, 2), round(geo.rect.height, 2)],
        "rotation": geo.rotation,
        "landscape": geo.landscape,
        "frame": geo.frame.as_json() if geo.frame else None,
        "content_area": rect_list(geo.content_area),
        "content_ink": rect_list(ink) if ink else None,
        "footer_area": rect_list(geo.footer) if geo.footer else None,
        "text_column": [round(v, 2) for v in geo.text_column()],
        "safe_cut_gaps": [[a, b] for a, b in geo.gaps],
        "lines": [ln.as_json() for ln in geo.lines if ln.text],
        "images": [rect_list(r) for r in geo.images],
        "drawings": [d.as_json() for d in geo.drawings if d.kind != "white"],
    }
    if page is not None and search:
        d["search"] = search_hits(page, search)
    return d


def glyph_report(geo: PageGeo, rect) -> dict:
    """Every glyph a box at `rect` would remove, the style runs, and what it would cut through."""
    inside = glyphs_inside(geo, rect)
    runs, run, key = [], [], None
    for g in inside + [None]:
        k = None if g is None else (g.line, g.font, round(g.size, 2), hex_color(g.color))
        if g is not None and g.space and key is not None and k[0] == key[0]:
            run.append(g)
            continue
        if k != key and run:
            runs.append({"line": key[0], "font": key[1], "size": key[2], "color": key[3],
                         "x": [round(min(q.box.x0 for q in run), 2), round(max(q.box.x1 for q in run), 2)],
                         "baseline": round(run[0].origin[1], 2), "text": "".join(q.c for q in run)})
            run = []
        key = k
        if g is not None:
            run.append(g)
    return {
        "rect": rect_list(fitz.Rect(rect)),
        "text": "".join(g.c for g in inside),
        "glyphs": [{"c": g.c, "box": rect_list(g.box), "ink": rect_list(g.ink) if not g.space else None,
                    "font": g.font, "size": round(g.size, 2), "color": hex_color(g.color),
                    "baseline": round(g.origin[1], 2)} for g in inside],
        "runs": runs,
        "partial_cuts": box_partial_cuts(geo, rect),
        "drawings": [d.as_json() for d in geo.drawings if d.rect.intersects(fitz.Rect(rect)) and d.kind != "white"],
        "images": [rect_list(im) for im in geo.images if im.intersects(fitz.Rect(rect))],
    }


# ----------------------------------------------------------------------------- coordinate-grid guides
HIGHLIGHT_COLORS = [(0.86, 0.08, 0.24), (0.55, 0.0, 0.8), (0.95, 0.45, 0.0), (0.0, 0.45, 0.85),
                    (0.75, 0.0, 0.45), (0.1, 0.55, 0.1), (0.5, 0.3, 0.0), (0.0, 0.55, 0.55)]
GRID = (0.25, 0.55, 0.95)
GAP_GREEN = (0.0, 0.62, 0.25)


def _label(page, x: float, y: float, text: str, size: float = 5.5, color=(0.15, 0.15, 0.15),
           align: str = "left") -> None:
    w = fitz.get_text_length(text, fontname="helv", fontsize=size)
    if align == "right":
        x -= w
    elif align == "center":
        x -= w / 2
    page.insert_text((x, y), text, fontname="helv", fontsize=size, color=color)


def draw_guide(src, geo: PageGeo, highlights: Sequence[dict] = (), clip=None, *, step: float = 10.0,
               label_x: float = 40.0, label_y: float = 20.0, grid_x: float = 40.0, grid_y: float = 20.0,
               margin: float = 30.0, show_blocks: bool = True, unit: float = 1.0):
    """A one-page PDF: the page (or `clip` of it) with x/y rulers, a faint grid, the safe
    horizontal cut zones (green bars in the margins), dashed text-block outlines with block IDs,
    and optional labelled highlight rects (``[{"label": str, "rects": [[x0,y0,x1,y1], ...]}]``)."""
    clip = fitz.Rect(clip) if clip is not None else fitz.Rect(geo.rect)
    W, H = clip.width, clip.height
    out = fitz.open()
    pg = out.new_page(width=W + 2 * margin, height=H + 2 * margin)
    ox, oy = margin - clip.x0, margin - clip.y0

    def P(x, y):
        return fitz.Point(x + ox, y + oy)

    sh = pg.new_shape()
    y = (int(clip.y0 // grid_y) + 1) * grid_y
    while y < clip.y1:
        sh.draw_line(P(clip.x0, y), P(clip.x1, y))
        y += grid_y
    x = (int(clip.x0 // grid_x) + 1) * grid_x
    while x < clip.x1:
        sh.draw_line(P(x, clip.y0), P(x, clip.y1))
        x += grid_x
    sh.finish(color=GRID, width=0.3 * unit, stroke_opacity=0.45)
    sh.commit()
    pg.show_pdf_page(fitz.Rect(margin, margin, margin + W, margin + H), src, geo.pno - 1, clip=clip)

    sh = pg.new_shape()
    t = (int(clip.y0 // step) + 1) * step
    while t < clip.y1:
        major = abs(t / label_y - round(t / label_y)) < 1e-6
        ln = (7 if major else 3.5) * unit
        sh.draw_line(P(clip.x0 - ln, t), P(clip.x0, t))
        sh.draw_line(P(clip.x1, t), P(clip.x1 + ln, t))
        t += step
    t = (int(clip.x0 // step) + 1) * step
    while t < clip.x1:
        major = abs(t / label_x - round(t / label_x)) < 1e-6
        ln = (7 if major else 3.5) * unit
        sh.draw_line(P(t, clip.y0 - ln), P(t, clip.y0))
        sh.draw_line(P(t, clip.y1), P(t, clip.y1 + ln))
        t += step
    sh.finish(color=(0.1, 0.1, 0.1), width=0.35 * unit)
    sh.commit()
    fs = (5.2 if margin >= 28 else 4.6) * unit
    t = (int(clip.y0 // label_y) + 1) * label_y
    while t < clip.y1:
        _label(pg, ox + clip.x0 - 8 * unit, t + oy + fs * 0.35, f"{t:g}", fs, align="right")
        _label(pg, ox + clip.x1 + 8 * unit, t + oy + fs * 0.35, f"{t:g}", fs)
        t += label_y
    t = (int(clip.x0 // label_x) + 1) * label_x
    while t < clip.x1:
        _label(pg, t + ox, oy + clip.y0 - 9 * unit, f"{t:g}", fs, align="center")
        _label(pg, t + ox, oy + clip.y1 + 9 * unit + fs, f"{t:g}", fs, align="center")
        t += label_x

    sh = pg.new_shape()
    drew = False
    for a, b in geo.gaps:
        if b < clip.y0 or a > clip.y1 or b - a < 0.6:
            continue
        a2, b2 = max(a, clip.y0), min(b, clip.y1)
        sh.draw_rect(fitz.Rect(ox + clip.x0 - margin + 2 * unit, a2 + oy, ox + clip.x0 - margin + 7 * unit, b2 + oy))
        sh.draw_rect(fitz.Rect(ox + clip.x1 + margin - 7 * unit, a2 + oy, ox + clip.x1 + margin - 2 * unit, b2 + oy))
        drew = True
    if drew:
        sh.finish(color=None, fill=GAP_GREEN, fill_opacity=0.75)
        sh.commit()

    if show_blocks:
        blocks: dict[int, fitz.Rect] = {}
        for ln in geo.lines:
            if ln.text:
                blocks[ln.block] = fitz.Rect(ln.box) if ln.block not in blocks else blocks[ln.block] | ln.box
        vis = {bi: r for bi, r in blocks.items() if r.intersects(clip)}
        if vis:
            sh = pg.new_shape()
            for r in vis.values():
                sh.draw_rect(fitz.Rect(r.x0 + ox, r.y0 + oy, r.x1 + ox, r.y1 + oy))
            sh.finish(color=(0.55, 0.55, 0.55), width=0.3, dashes="[1.2 1.2] 0", stroke_opacity=0.8)
            sh.commit()
            for bi, r in vis.items():
                _label(pg, r.x1 + ox + 0.8, r.y0 + oy + 3.6, f"b{bi}", 3.6, color=(0.45, 0.45, 0.45))

    for k, h in enumerate(highlights):
        col = HIGHLIGHT_COLORS[k % len(HIGHLIGHT_COLORS)]
        rects = [fitz.Rect(r) for r in h.get("rects", [])]
        rects = [r for r in rects if r.intersects(clip)]
        if not rects:
            continue
        sh = pg.new_shape()
        for r in rects:
            sh.draw_rect(fitz.Rect(r.x0 + ox - 0.8 * unit, r.y0 + oy - 0.8 * unit, r.x1 + ox + 0.8 * unit,
                                   r.y1 + oy + 0.8 * unit))
        sh.finish(color=col, width=0.9 * unit, fill=col, fill_opacity=0.10)
        sh.commit()
        label = str(h.get("label") or "")
        if label:
            _label(pg, ox + clip.x1 + 1.5 * unit, rects[0].y0 + oy + 4.2 * unit, label[:24], 4.4 * unit, color=col)
    return out


def render_guide_png(src, geo: PageGeo, out_png, *, highlights: Sequence[dict] = (), crop=None,
                     dpi: int | None = None, step: float | None = None) -> Path:
    """Write a coordinate-grid guide PNG of a page (or of a zoomed `crop` with a finer grid)."""
    out_png = Path(out_png)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    if crop is None:
        doc = draw_guide(src, geo, highlights)
        doc[0].get_pixmap(dpi=dpi or 150).save(out_png)
        return out_png
    rect = parse_rect(crop) & geo.rect
    if rect.is_empty:
        raise ValueError(f"crop {rect_list(fitz.Rect(crop))} is outside the page")
    span = max(rect.width, rect.height)
    unit = max(0.08, min(1.0, span / 160.0))
    step = step if step and step > 0 else (5.0 if span < 200 else 10.0)
    doc = draw_guide(src, geo, highlights, clip=rect, step=step / 2 if step >= 4 else step,
                     label_x=step * 2, label_y=step * 2, grid_x=step * 2, grid_y=step * 2,
                     margin=22 * unit, show_blocks=False, unit=unit)
    doc[0].get_pixmap(dpi=dpi or 300).save(out_png)
    return out_png


# ----------------------------------------------------------------------------- whole-document profile
def system_font(name: str) -> str | None:
    if not shutil.which("fc-match"):
        return None
    try:
        return subprocess.run(["fc-match", name], capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:  # pragma: no cover
        return None


def font_class(name: str) -> str:
    if MONO_RE.search(name):
        return "mono"
    if MATH_RE.search(name):
        return "math"
    if SANS_RE.search(name):
        return "sans"
    return "serif"


def profile(doc, max_pages: int | None = None) -> dict:
    """Typography & layout profile of a whole document."""
    fonts = collections.Counter()
    sizes = collections.defaultdict(collections.Counter)
    colors = collections.Counter()
    fills = collections.Counter()
    pitch = collections.defaultdict(collections.Counter)
    frames = collections.Counter()
    page_sizes = collections.Counter()
    rotations = collections.Counter()
    x0s, x1s, y0s, y1s = [], [], [], []
    n = doc.page_count if max_pages is None else min(doc.page_count, max_pages)
    for i in range(n):
        page = doc[i]
        page_sizes[(round(page.rect.width, 1), round(page.rect.height, 1))] += 1
        rotations[page.rotation] += 1
        fr = detect_frame(page)
        frames[f"{fr.style} {rect_list(fr.outer, 1)}" if fr else "none"] += 1
        d = page.get_text("dict", flags=TEXT_FLAGS)
        for b in d["blocks"]:
            if b.get("type") != 0:
                continue
            ys = collections.defaultdict(list)
            for ln in b["lines"]:
                spans = [s for s in ln["spans"] if s["text"].strip()]
                for s in spans:
                    k = len(s["text"].strip())
                    fonts[s["font"]] += k
                    sizes[s["font"]][round(s["size"], 1)] += k
                    colors[hex_color(s["color"])] += k
                    x0s.append(s["bbox"][0])
                    x1s.append(s["bbox"][2])
                    y0s.append(s["bbox"][1])
                    y1s.append(s["bbox"][3])
                if spans:
                    cls = font_class(spans[0]["font"])
                    if all(font_class(s["font"]) == cls for s in spans):
                        ys[(cls, round(spans[0]["size"], 1))].append(spans[0]["origin"][1])
            for (cls, size), vals in ys.items():
                vals = sorted(set(round(y, 2) for y in vals))
                for a, b2 in zip(vals, vals[1:]):
                    if 0.9 * size < b2 - a < 2.6 * size:
                        pitch[cls][round(b2 - a, 1)] += 1
        for dr in page.get_drawings():
            f = hex_color(dr.get("fill"))
            if f and dr["rect"].height < 30 and dr["rect"].width > 5 and f not in ("#000000", WHITE_HEX):
                fills[f] += 1

    def pct(a, q):
        a = sorted(a)
        return round(a[min(len(a) - 1, max(0, int(q / 100 * len(a))))], 1) if a else None

    def median_of(counter):
        vals = list(counter.elements())
        return round(statistics.median(vals), 2) if vals else None

    body_font = next((f for f, _ in fonts.most_common() if font_class(f) not in ("math",)), None)
    body_size = sizes[body_font].most_common(1)[0][0] if body_font else None
    classes = collections.Counter()
    for f, k in fonts.items():
        classes[font_class(f)] += k
    return {
        "pages": doc.page_count,
        "pages_profiled": n,
        "page_sizes": {f"{w}x{h}": k for (w, h), k in page_sizes.items()},
        "rotations": {str(k): v for k, v in rotations.items()},
        "frames": {str(k): v for k, v in frames.most_common()},
        "text_extent_pct": {"x0_p1": pct(x0s, 1), "x1_p99": pct(x1s, 99), "y0_p1": pct(y0s, 1),
                            "y1_p99": pct(y1s, 99)},
        "body_font": body_font,
        "body_size": body_size,
        "font_classes": dict(classes.most_common()),
        "fonts_by_chars": [{"font": f, "class": font_class(f), "chars": k,
                            "sizes": [[s, c] for s, c in sizes[f].most_common(4)]}
                           for f, k in fonts.most_common(14)],
        "line_pitch_pt": {cls: {"median": median_of(c), "top": c.most_common(5)} for cls, c in pitch.items()},
        "text_colors": colors.most_common(10),
        "highlight_fills": fills.most_common(10),
    }


def format_profile(p: dict) -> str:
    out = [f"pages: {p['pages']}  sizes: {p['page_sizes']}  rotations: {p['rotations']}",
           f"frames: {p['frames']}",
           f"text extent (1st/99th pct): {p['text_extent_pct']}",
           f"body font: {p['body_font']} @ {p['body_size']} pt;  classes: {p['font_classes']}",
           "fonts (chars, top sizes):"]
    for f in p["fonts_by_chars"][:9]:
        out.append(f"   {f['font']:<32} {f['class']:<5} {f['chars']:>7}  {f['sizes']}")
    out.append(f"line pitch: { {k: v['median'] for k, v in p['line_pitch_pt'].items()} }")
    out.append(f"text colours: {p['text_colors'][:8]}")
    if p["highlight_fills"]:
        out.append(f"highlight fills: {p['highlight_fills'][:8]}")
    return "\n".join(out)


# ----------------------------------------------------------------------------- one-call inspection
def parse_pages(selection, page_count: int) -> list[int]:
    """1-based page numbers from ``"1,3-5"`` / ``[1, 3]`` / ``None`` (none) / ``"all"``."""
    if selection is None or selection == "" or selection == []:
        return []
    if isinstance(selection, int):
        selection = [selection]
    if isinstance(selection, str):
        if selection.strip().lower() == "all":
            return list(range(1, page_count + 1))
        out: list[int] = []
        for part in re.split(r"[,\s]+", selection.strip()):
            if not part:
                continue
            if "-" in part:
                a, b = part.split("-", 1)
                lo, hi = int(a), int(b or page_count)
                out.extend(range(lo, hi + 1))
            else:
                out.append(int(part))
        selection = out
    pages = sorted({int(p) for p in selection})
    bad = [p for p in pages if not 1 <= p <= page_count]
    if bad:
        raise ValueError(f"page(s) {bad} outside 1..{page_count}")
    return pages


def inspect_document(path, pages=None, *, search: Sequence[str] = (), rect=None,
                     max_profile_pages: int | None = 400) -> dict:
    """Document profile plus, for each selected page, its full geometry (and, with `rect`, the
    glyphs a box there would remove).  This is what an agent reads before writing patches."""
    doc = open_pdf(path)
    try:
        sel = parse_pages(pages, doc.page_count)
        res = {"file": str(path), "profile": profile(doc, max_profile_pages), "pages": []}
        for pno in sel:
            geo = analyze_page(doc, pno)
            d = page_json(geo, doc[pno - 1], search)
            if rect is not None:
                d["box_report"] = glyph_report(geo, parse_rect(rect))
            res["pages"].append(d)
        return res
    finally:
        doc.close()


def format_page(d: dict, max_lines: int = 400) -> str:
    fr = d["frame"]
    out = [f"--- page {d['page']}  size {d['page_size']}  rotation {d['rotation']}"
           f"{'  landscape' if d['landscape'] else ''}",
           f"frame: {fr['style'] + ' outer ' + str(fr['outer']) + ' inner ' + str(fr['inner']) if fr else 'none'}",
           f"content area {d['content_area']}  ink {d['content_ink']}  footer {d['footer_area']}  "
           f"text column {d['text_column']}",
           f"safe cut gaps (y0..y1, >= 0.6 pt): {len(d['safe_cut_gaps'])}"]
    out.append("   " + "  ".join(f"{a:g}-{b:g}" for a, b in d["safe_cut_gaps"][:60]))
    out.append("lines (id  y-ink  x-range  font size colour  text):")
    for ln in d["lines"][:max_lines]:
        r = ln["ink"] or ln["box"]
        out.append(f"  b{ln['block']}.{ln['i']:<4} {r[1]:7.2f}-{r[3]:<7.2f} {r[0]:6.1f}..{r[2]:<6.1f} "
                   f"{','.join(ln['fonts'])[:24]:<24} {ln['size']:5.2f} {ln['color']}  {ln['text'][:80]}")
    if d["images"]:
        out.append(f"images: {d['images']}")
    if d["drawings"]:
        out.append(f"drawings: {len(d['drawings'])} ({', '.join(sorted({x['kind'] for x in d['drawings']}))})")
    for s in d.get("search", []):
        out.append(f"search {s['text']!r}: {s['rects']}")
    if "box_report" in d:
        b = d["box_report"]
        n = sum(1 for g in b["glyphs"] if g["ink"] is not None)
        out.append(f"box {b['rect']} removes {n} glyph(s): {b['text'].strip()!r}")
        for r in b["runs"]:
            out.append(f"   run {r['text']!r} font {r['font']} {r['size']} {r['color']} baseline {r['baseline']}")
        for c in b["partial_cuts"]:
            out.append(f"   PARTIAL CUT {c}")
    return "\n".join(out)
