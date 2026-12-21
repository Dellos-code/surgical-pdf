"""PatchSpec v1: the declarative description of a set of surgical edits.

A PatchSpec is a JSON object::

    {
      "version": 1,
      "forbidden_patterns": ["TODO", "(?i)draft"],      # optional regexes
      "patches": [
        {"id": "fix-sign", "page": 1, "mode": "box_replace",
         "target_rect": [72, 300, 380, 326], "content": "$r_{k+1} = r_k - \\\\alpha_k A p_k$"}
      ]
    }

Coordinates are PDF points in the page's own space: x to the right, y down, origin at the
top-left corner of the page (the same space PyMuPDF uses).  This module is pure Python: it does
not import PyMuPDF, so a spec can be validated anywhere.  Geometry checks against a real page
(cut lines through text, boxes cutting kept glyphs, ...) live in :mod:`surgical_pdf.composer`.
"""
from __future__ import annotations

import difflib
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from collections.abc import Iterable, Mapping

SPEC_VERSION = 1

MODES = ("box_replace", "slice_replace", "figure_replace")
STYLES = ("body_prose", "bullet_item", "formula_inline", "formula_display", "code_block", "table",
          "figure", "heading", "caption")
ALIGNS = ("left", "center", "right", "justify")
VALIGNS = ("baseline", "top", "middle", "bottom")

TOP_KEYS = ("version", "patches", "forbidden_patterns", "defaults", "description")
DEFAULT_KEYS = ("font_family", "mono_family", "font_pt", "katex_scale", "style")
PATCH_KEYS = ("id", "page", "mode", "target_rect", "slice_y", "x_bounds", "content", "svg", "style",
              "padding_pt", "font_pt", "font_family", "line_height", "align", "valign", "css", "fill",
              "nudge_pt", "erase_extra", "baseline_y", "note")
REQUIRED_KEYS = ("id", "page", "mode")

ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")
HEX_RE = re.compile(r"#[0-9A-Fa-f]{6}")

Rect = tuple  # (x0, y0, x1, y1) floats


class SpecError(ValueError):
    """A PatchSpec (or one patch of it) is invalid."""


@dataclass
class Patch:
    """One validated patch.  Rects are plain ``(x0, y0, x1, y1)`` tuples."""

    id: str
    page: int                                   # 1-based page number
    mode: str
    target_rect: Rect | None = None
    slice_y: tuple | None = None
    x_bounds: tuple | None = None
    content: str = ""
    svg: str | None = None
    style: str = "body_prose"
    padding: tuple = (0.0, 0.0, 0.0, 0.0)       # top, right, bottom, left (pt)
    font_pt: float | None = None
    font_family: str | None = None
    line_height: float | str | None = None
    align: str | None = None
    valign: str | None = None
    css: str | None = None
    fill: str | None = None
    nudge: tuple = (0.0, 0.0)                   # dx, dy (pt) added to the automatic placement
    erase_extra: list = field(default_factory=list)
    baseline_y: float | None = None
    note: str = ""

    @property
    def kind(self) -> str:
        """``'box'`` or ``'slice'`` (``figure_replace`` follows the geometry it was given)."""
        if self.mode == "box_replace":
            return "box"
        if self.mode == "slice_replace":
            return "slice"
        return "slice" if self.slice_y is not None else "box"

    @property
    def erase_only(self) -> bool:
        return not self.content.strip() and not self.svg

    def to_json(self) -> dict:
        d: dict[str, Any] = {"id": self.id, "page": self.page, "mode": self.mode}
        if self.target_rect is not None:
            d["target_rect"] = list(self.target_rect)
        if self.slice_y is not None:
            d["slice_y"] = list(self.slice_y)
        if self.x_bounds is not None:
            d["x_bounds"] = list(self.x_bounds)
        if self.content:
            d["content"] = self.content
        if self.svg:
            d["svg"] = self.svg
        d["style"] = self.style
        if any(self.padding):
            d["padding_pt"] = list(self.padding)
        for k in ("font_pt", "font_family", "line_height", "align", "valign", "css", "fill", "baseline_y"):
            v = getattr(self, k)
            if v is not None:
                d[k] = v
        if any(self.nudge):
            d["nudge_pt"] = list(self.nudge)
        if self.erase_extra:
            d["erase_extra"] = [list(r) for r in self.erase_extra]
        if self.note:
            d["note"] = self.note
        return d


