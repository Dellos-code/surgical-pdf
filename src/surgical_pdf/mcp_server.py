"""MCP (Model Context Protocol) stdio server: ``surgical-pdf-mcp``.

Five tools let an agent go from "there is a mistake on page 7" to a verified, patched PDF:

    profile_pdf              layout/typography profile + per-page geometry, safe cut lines, box reports
    render_coordinate_guide  a PNG of a page (or a zoomed crop) with x/y rulers, safe cut bars, block IDs
    validate_patches         schema + geometry checks of a patch spec, optional typesetting pre-flight
    apply_patches            apply the spec, write the patched PDF + manifest, verify the written file
    verify_pdf               re-verify a patched PDF against its original

The handlers are plain functions (importable and testable without the ``mcp`` package); only
:func:`build_server` / :func:`main` need it.  Set ``SURGICAL_PDF_ROOT`` to confine every path the
tools read or write to one directory tree.

Nothing here ever writes to stdout: on the stdio transport stdout carries the protocol.
"""
from __future__ import annotations

import functools
import os
import sys
from pathlib import Path
from typing import Any

from . import __version__

SERVER_NAME = "surgical-pdf"
MAX_DETAIL_PAGES = 12

INSTRUCTIONS = """\
surgical-pdf edits existing PDFs in place and proves that nothing outside the edited regions changed.
Workflow: (1) profile_pdf with the pages you need, to read coordinates (PDF points, origin top-left),
fonts, sizes and the safe cut gaps; (2) render_coordinate_guide to look at the page with rulers;
(3) write a patch spec (version 1) with box_replace / slice_replace / figure_replace patches;
(4) validate_patches until ok; (5) apply_patches; the result is only trustworthy when
result == "OK". Slice boundaries (slice_y) must lie inside safe cut gaps; boxes must enclose whole
glyphs. Content is light markup: paragraphs, "- " bullets, $inline$ / $$display$$ TeX, ```lang code```,
**bold**, *italic*, pipe tables; figure_replace takes an inline <svg>.
"""


class ToolError(ValueError):
    """A problem with the arguments of a tool call (reported back to the agent)."""


def _path(p: str | None, *, must_exist: bool = True, what: str = "path") -> Path:
    if not p:
        raise ToolError(f"{what} is required")
    path = Path(os.path.expanduser(str(p))).resolve()
    root = os.environ.get("SURGICAL_PDF_ROOT")
    if root:
        r = Path(os.path.expanduser(root)).resolve()
        if path != r and r not in path.parents:
            raise ToolError(f"{what} {path} is outside SURGICAL_PDF_ROOT ({r})")
    if must_exist and not path.exists():
        raise ToolError(f"{what} {path} does not exist")
    return path


def _spec_source(spec: Any) -> Any:
    """A spec given inline (object or JSON text) or as a path to a JSON file."""
    if isinstance(spec, str) and not spec.lstrip().startswith("{"):
        return _path(spec, what="spec path")
    return spec


def _stderr(*args) -> None:
    print(*args, file=sys.stderr)


# ----------------------------------------------------------------------------- tool handlers
def profile_pdf(pdf_path: str, pages: str = "", search: list[str] | None = None,
                rect: list[float] | None = None, max_profile_pages: int = 400) -> dict:
    """Profile a PDF's layout and typography; with `pages` ("3", "1,4-6"), add each page's geometry:
    size, frame (if any), content area, footer, text column, safe horizontal cut gaps, every text
    line (ink box, baseline, fonts, size, colour, text), images and drawings.  `search` locates text
    on those pages; `rect` ([x0,y0,x1,y1], needs exactly one page) lists the glyphs a box_replace
    there would remove and any glyph it would cut through."""
    from .geometry import inspect_document, parse_pages
    from .geometry import open_pdf
    path = _path(pdf_path, what="pdf_path")
    doc = open_pdf(path)
    try:
        sel = parse_pages(pages or None, doc.page_count)
    finally:
        doc.close()
    if len(sel) > MAX_DETAIL_PAGES:
        raise ToolError(f"at most {MAX_DETAIL_PAGES} pages in detail per call (asked for {len(sel)})")
    if rect is not None and len(sel) != 1:
        raise ToolError("rect needs exactly one page in `pages`")
    return inspect_document(path, sel, search=search or (), rect=rect, max_profile_pages=max_profile_pages)


def render_coordinate_guide(pdf_path: str, page: int, output_png: str = "", crop: list[float] | None = None,
                            highlights: list[dict] | None = None, dpi: int = 0) -> dict:
    """Render a coordinate-grid guide PNG of one page (1-based): x/y rulers in PDF points, a faint
    grid, green bars marking safe horizontal cut zones, dashed text blocks with IDs.  `crop`
    ([x0,y0,x1,y1]) zooms in with a finer grid.  `highlights` outlines regions:
    [{"label": "fix", "rects": [[x0,y0,x1,y1]]}].  Returns the PNG path (open it to look)."""
    from .geometry import analyze_page, open_pdf, render_guide_png
    path = _path(pdf_path, what="pdf_path")
    doc = open_pdf(path)
    try:
        if not 1 <= int(page) <= doc.page_count:
            raise ToolError(f"page {page} outside 1..{doc.page_count}")
        out = _path(output_png, must_exist=False, what="output_png") if output_png else \
            path.with_name(f"{path.stem}_p{int(page):03d}_{'crop' if crop else 'guide'}.png")
        geo = analyze_page(doc, int(page))
        for h in highlights or ():
            if not isinstance(h, dict) or not isinstance(h.get("rects"), list):
                raise ToolError('highlights are [{"label": str, "rects": [[x0,y0,x1,y1], ...]}]')
        render_guide_png(doc, geo, out, highlights=highlights or (), crop=crop, dpi=dpi or None)
        return {"png": str(out), "page": int(page), "page_size": [round(geo.rect.width, 2),
                                                                   round(geo.rect.height, 2)],
                "crop": crop, "safe_cut_gaps": [[a, b] for a, b in geo.gaps]}
    finally:
        doc.close()


