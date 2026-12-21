"""Command-line interface: ``surgical-pdf <command> ...``.

Commands
    inspect      layout & typography profile, per-page geometry, safe cut lines, glyphs under a box
    guide        coordinate-grid guide PNG of a page (or a zoomed crop) with rulers and block IDs
    validate     schema + geometry checks of a patch spec (``--preflight`` adds the Chrome/KaTeX dry run)
    apply        apply a patch spec, write the patched PDF + manifest, verify the written file
    verify       re-verify a patched PDF against its original (uses the ``.surgical.json`` manifest)
    fetch-katex  download the pinned KaTeX release into the user cache
    doctor       report which optional pieces (Chrome, KaTeX, a safe MuPDF) are available

Exit codes: 0 success, 1 checks failed / problems found, 2 usage or input error.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__


def _dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=1, default=str)


def _err(msg: str) -> int:
    print(f"surgical-pdf: error: {msg}", file=sys.stderr)
    return 2


# ----------------------------------------------------------------------------- commands
def cmd_inspect(a) -> int:
    from .geometry import format_page, format_profile, inspect_document
    pages = a.pages if a.pages is not None else ([a.page] if a.page else None)
    if a.rect and not pages:
        return _err("--rect needs --page")
    res = inspect_document(a.pdf, pages, search=a.search or (), rect=a.rect, max_profile_pages=a.max_pages)
    if a.json:
        print(_dump(res))
        return 0
    print(f"{res['file']}")
    print(format_profile(res["profile"]))
    for d in res["pages"]:
        print(format_page(d))
    return 0


def _highlight(value: str) -> dict:
    label, _, rect = value.rpartition("=")
    from .geometry import parse_rect, rect_list
    return {"label": label or "", "rects": [rect_list(parse_rect(rect))]}


def cmd_guide(a) -> int:
    from .geometry import analyze_page, open_pdf, render_guide_png
    doc = open_pdf(a.pdf)
    try:
        if not 1 <= a.page <= doc.page_count:
            return _err(f"page {a.page} outside 1..{doc.page_count}")
        geo = analyze_page(doc, a.page)
        out = Path(a.out or f"{Path(a.pdf).stem}_p{a.page:03d}_guide.png")
        hl = [_highlight(h) for h in a.highlight or ()]
        render_guide_png(doc, geo, out, highlights=hl, crop=a.crop, dpi=a.dpi, step=a.step)
    finally:
        doc.close()
    print(out)
    return 0


def cmd_validate(a) -> int:
    from .composer import check_spec
    res = check_spec(a.pdf, a.spec, preflight=a.preflight, chrome=a.chrome, katex_dir=a.katex_dir)
    if a.json:
        print(_dump(res))
    else:
        for m in res["problems"]:
            print(f"PROBLEM  {m}")
        for m in res["warnings"]:
            print(f"warning  {m}")
        for pid, n in res.get("removed", {}).items():
            print(f"patch {pid}: removes {n} glyph(s)")
        if "preflight" in res:
            print(f"pre-flight: {res['preflight']}")
        print("OK" if res["ok"] else f"INVALID ({len(res['problems'])} problem(s))")
    return 0 if res["ok"] else 1


def cmd_apply(a) -> int:
    from .composer import ApplyError, Options, apply_patches
    opts = Options(output=Path(a.output) if a.output else None, gutter_mm=a.gutter_mm, duplex=a.duplex,
                   edit_marker=a.edit_marker, cover_title=a.cover_title, cover_subtitle=a.cover_subtitle,
                   continuation_label=a.continuation_label, allow_shrink=not a.no_shrink,
                   allow_problems=a.allow_problems, check_only=a.check_only, chrome=a.chrome,
                   katex_dir=Path(a.katex_dir) if a.katex_dir else None,
                   work_dir=Path(a.work_dir) if a.work_dir else None, keep_work=bool(a.work_dir),
                   previews_dir=Path(a.previews) if a.previews else None, preview_dpi=a.preview_dpi,
                   report_path=Path(a.report) if a.report else None, pixel_dpi=a.pixel_dpi)
    log = (lambda *_: None) if a.quiet or a.json else print
    try:
        rep = apply_patches(a.pdf, a.spec, a.output, opts, log=log)
    except ApplyError as exc:
        if a.json:
            print(_dump({"result": "FAILED", "problems": [str(exc)]}))
        else:
            print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    if a.json:
        print(_dump(rep))
    elif rep.get("problems") and not a.quiet:
        print(f"{len(rep['problems'])} problem(s):")
        for m in rep["problems"][:30]:
            print(f"  - {m}")
    return 0 if rep.get("result") in ("OK", "CHECKED") else 1


def cmd_verify(a) -> int:
    from .verifier import verify_documents
    res = verify_documents(a.original, a.patched, a.manifest, dpi=a.dpi)
    data = res.as_json()
    if a.report:
        Path(a.report).write_text(_dump(data), encoding="utf-8")
    if a.json:
        print(_dump(data))
    else:
        print(f"summary: {data['summary']}")
        for m in res.problems:
            print(f"PROBLEM  {m}")
        print("VERIFIED" if res.ok else "NOT VERIFIED")
    return 0 if res.ok else 1


def cmd_fetch_katex(a) -> int:
    from .renderer import RenderError, fetch_katex
    try:
        path = fetch_katex(a.dest, force=a.force)
    except (OSError, RenderError) as exc:
        return _err(f"could not fetch KaTeX: {exc}")
    print(path)
    return 0


def doctor() -> dict:
    import pymupdf as fitz

    from .composer import redaction_keeps_advances
    from .renderer import KATEX_VERSION, find_chrome, find_katex
    chrome = find_chrome()
    katex = find_katex()
    engine = redaction_keeps_advances()
    return {"surgical_pdf": __version__, "pymupdf": fitz.VersionBind, "mupdf": fitz.VersionFitz,
            "redaction_engine_ok": engine, "chrome": chrome, "katex": str(katex) if katex else None,
            "katex_pinned_version": KATEX_VERSION,
            "ready": bool(engine and chrome), "math_ready": bool(engine and chrome and katex)}


def cmd_doctor(a) -> int:
    d = doctor()
    if a.json:
        print(_dump(d))
    else:
        for k, v in d.items():
            print(f"{k:22} {v}")
        if not d["redaction_engine_ok"]:
            print("-> install a MuPDF that keeps glyph advances: pip install 'pymupdf>=1.24,<2.0'")
        if not d["chrome"]:
            print("-> install Chrome/Chromium or set CHROME_PATH")
        if not d["katex"]:
            print("-> run `surgical-pdf fetch-katex` (needed for $math$ in patches)")
    return 0 if d["ready"] else 1


# ----------------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="surgical-pdf", description="Surgical in-place PDF editing with "
                                 "pixel-level verification.")
    ap.add_argument("--version", action="version", version=f"surgical-pdf {__version__}")
    sub = ap.add_subparsers(dest="command", required=True, metavar="COMMAND")

    p = sub.add_parser("inspect", help="layout/typography profile and per-page geometry")
    p.add_argument("pdf")
    p.add_argument("--pages", help="pages to analyse in detail: '3', '1,4-6' or 'all'")
    p.add_argument("--page", type=int, help="a single page (same as --pages N)")
    p.add_argument("--search", action="append", help="text to locate on the selected pages (repeatable)")
    p.add_argument("--rect", help="x0,y0,x1,y1: report the glyphs a box_replace there would remove")
    p.add_argument("--max-pages", type=int, default=400, help="pages to profile (default 400)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=cmd_inspect)

    p = sub.add_parser("guide", help="coordinate-grid guide PNG")
    p.add_argument("pdf")
    p.add_argument("--page", type=int, required=True)
    p.add_argument("--crop", help="x0,y0,x1,y1: zoom into this region with a finer grid")
    p.add_argument("--highlight", action="append", metavar="LABEL=x0,y0,x1,y1",
                   help="outline a region (repeatable)")
    p.add_argument("--out", "-o", help="PNG path (default <pdf>_pNNN_guide.png)")
    p.add_argument("--dpi", type=int, help="default 150 (page) / 300 (crop)")
    p.add_argument("--step", type=float, help="ruler tick step for crops, in points")
    p.set_defaults(func=cmd_guide)

    def common_render(q):
        q.add_argument("--chrome", help="Chrome/Chromium binary (default: CHROME_PATH, CHROME_BIN, PATH)")
        q.add_argument("--katex-dir", help="KaTeX directory (default: SURGICAL_PDF_KATEX_DIR or the cache)")

    p = sub.add_parser("validate", help="check a patch spec against a PDF without writing anything")
    p.add_argument("pdf")
    p.add_argument("spec", help="patch spec JSON file")
    p.add_argument("--preflight", action="store_true", help="also typeset every fragment (needs Chrome)")
    p.add_argument("--json", action="store_true")
    common_render(p)
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("apply", help="apply a patch spec and verify the result")
    p.add_argument("pdf")
    p.add_argument("spec", help="patch spec JSON file")
    p.add_argument("--output", "-o", help="output PDF (default <pdf>.patched.pdf)")
    p.add_argument("--gutter-mm", type=float, default=0.0, help="extra binding margin added to every page")
    p.add_argument("--duplex", action="store_true", help="alternate the gutter side (left on odd pages)")
    p.add_argument("--edit-marker", choices=("none", "bar"), default="none",
                   help="mark changed regions with a thin bar in the margin")
    p.add_argument("--cover-title", help="prepend a cover page with this title")
    p.add_argument("--cover-subtitle", help="subtitle for the cover page")
    p.add_argument("--continuation-label", default="(cont.)",
                   help="footer label on continuation pages (default '(cont.)')")
    p.add_argument("--no-shrink", action="store_true",
                   help="never shrink a grown page; continue on a new page instead")
    p.add_argument("--allow-problems", action="store_true", help="write the output even when checks fail")
    p.add_argument("--check-only", action="store_true", help="run every pre-flight check, write nothing")
    p.add_argument("--previews", help="directory for BEFORE/AFTER PNGs")
    p.add_argument("--preview-dpi", type=int, default=180)
    p.add_argument("--report", help="write the JSON build report here")
    p.add_argument("--pixel-dpi", type=int, default=110, help="resolution of the pixel gate")
    p.add_argument("--work-dir", help="keep intermediate files (fragment HTML/PDF) here")
    p.add_argument("--quiet", "-q", action="store_true")
    p.add_argument("--json", action="store_true", help="print the build report as JSON")
    common_render(p)
    p.set_defaults(func=cmd_apply)

    p = sub.add_parser("verify", help="re-verify a patched PDF against its original")
    p.add_argument("original")
    p.add_argument("patched")
    p.add_argument("--manifest", help="manifest JSON (default <patched>.surgical.json when present)")
    p.add_argument("--dpi", type=int, default=110)
    p.add_argument("--report", help="write the JSON verification report here")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("fetch-katex", help="download the pinned KaTeX release")
    p.add_argument("--dest", help="target directory (default ~/.cache/surgical-pdf/katex)")
    p.add_argument("--force", action="store_true", help="download even if already present")
    p.set_defaults(func=cmd_fetch_katex)

    p = sub.add_parser("doctor", help="check Chrome, KaTeX and the PDF engine")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_doctor)
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        return _err(str(exc))
    except KeyboardInterrupt:  # pragma: no cover
        return 130


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