@dataclass
class PatchSpec:
    patches: list
    forbidden_patterns: list = field(default_factory=list)
    defaults: dict = field(default_factory=dict)
    description: str = ""
    version: int = SPEC_VERSION

    def by_page(self) -> dict[int, list[Patch]]:
        out: dict[int, list[Patch]] = {}
        for p in self.patches:
            out.setdefault(p.page, []).append(p)
        return dict(sorted(out.items()))

    def forbidden_regexes(self) -> list[re.Pattern]:
        return [re.compile(p) for p in self.forbidden_patterns]

    def to_json(self) -> dict:
        d: dict[str, Any] = {"version": self.version}
        if self.description:
            d["description"] = self.description
        if self.defaults:
            d["defaults"] = dict(self.defaults)
        if self.forbidden_patterns:
            d["forbidden_patterns"] = list(self.forbidden_patterns)
        d["patches"] = [p.to_json() for p in self.patches]
        return d


@dataclass
class SchemaReport:
    """Result of :func:`validate_spec_data`: the parsed spec (when there is one) and messages."""

    spec: PatchSpec | None
    problems: list = field(default_factory=list)      # fatal
    warnings: list = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems and self.spec is not None

    def as_json(self) -> dict:
        return {"ok": self.ok, "problems": list(self.problems), "warnings": list(self.warnings),
                "patches": len(self.spec.patches) if self.spec else 0}


# ----------------------------------------------------------------------------- helpers
def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _nums(v: Any, n: int, what: str) -> tuple:
    if not isinstance(v, (list, tuple)) or len(v) != n or not all(_is_num(x) for x in v):
        raise SpecError(f"{what} must be a list of {n} numbers, got {v!r}")
    return tuple(float(x) for x in v)


def _rect(v: Any, what: str) -> Rect:
    r = _nums(v, 4, what)
    if not (r[0] < r[2] and r[1] < r[3]):
        raise SpecError(f"{what} must be [x0, y0, x1, y1] with x0 < x1 and y0 < y1, got {list(r)}")
    if r[0] < 0 or r[1] < 0:
        raise SpecError(f"{what} must not have negative coordinates, got {list(r)}")
    return r


def _unknown(keys: Iterable[str], allowed: Iterable[str], where: str) -> list[str]:
    allowed = list(allowed)
    out = []
    for k in keys:
        if k in allowed:
            continue
        near = difflib.get_close_matches(k, allowed, n=1)
        out.append(f"{where}: unknown key {k!r}" + (f" (did you mean {near[0]!r}?)" if near else ""))
    return out


