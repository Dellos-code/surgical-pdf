"""Integrity & verification engine.

A patched page is described by a :class:`PageRecord`: which regions ("layers") of the source page
were reproduced on which output page, shifted by how much, whether the page shrink applied, and
which regions ("zones") belong to the replacements.  Everything outside the zones must be the
source, untouched.  Three independent checks prove it:

* :func:`verify_pixels` -- the expected page is rebuilt from the *source* PDF and the layers alone,
  then both are rasterised and compared pixel by pixel; any cluster of differing pixels outside the
  declared zones is a regression.
* :func:`verify_integrity` -- every kept glyph of the source is on the output page exactly where
  the record puts it (with a font + glyph-id fallback for glyphs whose text label changes), no
  removed glyph survived, and nothing new appeared outside the zones.
* :func:`verbatim_check` -- every page that was not patched is the original page: its content
  stream byte for byte (or, when pages were re-placed with a binding gutter, one form XObject whose
  stream is the original's byte for byte).

:func:`verify_documents` runs all of them from a source PDF, a patched PDF and the manifest that
``apply`` writes next to its output.
"""
from __future__ import annotations

import collections
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from collections.abc import Iterable, Sequence

import numpy as np
import pymupdf as fitz

from .geometry import ZERO_WIDTH, PageGeo, analyze_page, iter_chars, open_pdf, rect_list

MANIFEST_SUFFIX = ".surgical.json"
PIXEL_DPI = 110
PIXEL_THRESHOLD = 56
PIXEL_MIN_CLUSTER = 10


# ============================================================================ page records
@dataclass
class Layer:
    """A region of the source page reproduced on composed page ``part``."""

    part: int
    src: fitz.Rect
    dy: float = 0.0
    scaled: bool = True
    kind: str = "piece"            # piece | fixed | rule

    def as_json(self) -> dict:
        return {"part": self.part, "src": rect_list(self.src, 3), "dy": round(self.dy, 4),
                "scaled": self.scaled, "kind": self.kind}

    @classmethod
    def from_json(cls, d: dict) -> Layer:
        return cls(part=int(d["part"]), src=fitz.Rect(d["src"]), dy=float(d["dy"]), scaled=bool(d["scaled"]),
                   kind=str(d.get("kind", "piece")))


