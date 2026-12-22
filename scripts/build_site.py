#!/usr/bin/env python3
"""Assemble the static site: ``site/`` plus the demo images of ``docs/images/``, then check it.

    python scripts/build_site.py --out _site                    # what .github/workflows/pages.yml deploys
    python -m http.server --directory _site                     # local preview

The demo images live only in ``docs/images/`` (``examples/run_demo.sh`` regenerates them), so the site
always shows the current ones.  The check fails on a local link, image or ``#fragment`` that does not
resolve, and on an <img> without alt text.  Standard library only.
"""

from __future__ import annotations

import argparse
import shutil
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
BASE_URL = "https://dellos-code.github.io/surgical-pdf/"


class Page(HTMLParser):
    """The links, ids and images of one HTML page."""

    def __init__(self, text: str):
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []
        self.ids: set[str] = set()
        self.problems: list[str] = []
        self.feed(text)
        self.close()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if a.get("id"):
            if a["id"] in self.ids:
                self.problems.append(f"duplicate id {a['id']!r}")
            self.ids.add(a["id"])
        if tag == "img" and not (a.get("alt") or "").strip():
            self.problems.append(f"image without alt text: {a.get('src')}")
        for key in ("href", "src"):
            if a.get(key) is not None:
                self.links.append(a[key])
        if tag == "meta" and a.get("property") == "og:image":
            self.links.append(a["content"])


def assemble(out: Path) -> None:
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(ROOT / "site", out)
    for png in sorted((ROOT / "docs" / "images").glob("*.png")):
        shutil.copy2(png, out / "images" / png.name)


def check(out: Path) -> list[str]:
    pages = {p.relative_to(out).as_posix(): Page(p.read_text(encoding="utf-8")) for p in sorted(out.rglob("*.html"))}
    problems = [f"{name}: {msg}" for name, page in pages.items() for msg in page.problems]
    for name, page in pages.items():
        for link in page.links:
            local = link[len(BASE_URL) :] if link.startswith(BASE_URL) else link
            parts = urlsplit(local)
            if parts.scheme or parts.netloc:
                continue  # another site, mailto: or data:
            target = (Path(name).parent / unquote(parts.path)).as_posix() if parts.path else name
            if link == BASE_URL or target in (".", "./"):
                target = "index.html"
            if not (out / target).is_file():
                problems.append(f"{name}: broken link {link!r}")
            elif parts.fragment and target in pages and parts.fragment not in pages[target].ids:
                problems.append(f"{name}: no element with id {parts.fragment!r} in {target}")
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Assemble and check the static site.")
    ap.add_argument("--out", type=Path, default=ROOT / "_site", help="output directory, replaced (default _site)")
    args = ap.parse_args(argv)
    out = args.out.resolve()
    if out == ROOT or out in ROOT.parents or (out.exists() and not (out / "index.html").exists() and any(out.iterdir())):
        ap.error(f"{out} is not an earlier build of the site; choose another --out")
    assemble(out)
    problems = check(out)
    for p in problems:
        print(f"PROBLEM  {p}")
    files = sum(1 for p in out.rglob("*") if p.is_file())
    print(f"{out}: {files} file(s), {len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