def parse_patch(d: Mapping[str, Any], where: str = "patch") -> tuple[Patch, list[str]]:
    """Parse one patch object; raises :class:`SpecError` on the first fatal problem.

    Returns the patch and a list of warnings."""
    warns: list[str] = []
    if not isinstance(d, Mapping):
        raise SpecError(f"{where}: a patch must be a JSON object")
    bad = _unknown(d.keys(), PATCH_KEYS, where)
    if bad:
        raise SpecError("; ".join(bad))
    missing = [k for k in REQUIRED_KEYS if k not in d]
    if missing:
        raise SpecError(f"{where}: missing required key(s) {missing}")
    pid = d["id"]
    if not isinstance(pid, str) or not ID_RE.fullmatch(pid):
        raise SpecError(f"{where}: id {pid!r} must be 1-64 characters of [A-Za-z0-9._:-], starting "
                        "with a letter or digit")
    where = f"{where} ({pid})"
    page = d["page"]
    if not isinstance(page, int) or isinstance(page, bool) or page < 1:
        raise SpecError(f"{where}: page must be an integer >= 1 (1-based), got {page!r}")
    mode = d["mode"]
    if mode not in MODES:
        raise SpecError(f"{where}: mode must be one of {list(MODES)}, got {mode!r}")
    tr = d.get("target_rect")
    sy = d.get("slice_y")
    if mode == "box_replace" and (tr is None or sy is not None):
        raise SpecError(f"{where}: box_replace needs target_rect (and no slice_y)")
    if mode == "slice_replace" and (sy is None or tr is not None):
        raise SpecError(f"{where}: slice_replace needs slice_y (and no target_rect)")
    if mode == "figure_replace" and (tr is None) == (sy is None):
        raise SpecError(f"{where}: figure_replace needs exactly one of target_rect / slice_y")
    target = _rect(tr, f"{where}: target_rect") if tr is not None else None
    if target is not None and (target[2] - target[0] < 0.8 or target[3] - target[1] < 0.8):
        raise SpecError(f"{where}: target_rect {list(target)} is too small (< 0.8 pt)")
    slice_y = _nums(sy, 2, f"{where}: slice_y") if sy is not None else None
    if slice_y is not None and not 0 <= slice_y[0] < slice_y[1]:
        raise SpecError(f"{where}: slice_y must be [y0, y1] with 0 <= y0 < y1")
    xb = d.get("x_bounds")
    x_bounds = _nums(xb, 2, f"{where}: x_bounds") if xb is not None else None
    if x_bounds is not None and not 0 <= x_bounds[0] < x_bounds[1]:
        raise SpecError(f"{where}: x_bounds must be [x_left, x_right] with 0 <= x_left < x_right")
    if x_bounds is not None and mode == "box_replace":
        raise SpecError(f"{where}: x_bounds only applies to slice geometry")
    content = d.get("content", "")
    if content is None:
        content = ""
    if not isinstance(content, str):
        raise SpecError(f"{where}: content must be a string")
    svg = d.get("svg")
    if svg is not None and (not isinstance(svg, str) or "<svg" not in svg):
        raise SpecError(f"{where}: svg must be null or a string containing an <svg> element")
    if svg and mode != "figure_replace":
        warns.append(f"{where}: svg is usually used with figure_replace")
    if not content.strip() and not svg and not (mode == "figure_replace" and target is not None) \
            and mode != "box_replace":
        raise SpecError(f"{where}: empty replacement (only box geometry may erase without replacing)")
    if not content.strip() and not svg:
        warns.append(f"{where}: erase-only patch (no replacement content)")
    style = d.get("style", "figure" if mode == "figure_replace" else "body_prose")
    if style not in STYLES:
        raise SpecError(f"{where}: style must be one of {list(STYLES)}, got {style!r}")
    pad = d.get("padding_pt")
    if _is_num(pad):
        pad = [pad] * 4
    padding = _nums(pad, 4, f"{where}: padding_pt") if pad is not None else (0.0, 0.0, 0.0, 0.0)
    if any(p < 0 or p > 72 for p in padding):
        raise SpecError(f"{where}: padding_pt values must be within 0..72 pt")
    nd = d.get("nudge_pt")
    nudge = _nums(nd, 2, f"{where}: nudge_pt") if nd is not None else (0.0, 0.0)
    if any(abs(v) > 24 for v in nudge):
        raise SpecError(f"{where}: nudge_pt must stay within +-24 pt")
    ee = d.get("erase_extra") or []
    if not isinstance(ee, list):
        raise SpecError(f"{where}: erase_extra must be a list of rects")
    if ee and target is None:
        raise SpecError(f"{where}: erase_extra needs box geometry (target_rect)")
    extra = [_rect(r, f"{where}: erase_extra[{i}]") for i, r in enumerate(ee)]
    fs = d.get("font_pt")
    if fs is not None and (not _is_num(fs) or not 3 <= fs <= 72):
        raise SpecError(f"{where}: font_pt must be a number within 3..72")
    lh = d.get("line_height")
    if lh is not None and not (_is_num(lh) or isinstance(lh, str)):
        raise SpecError(f"{where}: line_height must be a number (a multiple, or pt when > 4) or a CSS string")
    if isinstance(lh, str) and not re.fullmatch(r"\s*[\d.]+\s*(pt|px|em|%)?\s*|normal", lh):
        raise SpecError(f"{where}: line_height {lh!r} is not a plain CSS length")
    align = d.get("align")
    if align is not None and align not in ALIGNS:
        raise SpecError(f"{where}: align must be one of {list(ALIGNS)}")
    valign = d.get("valign")
    if valign is not None and valign not in VALIGNS:
        raise SpecError(f"{where}: valign must be one of {list(VALIGNS)}")
    css = d.get("css")
    if css is not None and not isinstance(css, str):
        raise SpecError(f"{where}: css must be a string of CSS declarations")
    ff = d.get("font_family")
    if ff is not None and (not isinstance(ff, str) or re.search(r"[;{}<>]|url\(", ff)):
        raise SpecError(f"{where}: font_family must be a plain CSS font-family list")
    fill = d.get("fill")
    if fill is not None and not (isinstance(fill, str) and (HEX_RE.fullmatch(fill) or fill == "none")):
        raise SpecError(f"{where}: fill must be '#RRGGBB' or 'none'")
    bly = d.get("baseline_y")
    if bly is not None and (not _is_num(bly) or bly <= 0):
        raise SpecError(f"{where}: baseline_y must be a page y coordinate (pt)")
    note = d.get("note", "")
    if note is not None and not isinstance(note, str):
        raise SpecError(f"{where}: note must be a string")
    if content.count("```") % 2:
        raise SpecError(f"{where}: unbalanced ``` fences in content")
    if _unescaped_dollars(content) % 2:
        raise SpecError(f"{where}: odd number of unescaped '$' in content (write \\$ for a dollar sign)")
    return Patch(id=pid, page=page, mode=mode, target_rect=target, slice_y=slice_y, x_bounds=x_bounds,
                 content=content, svg=svg, style=style, padding=padding,
                 font_pt=float(fs) if fs is not None else None, font_family=ff, line_height=lh,
                 align=align, valign=valign, css=css, fill=fill.upper() if fill and fill != "none" else fill,
                 nudge=nudge, erase_extra=extra, baseline_y=float(bly) if bly is not None else None,
                 note=note or ""), warns