@dataclass
class PageRecord:
    """How one source page became one or more composed pages."""

    source_page: int                       # 1-based
    size: tuple                            # (W, H) of the composed page (= source page)
    parts: int = 1
    shrink: float = 1.0
    origin: tuple = (0.0, 0.0)             # fixed point of the shrink
    layers: list = field(default_factory=list)
    zones: list = field(default_factory=list)          # [(part, Rect)] replacement areas (composed coords)
    decorations: list = field(default_factory=list)    # [(part, Rect)] marker bars, continuation footers
    removed: list = field(default_factory=list)        # source-space rects whose glyphs were removed
    patches: list = field(default_factory=list)        # patch ids
    output_pages: list = field(default_factory=list)   # 0-based output page indices, one per part
    offset: tuple = (0.0, 0.0)                         # where the composed page sits on the output page
    out_size: tuple | None = None                      # output page size (None: same as `size`)
    notes: list = field(default_factory=list)

    # ---- geometry
    def transform(self, r: fitz.Rect, dy: float, scaled: bool) -> fitz.Rect:
        q = fitz.Rect(r.x0, r.y0 + dy, r.x1, r.y1 + dy)
        if scaled and self.shrink != 1.0:
            s, (cx, cy) = self.shrink, self.origin
            q = fitz.Rect(cx + (q.x0 - cx) * s, cy + (q.y0 - cy) * s, cx + (q.x1 - cx) * s, cy + (q.y1 - cy) * s)
        return q

    def transform_point(self, x: float, y: float, dy: float, scaled: bool) -> tuple[float, float]:
        y += dy
        if scaled and self.shrink != 1.0:
            s, (cx, cy) = self.shrink, self.origin
            x, y = cx + (x - cx) * s, cy + (y - cy) * s
        return x, y

    def layer_dest(self, layer: Layer) -> fitz.Rect:
        return self.transform(layer.src, layer.dy, layer.scaled)

    def is_removed(self, pt: tuple[float, float]) -> bool:
        x, y = pt
        return any(r.x0 <= x <= r.x1 and r.y0 <= y <= r.y1 for r in self.removed)

    def layer_of(self, pt: tuple[float, float]) -> Layer | None:
        """The layer that reproduces the source point `pt` (half-open containment, first match)."""
        x, y = pt
        for L in self.layers:
            if L.kind != "rule" and L.src.x0 <= x < L.src.x1 and L.src.y0 <= y < L.src.y1:
                return L
        return None

    def assign(self, pt: tuple[float, float]) -> Layer | str | None:
        """'removed', the layer that carries `pt`, or None (not reproduced anywhere)."""
        if self.is_removed(pt):
            return "removed"
        return self.layer_of(pt)

    # ---- (de)serialisation
    def as_json(self) -> dict:
        return {
            "source_page": self.source_page, "size": [round(v, 3) for v in self.size], "parts": self.parts,
            "shrink": self.shrink, "origin": [round(v, 3) for v in self.origin],
            "layers": [L.as_json() for L in self.layers],
            "zones": [[p, rect_list(r, 3)] for p, r in self.zones],
            "decorations": [[p, rect_list(r, 3)] for p, r in self.decorations],
            "removed": [rect_list(r, 3) for r in self.removed],
            "patches": list(self.patches), "output_pages": list(self.output_pages),
            "offset": [round(v, 3) for v in self.offset],
            "out_size": [round(v, 3) for v in self.out_size] if self.out_size else None,
            "notes": list(self.notes),
        }

    @classmethod
    def from_json(cls, d: dict) -> PageRecord:
        return cls(source_page=int(d["source_page"]), size=tuple(d["size"]), parts=int(d["parts"]),
                   shrink=float(d["shrink"]), origin=tuple(d["origin"]),
                   layers=[Layer.from_json(x) for x in d["layers"]],
                   zones=[(int(p), fitz.Rect(r)) for p, r in d["zones"]],
                   decorations=[(int(p), fitz.Rect(r)) for p, r in d["decorations"]],
                   removed=[fitz.Rect(r) for r in d["removed"]], patches=list(d.get("patches", [])),
                   output_pages=list(d.get("output_pages", [])), offset=tuple(d.get("offset", (0, 0))),
                   out_size=tuple(d["out_size"]) if d.get("out_size") else None, notes=list(d.get("notes", [])))


# ============================================================================ pixel verification
def _gray(page, z: float) -> np.ndarray:
    pix = page.get_pixmap(matrix=fitz.Matrix(z, z), colorspace=fitz.csGRAY, alpha=False)
    return np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.stride)[:, :pix.width].astype(np.int16)


def expected_page(src, rec: PageRecord, part: int):
    """The expected output page: the source page placed layer by layer, nothing else."""
    W, H = rec.out_size or rec.size
    ox, oy = rec.offset
    doc = fitz.open()
    ep = doc.new_page(width=W, height=H)
    for L in rec.layers:
        if L.part != part or L.src.is_empty:
            continue
        d = rec.layer_dest(L)
        ep.show_pdf_page(fitz.Rect(d.x0 + ox, d.y0 + oy, d.x1 + ox, d.y1 + oy), src, rec.source_page - 1, clip=L.src)
    return doc


def _clusters(bad: np.ndarray, z: float, min_cluster: int) -> list[tuple[list[float], int]]:
    from scipy import ndimage
    lab, _n = ndimage.label(ndimage.binary_dilation(bad, iterations=2))
    out = []
    for k, sl in enumerate(ndimage.find_objects(lab), 1):
        if sl is None:
            continue
        cnt = int((bad[sl] & (lab[sl] == k)).sum())
        if cnt >= min_cluster:
            out.append(([round(sl[1].start / z, 1), round(sl[0].start / z, 1),
                         round(sl[1].stop / z, 1), round(sl[0].stop / z, 1)], cnt))
    return out


