"""The website: it assembles without broken links, and what it says matches the code."""
from __future__ import annotations

import html
import json
import re
import shlex
import struct
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import build_site
import pytest

ROOT = Path(__file__).resolve().parents[1]
BASE = build_site.BASE_URL
PAGES = ["index.html", "mupdf-redaction-bug.html"]


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    out = tmp_path_factory.mktemp("site") / "_site"
    assert build_site.main(["--out", str(out)]) == 0
    return out


def text_of(site, page):
    return (site / page).read_text(encoding="utf-8")


def code_blocks(markup):
    return [html.unescape(re.sub(r"<[^>]+>", "", b)) for b in re.findall(r"<pre[^>]*>(.*?)</pre>", markup, re.S)]


def png_size(path):
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n", path
    return struct.unpack(">II", data[16:24])


# ----------------------------------------------------------------------------- the build
def test_site_has_every_file(site):
    names = {p.relative_to(site).as_posix() for p in site.rglob("*") if p.is_file()}
    assert {*PAGES, "og-preview.png", "sitemap.xml", "robots.txt", "style.css", "site.js"} <= names
    assert {f"images/{p.name}" for p in (ROOT / "docs" / "images").glob("*.png")} <= names


def test_check_finds_broken_references(site, tmp_path):
    out = tmp_path / "_site"
    (out / "sub").mkdir(parents=True)
    (out / "index.html").write_text(
        '<a href="gone.html">x</a><a href="#nowhere">x</a><img src="sub/x.png"><p id="a"></p><p id="a"></p>'
        f'<a href="https://example.com/">ok</a><a href="{BASE}">ok</a><a href="mailto:a">ok</a>', encoding="utf-8")
    assert len(build_site.check(out)) == 5          # link, fragment, image, alt text, duplicate id


def test_build_refuses_to_replace_an_unrelated_directory(tmp_path):
    (tmp_path / "keep.txt").write_text("mine")
    with pytest.raises(SystemExit):
        build_site.main(["--out", str(tmp_path)])
    assert (tmp_path / "keep.txt").exists()


# ----------------------------------------------------------------------------- metadata
@pytest.mark.parametrize("page", PAGES)
def test_metadata(site, page):
    markup = text_of(site, page)
    url = BASE if page == "index.html" else BASE + page
    meta = dict(re.findall(r'<meta (?:name|property)="([^"]+)" content="([^"]*)">', markup))
    title = re.search(r"<title>(.+?)</title>", markup).group(1)
    assert 20 <= len(title) <= 80 and 80 <= len(meta["description"]) <= 200
    assert f'<link rel="canonical" href="{url}">' in markup and meta["og:url"] == url
    assert meta["og:title"] == meta["twitter:title"] == title
    assert meta["og:description"] == meta["twitter:description"] == meta["description"]
    assert meta["og:image"] == meta["twitter:image"] == BASE + "og-preview.png"
    assert meta["twitter:card"] == "summary_large_image"
    ld = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', markup, re.S).group(1))
    assert ld["@context"] == "https://schema.org" and ld["url"] == url
    assert ld["@type"] == ("SoftwareApplication" if page == "index.html" else "TechArticle")
    assert len(re.findall(r"<h1[ >]", markup)) == 1


def test_og_image_is_1200_by_630(site):
    assert png_size(site / "og-preview.png") == (1200, 630)


def test_sitemap_and_robots(site):
    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    locs = [e.text for e in ET.parse(site / "sitemap.xml").getroot().findall("s:url/s:loc", ns)]
    assert sorted(locs) == sorted([BASE, BASE + PAGES[1]])
    assert f"Sitemap: {BASE}sitemap.xml" in (site / "robots.txt").read_text()


def test_images_declare_their_real_size_and_crops_stay_inside(site):
    for page in PAGES:
        markup = text_of(site, page)
        for src, w, h in re.findall(r'<img [^>]*src="([^"]+)" width="(\d+)" height="(\d+)"', markup):
            assert png_size(site / src) == (int(w), int(h)), src
        assert markup.count("<img ") == len(re.findall(r'<img [^>]*src="[^"]+" width="\d+" height="\d+"', markup))
    crops = re.findall(r'data-crop="(\d+) (\d+)" data-before="(\d+) (\d+)" data-after="(\d+) (\d+)"[^>]*>\s*'
                       r'<img src="([^"]+)"', text_of(site, "index.html"))
    assert len(crops) == 4
    for *numbers, src in crops:
        w, h, bx, by, ax, ay = map(int, numbers)
        width, height = png_size(site / src)
        assert max(bx, ax) + w <= width and max(by, ay) + h <= height, src


# ----------------------------------------------------------------------------- the text against the code
def documented_commands():
    texts = [("README.md", re.findall(r"```bash\n(.*?)```", (ROOT / "README.md").read_text(encoding="utf-8"), re.S))]
    texts += [(p, code_blocks((ROOT / "site" / p).read_text(encoding="utf-8"))) for p in PAGES]
    return [(name, line.strip()) for name, blocks in texts for b in blocks for line in b.replace("\\\n", " ").splitlines()
            if line.startswith("surgical-pdf ")]


def test_documented_cli_commands_parse():
    from surgical_pdf.cli import build_parser
    commands = documented_commands()
    assert len(commands) >= 12
    for name, line in commands:
        try:
            build_parser().parse_args(shlex.split(line, comments=True)[1:])
        except SystemExit:
            pytest.fail(f"{name}: not a valid command: {line}")


def test_site_names_every_mcp_tool(site):
    from surgical_pdf.mcp_server import TOOLS
    markup = text_of(site, "index.html")
    assert all(f"<code>{fn.__name__}</code>" in markup for fn in TOOLS)


def test_patches_shown_are_the_demo_patches(site):
    demo = {p["id"]: p for p in json.loads((ROOT / "examples" / "demo_patches.json").read_text(encoding="utf-8"))["patches"]}
    shown = [json.loads(b) for b in code_blocks(text_of(site, "index.html")) if b.lstrip().startswith('{\n  "id"')]
    assert {p["id"] for p in shown} == set(demo)
    for p in shown:
        for key, value in p.items():
            if isinstance(value, str) and value.rstrip('>"').endswith("..."):      # abridged on the page
                assert demo[p["id"]][key].startswith(value.split(" ...")[0])
            else:
                assert demo[p["id"]][key] == value, (p["id"], key)


def test_reproduction_script_runs_on_the_pinned_engine(site):
    script = next(b for b in code_blocks(text_of(site, PAGES[1])) if b.startswith("import pymupdf"))
    r = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert re.search(r"moved [+-]0\.00 pt", r.stdout), r.stdout


def test_licensing_contact_is_the_published_one(site):
    license_text = (ROOT / "COMMERCIAL_LICENSE.md").read_text(encoding="utf-8")
    contact = re.search(r"\*\*(\S+@\S+)\*\*", license_text).group(1)
    markup = text_of(site, "index.html")
    assert re.findall(r'href="mailto:([^"?]+)', markup) == [contact]
    assert "no SLA" in markup and "as-is" in markup
    assert "blob/main/COMMERCIAL_LICENSE.md" in markup