def _unescaped_dollars(text: str) -> int:
    # code (fenced or inline) may contain dollars freely
    t = re.sub(r"```.*?```", "", text, flags=re.S)
    t = re.sub(r"`[^`\n]*`", "", t)
    return len(re.findall(r"(?<!\\)\$", t))


def validate_spec_data(data: Any) -> SchemaReport:
    """Validate a decoded PatchSpec (dict, or a bare list of patches).  Never raises for bad input."""
    problems: list[str] = []
    warns: list[str] = []
    if isinstance(data, list):
        data = {"version": SPEC_VERSION, "patches": data}
    if not isinstance(data, Mapping):
        return SchemaReport(None, ["the spec must be a JSON object with a 'patches' list"])
    problems += _unknown(data.keys(), TOP_KEYS, "spec")
    version = data.get("version", SPEC_VERSION)
    if version != SPEC_VERSION:
        problems.append(f"spec: version must be {SPEC_VERSION}, got {version!r}")
    raw_patches = data.get("patches")
    if not isinstance(raw_patches, list):
        problems.append("spec: 'patches' must be a list")
        raw_patches = []
    if not raw_patches:
        warns.append("spec: no patches")
    forb = data.get("forbidden_patterns") or []
    if not isinstance(forb, list) or not all(isinstance(x, str) for x in forb):
        problems.append("spec: forbidden_patterns must be a list of regular expressions")
        forb = []
    for pat in forb:
        try:
            re.compile(pat)
        except re.error as exc:
            problems.append(f"spec: forbidden pattern {pat!r} is not a valid regex ({exc})")
    defaults = data.get("defaults") or {}
    if not isinstance(defaults, Mapping):
        problems.append("spec: defaults must be an object")
        defaults = {}
    problems += _unknown(defaults.keys(), DEFAULT_KEYS, "spec.defaults")
    ks = defaults.get("katex_scale")
    if ks is not None and (not _is_num(ks) or not 0.5 <= ks <= 2):
        problems.append("spec.defaults: katex_scale must be within 0.5..2")
    dstyle = defaults.get("style")
    if dstyle is not None and dstyle not in STYLES:
        problems.append(f"spec.defaults: style must be one of {list(STYLES)}")
    desc = data.get("description", "")
    patches: list[Patch] = []
    seen: dict[str, int] = {}
    for i, d in enumerate(raw_patches):
        where = f"patches[{i}]"
        if isinstance(d, Mapping) and dstyle and "style" not in d and d.get("mode") != "figure_replace":
            d = dict(d, style=dstyle)
        try:
            p, w = parse_patch(d, where)
        except SpecError as exc:
            problems.append(str(exc))
            continue
        warns += w
        if p.id in seen:
            problems.append(f"{where}: duplicate id {p.id!r} (also patches[{seen[p.id]}])")
            continue
        seen[p.id] = i
        regexes = []
        for pat in forb:
            try:
                regexes.append(re.compile(pat))
            except re.error:
                pass
        for rx in regexes:
            for text, what in ((p.content, "content"), (p.svg or "", "svg")):
                m = rx.search(text)
                if m:
                    problems.append(f"{where} ({p.id}): {what} matches forbidden pattern "
                                    f"{rx.pattern!r}: {m.group(0)!r}")
        patches.append(p)
    _check_overlaps(patches, problems)
    spec = PatchSpec(patches=patches, forbidden_patterns=list(forb), defaults=dict(defaults),
                     description=desc if isinstance(desc, str) else "")
    return SchemaReport(spec, problems, warns)