def verify_pixels(src, out, rec: PageRecord, *, dpi: int = PIXEL_DPI, threshold: int = PIXEL_THRESHOLD,
                  min_cluster: int = PIXEL_MIN_CLUSTER) -> list[dict]:
    """Differing pixel clusters outside the declared zones, per output page.

    Returns ``[{"part", "output_page", "rect" (output-page pt), "pixels"}]`` -- empty means every
    reproduced region of the source renders identically on the output."""
    z = dpi / 72
    ox, oy = rec.offset
    found = []
    # moved content may never overlap the fixed surround (frame rules, margins, footer): the
    # expected image is built from the same layers, so this is checked on the plan itself
    for part in range(rec.parts):
        fixed = [rec.layer_dest(L) for L in rec.layers if L.part == part and L.kind in ("fixed", "rule")]
        for L in rec.layers:
            if L.part != part or L.kind != "piece":
                continue
            d = rec.layer_dest(L)
            for f in fixed:
                q = d & f
                if not q.is_empty and q.width > 0.05 and q.height > 0.05:
                    found.append({"part": part, "output_page": rec.output_pages[part],
                                  "rect": [round(v, 2) for v in q], "pixels": -1,
                                  "why": "moved content overlaps the fixed frame/margin/footer region"})
    for part in range(rec.parts):
        exp = expected_page(src, rec, part)
        a = _gray(exp[0], z)
        b = _gray(out[rec.output_pages[part]], z)
        if a.shape != b.shape:
            found.append({"part": part, "output_page": rec.output_pages[part], "rect": None,
                          "pixels": -1, "why": f"page size differs: {a.shape} vs {b.shape}"})
            continue
        mask = np.zeros(a.shape, bool)

        def mark(r: fitz.Rect, value: bool, grow: float = 0.0, mask=mask) -> None:
            y0, y1 = max(0, int((r.y0 + oy - grow) * z)), max(0, int((r.y1 + oy + grow) * z) + 1)
            x0, x1 = max(0, int((r.x0 + ox - grow) * z)), max(0, int((r.x1 + ox + grow) * z) + 1)
            mask[y0:y1, x0:x1] = value

        for L in rec.layers:
            if L.part == part:
                mark(rec.layer_dest(L), True)
        for p, r in rec.zones:
            if p == part:
                mark(r, False, 1.5)
        for p, r in rec.decorations:
            if p == part:
                mark(r, False, 1.0)
        bad = (np.abs(a - b) > threshold) & mask
        if bad.any():
            for rect, cnt in _clusters(bad, z, min_cluster):
                found.append({"part": part, "output_page": rec.output_pages[part],
                              "rect": rect, "pixels": cnt})
    return found


def page_diff_regions(page_a, page_b, *, dpi: int = PIXEL_DPI, threshold: int = PIXEL_THRESHOLD,
                      min_cluster: int = PIXEL_MIN_CLUSTER) -> list[dict]:
    """Plain full-page visual diff (no record): where do two pages render differently?"""
    z = dpi / 72
    a, b = _gray(page_a, z), _gray(page_b, z)
    if a.shape != b.shape:
        return [{"rect": None, "pixels": -1, "why": "page sizes differ"}]
    bad = np.abs(a - b) > threshold
    return [{"rect": r, "pixels": n} for r, n in _clusters(bad, z, min_cluster)] if bad.any() else []


# ============================================================================ glyph integrity
def _trace(page) -> Iterable[tuple[str, int, tuple, tuple, str]]:
    """(font without subset tag, glyph id, centre, origin, char) of every glyph drawn on a page."""
    for sp in page.get_texttrace():
        font = sp["font"].split("+", 1)[-1]
        for ch in sp["chars"]:
            b = fitz.Rect(ch[3])
            yield font, ch[1], ((b.x0 + b.x1) / 2, (b.y0 + b.y1) / 2), ch[2], chr(ch[0]) if ch[0] >= 0 else ""


