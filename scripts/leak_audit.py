#!/usr/bin/env python3
"""Privacy / provenance gate: scan every git-tracked file for material that must never ship.

    python scripts/leak_audit.py            # exit 0 and "0 matches" when clean

What is checked, in every tracked file and file name (text files as text; PDFs through their
extracted text, metadata and outline; PNGs through their text chunks):

* a deny-list of private identifiers -- stored base64-encoded below so that this script does not
  match itself (also searched in the raw and inflated bytes of PDFs, images and other binaries);
* runs of Greek words (three or more Greek letters in a row): the project ships English text only,
  single Greek letters used as math symbols are fine;
* e-mail addresses (only the commit trailer address, plus the published licensing contact in
  COMMERCIAL_LICENSE.md and site/index.html, are allowed);
* absolute home-directory paths of a named user (``/home/<name>/``, ``/Users/<name>/``).
"""

from __future__ import annotations

import base64
import re
import subprocess
import sys
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

_DENY_B64 = [
    "Q0EgMjAyNA==",  # a source document title
    "zrXPgM65z4PPhM63zrzOv869zrnOug==",  # a source document title word
    "ZmFibGVfZXJyYXRh",  # a private data directory
    "ZTc2OGIwZGY=",  # a private identifier
    "UFswLTldezJ9X2VycmF0YQ==",  # private package names (regex)
    "ZXJyYXRh",  # the private project's domain word
    "L2hvbWUvZGVsbC11YnU=",  # a local home directory
    "ZGVsbC11YnU=",  # a local user name
    "UERGX0FJX1dvcmtmbG93",  # a local project folder
    "cHJpbnRlZF9vZmZzZXRccyo9XHMqNA==",  # a document-specific default (regex)
    "YnVpbGRfaW5wbGFjZV9wZGY=",  # seed module names
    "aW5zcGVjdF9pbnBsYWNlX2dlb21ldHJ5",
    "dGVzdF9pbnBsYWNlX3BkZg==",
]
DENY = [re.compile(base64.b64decode(b).decode("utf-8"), re.I) for b in _DENY_B64]
GREEK_WORD = re.compile(r"[\u0370-\u03ff\u1f00-\u1fff]{3,}")
EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
HOME_PATH = re.compile(r"(?:/home|/Users)/(?!runner\b|user\b|USER\b|<)[A-Za-z0-9._-]+/")
EMAIL_ALLOW = re.compile(r"^(?:noreply@anthropic\.com)$")
# intentionally published contact addresses (base64), allowed only in the named files
_LICENSING = base64.b64decode("aWRlbGxvczE5OTlAZ21haWwuY29t").decode()
EMAIL_ALLOW_IN = {"COMMERCIAL_LICENSE.md": {_LICENSING}, "site/index.html": {_LICENSING}}
# single-letter math symbols: lower-case alpha..omega, a few capitals and variants, nabla
MATH_GREEK = (
    {chr(c) for c in range(0x3B1, 0x3CA)}
    | {
        chr(c)
        for c in (
            0x393,
            0x394,
            0x398,
            0x39B,
            0x39E,
            0x3A0,
            0x3A3,
            0x3A5,
            0x3A6,
            0x3A8,
            0x3A9,
            0x3F5,
            0x3D1,
            0x3D5,
            0x3F1,
            0x3D6,
        )
    }
    | {"\u2207"}
)


def tracked_files() -> list[Path]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout
    return [ROOT / p for p in out.decode("utf-8").split("\0") if p]


def pdf_texts(path: Path) -> list[str]:
    try:
        import pymupdf
    except ImportError:  # pragma: no cover
        return []
    doc = pymupdf.open(str(path))
    parts = [str(doc.metadata), str(doc.get_toc())]
    parts += [page.get_text() for page in doc]
    doc.close()
    return parts


def png_texts(data: bytes) -> list[str]:
    """The text chunks of a PNG (tEXt, zTXt, iTXt)."""
    out, pos = [], 8
    while pos + 8 <= len(data):
        n = int.from_bytes(data[pos : pos + 4], "big")
        kind, body = data[pos + 4 : pos + 8], data[pos + 8 : pos + 8 + n]
        if kind == b"tEXt":
            out.append(body.decode("latin-1"))
        elif kind == b"zTXt":
            key, _, rest = body.partition(b"\0")
            out.append(key.decode("latin-1") + " " + zlib.decompress(rest[1:]).decode("latin-1", "replace"))
        elif kind == b"iTXt":
            key, _, rest = body.partition(b"\0")
            flag, rest = rest[0], rest[2:]
            _lang, _, rest = rest.partition(b"\0")
            _tkey, _, text = rest.partition(b"\0")
            out.append(
                key.decode("latin-1") + " " + (zlib.decompress(text) if flag else text).decode("utf-8", "replace")
            )
        pos += 12 + n
    return out


def raw_views(data: bytes) -> list[str]:
    """Raw bytes and inflated streams of a binary file -- searched for the deny-list only (random
    bytes can look like an e-mail address or a Greek word)."""
    views = [data.decode("latin-1")]
    for m in re.finditer(rb"stream\r?\n", data):
        try:
            views.append(zlib.decompressobj().decompress(data[m.end() : m.end() + 2_000_000]).decode("latin-1"))
        except zlib.error:
            pass
    return views


def greek_hits(text: str) -> list[str]:
    hits = []
    for m in GREEK_WORD.finditer(text):
        word = m.group(0)
        if all(ch in MATH_GREEK for ch in word) and len(word) <= 3:
            continue  # e.g. a symbol run such as "αβγ" in a math example
        hits.append(word)
    return hits


def scan_text(name: str, text: str, deny_only: bool = False) -> list[str]:
    found = [
        f"{name}: deny-list pattern #{i} matched {m.group(0)!r}" for i, rx in enumerate(DENY) for m in rx.finditer(text)
    ]
    if deny_only:
        return found
    found += [f"{name}: Greek word {w!r}" for w in greek_hits(text)]
    found += [
        f"{name}: e-mail address {m.group(0)!r}"
        for m in EMAIL.finditer(text)
        if not EMAIL_ALLOW.match(m.group(0)) and m.group(0) not in EMAIL_ALLOW_IN.get(name, ())
    ]
    found += [f"{name}: personal home path {m.group(0)!r}" for m in HOME_PATH.finditer(text)]
    return found


def audit(files: list[Path]) -> list[str]:
    problems: list[str] = []
    for f in files:
        rel = f.relative_to(ROOT).as_posix() if f.is_relative_to(ROOT) else str(f)
        problems += scan_text(f"{rel} (path)", rel)
        if not f.exists():
            continue
        data = f.read_bytes()
        texts: list[str] = []  # real text: every rule applies
        raws: list[str] = []  # raw binary views: deny-list only
        if data[:5] == b"%PDF-":
            texts, raws = pdf_texts(f), raw_views(data)
        elif data[:8] == b"\x89PNG\r\n\x1a\n":
            texts, raws = png_texts(data), raw_views(data)
        else:
            try:
                texts = [data.decode("utf-8")]
            except UnicodeDecodeError:
                raws = raw_views(data)
        seen: set[str] = set()
        for views, deny_only in ((texts, False), (raws, True)):
            for v in views:
                for p in scan_text(rel, v, deny_only):
                    if p not in seen:
                        seen.add(p)
                        problems.append(p)
    return problems


def main(argv: list[str] | None = None) -> int:
    files = tracked_files() if not argv else [Path(a).resolve() for a in argv]
    problems = audit(files)
    for p in problems:
        print(p)
    print(f"leak audit: {len(files)} file(s) scanned, {len(problems)} match(es)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