def _check_overlaps(patches: list[Patch], problems: list[str]) -> None:
    """Pure-geometry conflicts between patches on the same page."""
    by_page: dict[int, list[Patch]] = {}
    for p in patches:
        by_page.setdefault(p.page, []).append(p)
    for pno, plist in by_page.items():
        boxes = [p for p in plist if p.kind == "box"]
        slices = [p for p in plist if p.kind == "slice"]
        for i, a in enumerate(slices):
            for b in slices[i + 1:]:
                if a.slice_y[0] < b.slice_y[1] and b.slice_y[0] < a.slice_y[1]:
                    problems.append(f"{a.id} and {b.id}: overlapping slice_y on page {pno}")
        for i, a in enumerate(boxes):
            for b in boxes[i + 1:]:
                ra, rb = a.target_rect, b.target_rect
                w = min(ra[2], rb[2]) - max(ra[0], rb[0])
                h = min(ra[3], rb[3]) - max(ra[1], rb[1])
                if w > 0.01 and h > 0.01:
                    problems.append(f"{a.id} and {b.id}: overlapping target_rect on page {pno}")
        for a in boxes:
            for b in slices:
                if a.target_rect[1] < b.slice_y[1] and b.slice_y[0] < a.target_rect[3]:
                    problems.append(f"{a.id} (box) overlaps the band of {b.id} (slice) on page {pno}")


def load_spec_data(source: Any) -> Any:
    """Accept a path, a JSON string, or already-decoded data."""
    if isinstance(source, (dict, list)):
        return source
    if isinstance(source, Path) or (isinstance(source, str) and not source.lstrip().startswith(("{", "["))):
        return json.loads(Path(source).read_text(encoding="utf-8"))
    if isinstance(source, str):
        return json.loads(source)
    raise SpecError(f"cannot read a PatchSpec from {type(source).__name__}")


def load_spec(source: Any) -> PatchSpec:
    """Load and validate a PatchSpec; raises :class:`SpecError` listing every problem."""
    try:
        data = load_spec_data(source)
    except (OSError, json.JSONDecodeError) as exc:
        raise SpecError(f"cannot read the PatchSpec: {exc}") from exc
    rep = validate_spec_data(data)
    if not rep.ok:
        raise SpecError("invalid PatchSpec:\n  " + "\n  ".join(rep.problems or ["(empty)"]))
    return rep.spec  # type: ignore[return-value]


JSON_SCHEMA: dict = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "surgical-pdf PatchSpec v1",
    "type": "object",
    "required": ["patches"],
    "additionalProperties": False,
    "properties": {
        "version": {"const": 1},
        "description": {"type": "string"},
        "forbidden_patterns": {"type": "array", "items": {"type": "string"}},
        "defaults": {"type": "object", "additionalProperties": False, "properties": {
            "font_family": {"type": "string"}, "mono_family": {"type": "string"},
            "font_pt": {"type": "number"}, "katex_scale": {"type": "number"},
            "style": {"enum": list(STYLES)}}},
        "patches": {"type": "array", "items": {
            "type": "object", "required": list(REQUIRED_KEYS), "additionalProperties": False,
            "properties": {
                "id": {"type": "string", "pattern": "^" + ID_RE.pattern + "$"},
                "page": {"type": "integer", "minimum": 1},
                "mode": {"enum": list(MODES)},
                "target_rect": {"type": ["array", "null"], "items": {"type": "number"}, "minItems": 4, "maxItems": 4},
                "slice_y": {"type": ["array", "null"], "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                "x_bounds": {"type": ["array", "null"], "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                "content": {"type": "string"},
                "svg": {"type": ["string", "null"]},
                "style": {"enum": list(STYLES)},
                "padding_pt": {"oneOf": [{"type": "number"}, {"type": "array", "items": {"type": "number"},
                                                "minItems": 4, "maxItems": 4}, {"type": "null"}]},
                "font_pt": {"type": ["number", "null"]},
                "font_family": {"type": ["string", "null"]},
                "line_height": {"type": ["number", "string", "null"]},
                "align": {"enum": list(ALIGNS) + [None]},
                "valign": {"enum": list(VALIGNS) + [None]},
                "css": {"type": ["string", "null"]},
                "fill": {"type": ["string", "null"]},
                "nudge_pt": {"type": ["array", "null"], "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                "erase_extra": {"type": "array", "items": {"type": "array", "items": {"type": "number"},
                                                            "minItems": 4, "maxItems": 4}},
                "baseline_y": {"type": ["number", "null"]},
                "note": {"type": "string"},
            }}},
    },
}