def verify_integrity(src, out, rec: PageRecord, geo: PageGeo | None = None, *, tol: float = 0.6) -> dict:
    """Every kept glyph of the source page is on the output page where the record puts it; no
    removed glyph survived; nothing appeared outside the replacement zones."""
    geo = geo or analyze_page(src, rec.source_page)
    ox, oy = rec.offset
    expected: dict[int, list] = collections.defaultdict(list)
    unplaced, removed = 0, 0
    examples: list[str] = []
    for g in geo.glyphs:
        if g.space:
            continue
        where = rec.assign(g.center)
        if where == "removed":
            removed += 1
            continue
        if where is None:
            unplaced += 1
            if len(examples) < 6:
                examples.append(f"source glyph {g.c!r}@({g.origin[0]:.1f},{g.origin[1]:.1f}) is not reproduced")
            continue
        x, y = rec.transform_point(g.origin[0], g.origin[1], where.dy, where.scaled)
        expected[where.part].append((g.c, x + ox, y + oy))

    src_trace = None                       # part -> [(char, x, y)] from the raw glyph trace

    def in_source_trace(part: int, c: str, x: float, y: float) -> bool:
        """Text extraction drops near-duplicate glyphs depending on their order (stacked pieces of a
        tall fence ...), so a source glyph can look 'new' after an edit.  The raw trace decides."""
        nonlocal src_trace
        if src_trace is None:
            src_trace = collections.defaultdict(list)
            for _f, _gid, ctr, org, ch in _trace(src[rec.source_page - 1]):
                L = rec.assign(ctr)
                if isinstance(L, Layer):
                    xx, yy = rec.transform_point(org[0], org[1], L.dy, L.scaled)
                    src_trace[L.part].append((ch, xx + ox, yy + oy))
        return any(cc == c and abs(xx - x) <= tol and abs(yy - y) <= tol for cc, xx, yy in src_trace[part])

    src_ids = None                         # part -> [(font, gid, x, y)]

    def same_glyph(part: int, x: float, y: float, composed: list) -> bool:
        """A glyph whose *text label* changed although the drawn glyph did not (fonts that map one
        glyph to several characters, or none): only the same glyph id of the same font at the
        same spot counts."""
        nonlocal src_ids
        if src_ids is None:
            src_ids = collections.defaultdict(list)
            for font, gid, ctr, org, _ch in _trace(src[rec.source_page - 1]):
                L = rec.assign(ctr)
                if isinstance(L, Layer):
                    xx, yy = rec.transform_point(org[0], org[1], L.dy, L.scaled)
                    src_ids[L.part].append((font, gid, xx + ox, yy + oy))
        want = {(f, gid) for f, gid, xx, yy in src_ids[part] if abs(xx - x) <= 0.3 and abs(yy - y) <= 0.3}
        return any((f, gid) in want and abs(org[0] - x) <= 0.3 and abs(org[1] - y) <= 0.3
                   for f, gid, _ctr, org, _c in composed)

    missing = relabelled = unexpected = 0
    shift_zone = [(p, fitz.Rect(r.x0 - 1 + ox, r.y0 - 3 + oy, r.x1 + 1 + ox, r.y1 + 3 + oy)) for p, r in rec.zones]
    deco = [(p, fitz.Rect(r.x0 - 1 + ox, r.y0 - 1 + oy, r.x1 + 1 + ox, r.y1 + 1 + oy)) for p, r in rec.decorations]
    for part in range(rec.parts):
        page = out[rec.output_pages[part]]
        got = [(c["c"], c["origin"][0], c["origin"][1], fitz.Rect(c["bbox"]))
               for _b, _l, _s, c in iter_chars(page) if c["c"].strip(ZERO_WIDTH + " \t\n\r\f\v\u00a0")]
        index = collections.defaultdict(list)
        for k, (c, _x, y, _b) in enumerate(got):
            index[(c, round(y))].append(k)
        used: set[int] = set()
        composed = None
        for c, x, y in expected.get(part, []):
            found = None
            for yy in (round(y), round(y) - 1, round(y) + 1):
                for k in index.get((c, yy), []):
                    if k not in used and abs(got[k][1] - x) <= tol and abs(got[k][2] - y) <= tol:
                        found = k
                        break
                if found is not None:
                    break
            if found is not None:
                used.add(found)
                continue
            if composed is None:
                composed = list(_trace(page))
            if same_glyph(part, x, y, composed):
                relabelled += 1
                continue
            missing += 1
            if len(examples) < 10:
                examples.append(f"missing {c!r}@({x:.1f},{y:.1f}) part {part}")
        zones = [r for p, r in shift_zone + deco if p == part]
        for k, (c, x, y, b) in enumerate(got):
            if k in used:
                continue
            pt = fitz.Point((b.x0 + b.x1) / 2, (b.y0 + b.y1) / 2)
            if any(z.contains(pt) for z in zones):
                continue
            if in_source_trace(part, c, x, y):
                continue
            unexpected += 1
            if len(examples) < 14:
                examples.append(f"unexpected {c!r}@({x:.1f},{y:.1f}) part {part}")
    total = sum(len(v) for v in expected.values())
    return {"kept_expected": total, "kept_missing": missing + unplaced, "unplaced": unplaced,
            "unexpected": unexpected, "removed": removed, "relabelled": relabelled, "examples": examples}