def validate_patches(pdf_path: str, spec: dict | str, preflight: bool = False) -> dict:
    """Check a patch spec (object, JSON text or path to a .json file) against the PDF without
    writing anything: schema, page geometry, glyphs each box removes, cut lines through text.
    `preflight` also typesets every fragment in headless Chrome (KaTeX errors, raw TeX leaks,
    overflow).  Returns {ok, problems, warnings, removed, ...}."""
    from .composer import check_spec
    return check_spec(_path(pdf_path, what="pdf_path"), _spec_source(spec), preflight=preflight)


def apply_patches(pdf_path: str, spec: dict | str, output_path: str, gutter_mm: float = 0.0,
                  edit_marker: str = "none", allow_shrink: bool = True, previews_dir: str = "",
                  cover_title: str = "") -> dict:
    """Apply a patch spec and write `output_path` (plus `<output>.surgical.json`, the manifest
    `verify_pdf` uses).  The written file is verified: untouched pages byte-identical, every kept
    glyph in place, no pixel changes outside the patched regions.  Trust it only when
    result == "OK".  `previews_dir` writes BEFORE/AFTER PNGs."""
    from .composer import ApplyError, Options
    from .composer import apply_patches as _apply
    src = _path(pdf_path, what="pdf_path")
    out = _path(output_path, must_exist=False, what="output_path")
    opts = Options(output=out, gutter_mm=float(gutter_mm), edit_marker=edit_marker,
                   allow_shrink=bool(allow_shrink), cover_title=cover_title or None,
                   previews_dir=_path(previews_dir, must_exist=False, what="previews_dir") if previews_dir else None)
    try:
        rep = _apply(src, _spec_source(spec), out, opts, log=_stderr)
    except ApplyError as exc:
        return {"result": "FAILED", "problems": [str(exc)], "output": None}
    return rep


def verify_pdf(original_path: str, patched_path: str, manifest_path: str = "") -> dict:
    """Re-verify a patched PDF against its original.  Uses `<patched>.surgical.json` when present
    (full guarantees); without a manifest, pages are paired and every visual difference reported."""
    from .verifier import verify_documents
    man = _path(manifest_path, what="manifest_path") if manifest_path else None
    res = verify_documents(_path(original_path, what="original_path"),
                           _path(patched_path, what="patched_path"), man)
    return res.as_json()


TOOLS = (profile_pdf, render_coordinate_guide, validate_patches, apply_patches, verify_pdf)


def call(name: str, **kwargs) -> dict:
    """Run a tool by name, turning argument problems into ``{"error": ...}`` (what the server
    sends back) -- handy for tests and for embedding the tools in another agent framework."""
    fn = {f.__name__: f for f in TOOLS}.get(name)
    if fn is None:
        return {"error": f"unknown tool {name!r}"}
    try:
        return fn(**kwargs)
    except (ToolError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return {"error": str(exc)}


# ----------------------------------------------------------------------------- server
def _sdk():
    """(server class, the SDK's ToolError) for mcp 2.x or 1.x."""
    try:                                   # mcp >= 2
        from mcp.server.mcpserver import MCPServer
        from mcp.server.mcpserver.exceptions import ToolError as SdkToolError
        return MCPServer, SdkToolError
    except ImportError:
        pass
    try:                                   # mcp 1.x
        from mcp.server.fastmcp import FastMCP
        from mcp.server.fastmcp.exceptions import ToolError as SdkToolError
        return FastMCP, SdkToolError
    except ImportError as exc:
        raise SystemExit("surgical-pdf-mcp needs the MCP SDK: pip install 'surgical-pdf[mcp]'") from exc


def _reporting(fn, sdk_error):
    """`fn`, with argument/input problems re-raised as the SDK's ToolError so their message reaches
    the agent (the SDK hides the text of any other exception)."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (ToolError, ValueError, FileNotFoundError, RuntimeError) as exc:
            raise sdk_error(str(exc)) from exc
    return wrapper


def build_server():
    cls, sdk_error = _sdk()
    server = cls(name=SERVER_NAME, instructions=INSTRUCTIONS)
    for fn in TOOLS:
        server.add_tool(_reporting(fn, sdk_error), name=fn.__name__, description=(fn.__doc__ or "").strip())
    return server


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("-V", "--version"):
        print(f"surgical-pdf-mcp {__version__}")
        return 0
    if args and args[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    build_server().run(transport="stdio")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