# ============================================================================ untouched pages
def verbatim_check(out, out_index: int, src, src_index: int, placement: fitz.Rect | None = None) -> str | None:
    """None when output page `out_index` is source page `src_index`, byte for byte.

    Without `placement` the page's own content stream must equal the source's.  With `placement`
    (pages re-placed on bigger sheets), the page must consist of exactly one form XObject placed
    at `placement` whose single inner form is the source content stream byte for byte."""
    page, sp = out[out_index], src[src_index]
    if placement is None:
        if abs(page.rect.width - sp.rect.width) > 0.01 or abs(page.rect.height - sp.rect.height) > 0.01:
            return f"page size {rect_list(page.rect)} != {rect_list(sp.rect)}"
        if page.rotation != sp.rotation:
            return f"rotation {page.rotation} != {sp.rotation}"
        if page.read_contents() != sp.read_contents():
            return "the content stream differs from the original"
        return None
    cont = page.read_contents().strip()
    if not re.fullmatch(rb"q\s*/[^\s/]+\s+Do\s*Q", cont):
        return f"unexpected page content {cont[:60]!r}"
    xos = page.get_xobjects()
    outer = [x for x in xos if x[2] == 0]
    if len(outer) != 1:
        return f"{len(outer)} top-level forms"
    xref, _name, _inv, bbox = outer[0]
    r = fitz.Rect(bbox)
    if max(abs(r.x0 - placement.x0), abs(r.y0 - placement.y0), abs(r.x1 - placement.x1),
           abs(r.y1 - placement.y1)) > 0.05:
        return f"placed at {rect_list(r)} instead of {rect_list(placement)}"
    inner = [x for x in xos if x[2] == xref]
    if len(inner) != 1:
        return f"{len(inner)} inner forms"
    if out.xref_stream(inner[0][0]) != sp.read_contents():
        return "the content stream differs from the original"
    return None


def frame_like_lines(page, outer: fitz.Rect, zone: float = 12.0) -> int:
    """Long thin dark rules lying within `zone` pt of a frame's edges (the frame and any duplicate)."""
    n = 0
    for d in page.get_drawings():
        r = d["rect"]
        col = d.get("fill") or d.get("color")
        if col is None or max(col[:3] if len(col) >= 3 else col) > 0.35:
            continue
        if r.height < 2 and r.width > 0.8 * outer.width and (
                abs(r.y0 - outer.y0) < zone or abs(r.y1 - outer.y1) < zone):
            n += 1
        elif r.width < 2 and r.height > 0.8 * outer.height and (
                abs(r.x0 - outer.x0) < zone or abs(r.x1 - outer.x1) < zone):
            n += 1
    return n


def text_leaks(doc, regexes: Sequence[re.Pattern], pages: Iterable[int] | None = None) -> list[str]:
    """Matches of forbidden patterns in the extracted text of `pages` (default: all)."""
    hits = []
    for i in (pages if pages is not None else range(doc.page_count)):
        t = doc[i].get_text()
        for rx in regexes:
            for m in rx.finditer(t):
                hits.append(f"page {i + 1}: {m.group(0)!r} matches {rx.pattern!r}")
    return hits


# ============================================================================ whole documents
def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class VerifyResult:
    ok: bool
    problems: list
    pages: list                    # per output page summaries
    summary: dict

    def as_json(self) -> dict:
        return {"ok": self.ok, "problems": self.problems, "summary": self.summary, "pages": self.pages}


def verify_records(src, out, records: Sequence[PageRecord], page_map: Sequence[Any], *,
                   gutter_placements: dict | None = None, forbidden: Sequence[re.Pattern] = (),
                   dpi: int = PIXEL_DPI) -> VerifyResult:
    """Run every check.  `page_map[j]` describes output page j: ``{"source": i}`` (untouched copy of
    0-based source page i), ``{"record": k, "part": p}`` (part p of records[k]) or ``{"inserted": what}``."""
    problems: list[str] = []
    pages: list[dict] = []
    untouched_total = untouched_ok = 0
    gutter_placements = gutter_placements or {}
    for j, m in enumerate(page_map):
        if "source" in m:
            untouched_total += 1
            why = verbatim_check(out, j, src, int(m["source"]), gutter_placements.get(j))
            pages.append({"output_page": j + 1, "kind": "untouched", "source_page": int(m["source"]) + 1,
                          "verbatim": why is None, **({"why": why} if why else {})})
            if why is None:
                untouched_ok += 1
            else:
                problems.append(f"output page {j + 1} (source page {int(m['source']) + 1}) is not a verbatim "
                                f"copy of the original: {why}")
    totals = collections.Counter()
    for rec in records:
        geo = analyze_page(src, rec.source_page)
        integ = verify_integrity(src, out, rec, geo)
        pix = verify_pixels(src, out, rec, dpi=dpi)
        for k in ("kept_expected", "kept_missing", "unexpected", "removed", "relabelled"):
            totals[k] += integ[k]
        totals["pixel_clusters"] += len(pix)
        pages.append({"kind": "patched", "source_page": rec.source_page,
                      "output_pages": [i + 1 for i in rec.output_pages], "patches": rec.patches,
                      "shrink": rec.shrink, "integrity": integ, "pixel_diffs": pix})
        if integ["kept_missing"] or integ["unexpected"]:
            problems.append(f"source page {rec.source_page}: integrity failed: {integ['kept_missing']} kept "
                            f"glyph(s) missing, {integ['unexpected']} unexpected: {integ['examples'][:6]}")
        if pix:
            problems.append(f"source page {rec.source_page}: kept content renders differently from the "
                            f"original in {len(pix)} place(s): {[(d['part'], d['rect']) for d in pix[:8]]}")
    leaks = []
    for rec in records:                    # only text the patches added counts
        for rx in forbidden:
            n_src = len(rx.findall(src[rec.source_page - 1].get_text()))
            got = [m.group(0) for j in rec.output_pages for m in rx.finditer(out[j].get_text())]
            if len(got) > n_src:
                leaks.append(f"source page {rec.source_page}: {got[:3]} match {rx.pattern!r} "
                             f"({len(got)}x, the original page has {n_src}x)")
    if leaks:
        problems.append(f"{len(leaks)} forbidden pattern match(es) in the output text: {leaks[:8]}")
    summary = {"output_pages": out.page_count, "untouched_total": untouched_total, "untouched_verbatim": untouched_ok,
               "patched_source_pages": len(records), "kept_glyphs_checked": totals["kept_expected"],
               "kept_missing": totals["kept_missing"], "unexpected": totals["unexpected"],
               "removed_glyphs": totals["removed"], "relabelled": totals["relabelled"],
               "pixel_clusters": totals["pixel_clusters"], "forbidden_hits": len(leaks)}
    return VerifyResult(ok=not problems, problems=problems, pages=pages, summary=summary)


def manifest_path_for(patched) -> Path:
    return Path(str(patched) + MANIFEST_SUFFIX)


def load_manifest(path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def verify_documents(original, patched, manifest: Any = None, *, dpi: int = PIXEL_DPI) -> VerifyResult:
    """Verify a patched PDF against its original.

    With a manifest (written by ``apply`` as ``<output>.surgical.json``, found automatically) every
    guarantee is checked.  Without one, pages are paired one to one: identical content streams count
    as verbatim, every other page is diffed visually and its changed regions are reported."""
    src = open_pdf(original)
    out = open_pdf(patched)
    if manifest is None and manifest_path_for(patched).exists():
        manifest = manifest_path_for(patched)
    if manifest is not None and not isinstance(manifest, dict):
        manifest = load_manifest(manifest)
    try:
        if manifest is None:
            return _verify_without_manifest(src, out, dpi)
        problems: list[str] = []
        want_src = manifest.get("source", {}).get("sha256")
        if want_src and want_src != sha256_file(original):
            problems.append("the original PDF is not the one the manifest was made from (sha256 differs)")
        want_out = manifest.get("output", {}).get("sha256")
        if want_out and want_out != sha256_file(patched):
            problems.append("the patched PDF changed after it was written (sha256 differs from the manifest)")
        records = [PageRecord.from_json(r) for r in manifest.get("pages", [])]
        placements = {int(k): fitz.Rect(v) for k, v in (manifest.get("gutter_placements") or {}).items()}
        forbidden = [re.compile(p) for p in manifest.get("forbidden_patterns", [])]
        if len(manifest.get("page_map", [])) != out.page_count:
            problems.append(f"the manifest describes {len(manifest.get('page_map', []))} pages, the PDF has "
                            f"{out.page_count}")
            return VerifyResult(False, problems, [], {})
        res = verify_records(src, out, records, manifest["page_map"], gutter_placements=placements,
                             forbidden=forbidden, dpi=dpi)
        res.problems = problems + res.problems
        res.ok = not res.problems
        res.summary["manifest"] = True
        return res
    finally:
        src.close()
        out.close()


def _verify_without_manifest(src, out, dpi: int) -> VerifyResult:
    problems: list[str] = []
    pages: list[dict] = []
    if src.page_count != out.page_count:
        problems.append(f"page counts differ ({src.page_count} vs {out.page_count}) and there is no manifest "
                        "to pair them")
        return VerifyResult(False, problems, [], {"manifest": False})
    same = changed = 0
    for i in range(src.page_count):
        if verbatim_check(out, i, src, i) is None:
            same += 1
            pages.append({"output_page": i + 1, "kind": "identical"})
            continue
        diffs = page_diff_regions(src[i], out[i], dpi=dpi)
        changed += 1
        pages.append({"output_page": i + 1, "kind": "changed", "visual_diffs": diffs})
    summary = {"manifest": False, "pages": src.page_count, "identical_pages": same, "changed_pages": changed}
    if changed:
        problems.append(f"{changed} page(s) differ and no manifest declares where changes are allowed "
                        "(see pages[].visual_diffs)")
    return VerifyResult(ok=not problems, problems=problems, pages=pages, summary=summary)
