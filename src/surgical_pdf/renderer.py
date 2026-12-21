"""Typesetting of replacement fragments with headless Chrome + KaTeX (pure vector output).

* :func:`find_chrome` / :class:`Chrome` -- headless Chrome / Chromium auto-discovery and driving
  (``--dump-dom`` to measure, ``--print-to-pdf`` to produce vector PDF).
* :func:`fetch_katex` / :func:`find_katex` -- a pinned KaTeX release downloaded from GitHub into
  ``~/.cache/surgical-pdf/katex`` (sha256-checked).
* :func:`markup_to_html` -- the small, sanitised markup language of patch ``content``.
* :func:`render_fragments` -- lays every fragment out in Chrome, fits boxes, runs the pre-flight
  (0 KaTeX errors, 0 raw LaTeX leaks, 0 overflows) and prints the fragments as a vector PDF.
"""
from __future__ import annotations

import hashlib
import html
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from collections.abc import Sequence

import pymupdf as fitz

from .geometry import iter_chars, rect_list

KATEX_VERSION = "0.16.22"
KATEX_SHA256 = {"0.16.22": "055cd79635251419ed908c334582a41dee341d8af05b4c5588277e145127a78f"}
KATEX_URL = "https://github.com/KaTeX/KaTeX/releases/download/v{v}/katex.tar.gz"

CHROME_CANDIDATES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome")
CHROME_PATHS = ("/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser",
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Chromium.app/Contents/MacOS/Chromium",
                r"C:\Program Files\Google\Chrome\Application\chrome.exe")

SERIF_FONT = '"Liberation Serif", "Times New Roman", Tinos, "Nimbus Roman", serif'
SANS_FONT = '"Liberation Sans", Arial, Arimo, Helvetica, "Nimbus Sans", sans-serif'
MONO_FONT = '"Liberation Mono", "Courier New", Cousine, "Nimbus Mono PS", monospace'

MIN_BOX_SCALE = 0.88        # box fragments are never shrunk more than this


class RenderError(RuntimeError):
    """Chrome / KaTeX could not be run, or their output was unusable."""


class MarkupError(ValueError):
    """Patch content uses markup that is not allowed."""


# ============================================================================ Chrome
def find_chrome(explicit: str | None = None) -> str | None:
    """Locate a headless-capable Chrome/Chromium: `explicit`, ``$CHROME_PATH``, ``$CHROME_BIN``,
    then ``google-chrome``, ``chromium``, ``chromium-browser`` on PATH and the usual install paths."""
    for cand in (explicit, os.environ.get("CHROME_PATH"), os.environ.get("CHROME_BIN")):
        if cand:
            p = shutil.which(cand) or (cand if Path(cand).exists() else None)
            if p:
                return p
    for name in CHROME_CANDIDATES:
        p = shutil.which(name)
        if p:
            return p
    for p in CHROME_PATHS:
        if Path(p).exists():
            return p
    return None


class Chrome:
    """A thin wrapper around the headless Chrome command line."""

    FLAGS = ("--headless=new", "--disable-gpu", "--no-sandbox", "--hide-scrollbars", "--mute-audio",
             "--allow-file-access-from-files", "--disable-background-networking",
             "--disable-component-update", "--disable-default-apps", "--disable-extensions",
             "--disable-sync", "--no-first-run", "--no-default-browser-check", "--disable-dev-shm-usage",
             "--font-render-hinting=none")

    def __init__(self, path: str | None = None, timeout: float = 180.0):
        self.path = find_chrome(path)
        self.timeout = timeout

    def available(self) -> bool:
        return self.path is not None

    def _run(self, args: Sequence[str]) -> subprocess.CompletedProcess:
        if not self.path:
            raise RenderError("no Chrome/Chromium found: install one or set CHROME_PATH")
        profile = tempfile.mkdtemp(prefix="surgical-pdf-chrome-")
        try:
            cmd = [self.path, *self.FLAGS, f"--user-data-dir={profile}", *args]
            try:
                return subprocess.run(cmd, capture_output=True, timeout=self.timeout)
            except subprocess.TimeoutExpired as exc:
                raise RenderError(f"Chrome timed out after {self.timeout:.0f} s") from exc
        finally:
            shutil.rmtree(profile, ignore_errors=True)

    def dump_dom(self, html_path: Path, budget_ms: int = 20000) -> str:
        """Load a page, let its scripts (and font loads) finish, return the serialised DOM."""
        res = self._run([f"--virtual-time-budget={budget_ms}", "--dump-dom", Path(html_path).resolve().as_uri()])
        out = res.stdout.decode("utf-8", "replace")
        if res.returncode != 0 or "<html" not in out.lower():
            raise RenderError(f"Chrome --dump-dom failed (exit {res.returncode}): "
                              f"{res.stderr.decode('utf-8', 'replace')[-400:]}")
        return out

    def print_pdf(self, html_path: Path, pdf_path: Path, budget_ms: int = 10000) -> Path:
        """Print a page to a vector PDF (page size from its CSS ``@page`` rule)."""
        pdf_path = Path(pdf_path)
        if pdf_path.exists():
            pdf_path.unlink()
        res = self._run([f"--virtual-time-budget={budget_ms}", "--no-pdf-header-footer",
                         "--print-to-pdf-no-header", f"--print-to-pdf={pdf_path}",
                         Path(html_path).resolve().as_uri()])
        if not pdf_path.exists() or pdf_path.stat().st_size == 0:
            raise RenderError(f"Chrome --print-to-pdf failed (exit {res.returncode}): "
                              f"{res.stderr.decode('utf-8', 'replace')[-400:]}")
        return pdf_path


# ============================================================================ KaTeX
def katex_cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "surgical-pdf" / "katex"


def _katex_ok(d: Path) -> bool:
    return (d / "katex.min.js").exists() and (d / "katex.min.css").exists() and (d / "fonts").is_dir()


def find_katex(explicit: str | Path | None = None) -> Path | None:
    """``explicit``, ``$SURGICAL_PDF_KATEX_DIR``, then the cache populated by ``fetch-katex``."""
    for cand in (explicit, os.environ.get("SURGICAL_PDF_KATEX_DIR"), katex_cache_dir()):
        if cand and _katex_ok(Path(cand)):
            return Path(cand)
    return None


def fetch_katex(dest: str | Path | None = None, version: str = KATEX_VERSION, *, force: bool = False,
                url: str | None = None, log=print) -> Path:
    """Download the pinned KaTeX release from GitHub and unpack katex.min.{js,css} + fonts/."""
    dest = Path(dest) if dest else katex_cache_dir()
    if _katex_ok(dest) and not force:
        log(f"KaTeX already present in {dest}")
        return dest
    url = url or KATEX_URL.format(v=version)
    log(f"downloading {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "surgical-pdf"})
    with urllib.request.urlopen(req, timeout=120) as resp:   # noqa: S310 (fixed https URL)
        data = resp.read()
    digest = hashlib.sha256(data).hexdigest()
    want = KATEX_SHA256.get(version)
    if want and digest != want:
        raise RenderError(f"KaTeX {version} checksum mismatch: got {digest}, expected {want}")
    tmp = Path(tempfile.mkdtemp(prefix="surgical-pdf-katex-"))
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
            for m in tf.getmembers():
                name = m.name
                if not name.startswith("katex/") or ".." in Path(name).parts or not (m.isfile() or m.isdir()):
                    continue
                rel = Path(name).relative_to("katex")
                if not (str(rel) in ("katex.min.js", "katex.min.css", "LICENSE")
                        or (rel.parts and rel.parts[0] == "fonts")):
                    continue
                target = tmp / rel
                if m.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(m)
                if src is not None:
                    target.write_bytes(src.read())
        if not _katex_ok(tmp):
            raise RenderError("the KaTeX archive did not contain katex.min.js, katex.min.css and fonts/")
        if dest.exists():
            shutil.rmtree(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(tmp), str(dest))
        (dest / "VERSION").write_text(version + "\n", encoding="utf-8")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    log(f"KaTeX {version} -> {dest}")
    return dest


def normalize_tex(tex: str) -> str:
    """Small, safe clean-ups of TeX typed by people and agents."""
    t = tex.strip()
    t = t.replace("\u2212", "-").replace("\u00a0", " ")
    t = t.replace("\u2264", r"\le ").replace("\u2265", r"\ge ").replace("\u2260", r"\ne ")
    return t


# ============================================================================ markup -> HTML
_FENCE_RE = re.compile(r"```([^\n`]*)\n(.*?)\n?[ \t]*```", re.S)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_DISPLAY_MATH_RE = re.compile(r"\$\$(.+?)\$\$", re.S)
_INLINE_MATH_RE = re.compile(r"(?<!\\)\$([^$]+?)(?<!\\)\$", re.S)
_BOLD_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", re.S)
_ITALIC_RE = re.compile(r"(?<![*\w])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![*\w])")
_SLOT_RE = re.compile("\x00(\\d+)\x00")
_TAG_RE = re.compile(r"</?([a-zA-Z][a-zA-Z0-9]*)((?:\s+[a-zA-Z-]+\s*=\s*(?:\"[^\"]*\"|'[^']*'))*)\s*/?>")
_ATTR_RE = re.compile(r"([a-zA-Z-]+)\s*=\s*(\"[^\"]*\"|'[^']*')")
_ENTITY_RE = re.compile(r"&(nbsp|ensp|emsp|thinsp|hairsp|shy|minus|middot|hellip|ndash|mdash|times|"
                        r"rarr|larr|harr|le|ge|ne|deg|plusmn|#\d{2,6}|#x[0-9A-Fa-f]{2,5});")
ALLOWED_TAGS = {"b", "strong", "i", "em", "u", "sub", "sup", "br", "span", "mark", "div", "p", "table",
                "thead", "tbody", "tr", "td", "th", "small", "s", "code"}
ALLOWED_ATTRS = {"class", "style", "colspan", "rowspan"}
ALLOWED_CSS = {"color", "background", "background-color", "font-weight", "font-style", "font-size",
               "font-family", "font-variant", "text-align", "text-indent", "margin", "margin-left",
               "margin-right", "margin-top", "margin-bottom", "padding", "padding-left", "padding-right",
               "padding-top", "padding-bottom", "width", "min-width", "max-width", "display", "vertical-align",
               "letter-spacing", "word-spacing", "white-space", "border", "border-top", "border-bottom",
               "border-left", "border-right", "border-collapse", "line-height", "text-decoration",
               "position", "left", "top", "height", "float", "clear", "--mk", "--pgap", "--katex-scale",
               "--disp-align", "column-gap", "gap", "justify-content", "align-items", "flex", "tab-size",
               "border-spacing", "text-align-last", "transform", "transform-origin", "text-shadow",
               "font-kerning", "hyphens"}

# a tiny, dependency-free highlighter: comment prefix, string quotes, keywords per language
LANGS: dict[str, dict[str, Any]] = {
    "python": {"comment": "#", "quotes": "'\"", "keywords": {
        "def", "return", "if", "elif", "else", "for", "while", "in", "not", "and", "or", "import", "from",
        "as", "class", "with", "try", "except", "finally", "raise", "lambda", "yield", "pass", "break",
        "continue", "None", "True", "False", "is", "global", "nonlocal", "assert", "del", "async", "await"}},
    "matlab": {"comment": "%", "quotes": "'\"", "transpose": True, "keywords": {
        "function", "end", "if", "elseif", "else", "for", "while", "switch", "case", "otherwise",
        "return", "break", "continue", "try", "catch", "global", "persistent", "parfor"}},
    "c": {"comment": "//", "quotes": "'\"", "keywords": {
        "int", "float", "double", "char", "void", "return", "if", "else", "for", "while", "do", "switch",
        "case", "break", "continue", "struct", "const", "static", "unsigned", "long", "short", "sizeof",
        "auto", "class", "public", "private", "new", "delete", "template", "typename", "namespace", "using",
        "let", "var", "function", "fn", "mut", "impl", "pub", "use", "true", "false", "null", "nullptr"}},
    "shell": {"comment": "#", "quotes": "'\"", "keywords": {
        "if", "then", "else", "elif", "fi", "for", "in", "do", "done", "while", "case", "esac", "function",
        "return", "export", "local"}},
    "julia": {"comment": "#", "quotes": "\"", "keywords": {
        "function", "end", "if", "elseif", "else", "for", "while", "return", "in", "begin", "let", "local",
        "global", "module", "using", "import", "true", "false", "nothing"}},
}
LANG_ALIASES = {"py": "python", "python3": "python", "m": "matlab", "octave": "matlab", "cpp": "c",
                "c++": "c", "java": "c", "js": "c", "javascript": "c", "ts": "c", "typescript": "c",
                "rust": "c", "go": "c", "bash": "shell", "sh": "shell", "zsh": "shell", "jl": "julia"}
CODE_SPAN_RE = re.compile(r"\{\{([a-z][a-z0-9 -]*)\|(.*?)\}\}")


def clean_style(style: str) -> str:
    out = []
    for decl in style.split(";"):
        if ":" not in decl:
            if decl.strip():
                raise MarkupError(f"CSS declaration {decl.strip()!r} has no ':'")
            continue
        prop, val = decl.split(":", 1)
        prop, val = prop.strip().lower(), val.strip()
        if prop not in ALLOWED_CSS:
            raise MarkupError(f"CSS property {prop!r} is not allowed")
        if re.search(r"url\(|expression|javascript|@import|<|>|\\", val, re.I):
            raise MarkupError(f"CSS value {val!r} is not allowed")
        out.append(f"{prop}: {val}")
    return "; ".join(out)


def _clean_tag(m: re.Match) -> str:
    name = m.group(1).lower()
    if name not in ALLOWED_TAGS:
        raise MarkupError(f"HTML tag <{name}> is not allowed (allowed: {sorted(ALLOWED_TAGS)})")
    if m.group(0).startswith("</"):
        return f"</{name}>"
    attrs = []
    for am in _ATTR_RE.finditer(m.group(2) or ""):
        an, av = am.group(1).lower(), am.group(2)[1:-1]
        if an not in ALLOWED_ATTRS:
            raise MarkupError(f"HTML attribute {an!r} is not allowed")
        if an == "style":
            av = clean_style(av)
        elif an == "class":
            av = " ".join(c for c in av.split() if re.fullmatch(r"[a-zA-Z][\w-]*", c))
        elif not re.fullmatch(r"\d{1,2}", av):
            raise MarkupError(f"HTML attribute {an}={av!r} must be a small number")
        attrs.append(f'{an}="{html.escape(av, quote=True)}"')
    return f"<{name}{' ' + ' '.join(attrs) if attrs else ''}>"


def _lang(name: str) -> dict | None:
    name = name.lower()
    return LANGS.get(LANG_ALIASES.get(name, name))


def highlight_line(line: str, lang: dict | None) -> str:
    """One code line, HTML-escaped, with keyword / string / comment spans.
    ``{{class names|text}}`` wraps `text` in ``<span class="class names">`` (no colouring inside)."""
    if CODE_SPAN_RE.search(line):
        out, pos = [], 0
        for m in CODE_SPAN_RE.finditer(line):
            out.append(highlight_line(line[pos:m.start()], lang) if m.start() > pos else "")
            cls = " ".join(c for c in m.group(1).split() if re.fullmatch(r"[a-z][a-z0-9-]*", c))
            out.append(f'<span class="{cls}">{html.escape(m.group(2), quote=False)}</span>')
            pos = m.end()
        out.append(highlight_line(line[pos:], lang) if pos < len(line) else "")
        return "".join(out)
    if lang is None:
        return html.escape(line, quote=False)
    out: list[str] = []
    i, n = 0, len(line)
    prev_sig = ""
    cm, quotes, kws = lang["comment"], lang["quotes"], lang["keywords"]
    transpose = lang.get("transpose", False)
    while i < n:
        ch = line[i]
        if line.startswith(cm, i):
            out.append(f'<span class="cm">{html.escape(line[i:], quote=False)}</span>')
            break
        if ch in quotes and not (transpose and ch == "'" and (prev_sig[-1:].isalnum() or prev_sig[-1:] in ")]}'._")):
            j = i + 1
            while j < n:
                if line[j] == "\\" and not transpose:
                    j += 2
                    continue
                if line[j] == ch and transpose and j + 1 < n and line[j + 1] == ch:
                    j += 2
                    continue
                if line[j] == ch:
                    break
                j += 1
            out.append(f'<span class="str">{html.escape(line[i:j + 1], quote=False)}</span>')
            i = j + 1
            prev_sig = ch
            continue
        m = re.match(r"[A-Za-z_]\w*", line[i:])
        if m:
            w = m.group(0)
            out.append(f'<span class="kw">{w}</span>' if w in kws else html.escape(w))
            i += len(w)
            prev_sig = w[-1]
            continue
        out.append(html.escape(ch, quote=False))
        if not ch.isspace():
            prev_sig = ch
        i += 1
    return "".join(out)


def split_comment(line: str, lang: dict | None) -> tuple[str, str]:
    """Split a code line at its first comment marker that is not inside a string or {{..}} span."""
    if lang is None:
        return line, ""
    cm, quotes = lang["comment"], lang["quotes"]
    transpose = lang.get("transpose", False)
    depth, in_str, prev, i = 0, "", "", 0
    while i < len(line):
        if line.startswith("{{", i):
            depth += 1
            i += 2
            continue
        if line.startswith("}}", i) and depth:
            depth -= 1
            i += 2
            continue
        ch = line[i]
        if depth == 0:
            if in_str:
                if ch == in_str:
                    in_str = ""
            elif ch in quotes and not (transpose and ch == "'" and (prev[-1:].isalnum() or prev[-1:] in ")]}'._")):
                in_str = ch
            elif line.startswith(cm, i):
                return line[:i], line[i:]
        if not ch.isspace():
            prev = ch
        i += 1
    return line, ""


def code_block_html(info: str, code: str) -> str:
    """A fenced code block.

    Info string: ``LANG [serif] [plain] [comment_at=PT]``.  ``serif`` sets the listing in the body
    font (only comments coloured); ``plain`` disables highlighting; ``comment_at=PT`` puts trailing
    comments in a column PT points from the left edge.  Per line: a leading ``{{>N}}`` indents the
    line by N pt, ``{{@N}}`` sets this line's comment column, ``{{cls|text}}`` styles a run."""
    words = info.strip().split()
    lang_name = words[0].lower() if words else "text"
    flags = set(words[1:])
    opts = {k: v for k, _, v in (w.partition("=") for w in words[1:]) if v}
    serif = "serif" in flags
    lang = None if "plain" in flags else _lang(lang_name)
    hl = lang
    if serif and lang is not None:
        hl = dict(lang, keywords=set(), quotes="")
    comment_at = opts.get("comment_at")
    cls = "code" + (" serif" if serif else "") + f" lang-{re.sub(r'[^a-z0-9-]', '', lang_name) or 'text'}"
    rows = []
    for ln in code.split("\n"):
        lead = ""
        m = re.match(r"\{\{>(\d+(?:\.\d+)?)\}\}", ln)
        if m:
            lead = f'<span class="ind" style="width: {float(m.group(1)):.2f}pt"></span>'
            ln = ln[m.end():]
        tab = comment_at
        m = re.search(r"\{\{@(\d+(?:\.\d+)?)\}\}", ln)
        if m:
            tab = m.group(1)
            ln = ln[:m.start()] + ln[m.end():]
        if tab is not None and float(tab) <= 0:
            tab = None
        if tab is not None:
            code_part, comment = split_comment(ln, lang)
            cd = highlight_line(code_part.rstrip(), hl)
            if comment:
                cmt = highlight_line(comment, hl)
                rows.append(f'<div class="ln tab"><span class="cd" style="min-width: {float(tab):.2f}pt">'
                            f'{lead}{cd}</span><span class="cmt">{cmt}</span></div>')
            else:
                rows.append(f'<div class="ln tab"><span class="cd">{lead}{cd if cd else "&#8203;"}</span></div>')
            continue
        body = highlight_line(ln, hl)
        rows.append(f'<div class="ln">{lead}{body if (body or lead) else "&#8203;"}</div>')
    return f'<div class="{cls}">' + "".join(rows) + "</div>"


def _math_html(tex: str, display: bool) -> str:
    cls = "math display" if display else "math"
    return f'<span class="{cls}" data-tex="{html.escape(normalize_tex(tex), quote=True)}"></span>'


_BULLET_RE = re.compile(r"^\s*([-–•*]|\d{1,3}[.)])\s+(.*)$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")


def _table_html(lines: list[str]) -> str:
    rows = [ln.strip().strip("|").split("|") for ln in lines]
    head = None
    aligns: list[str] = []
    if len(rows) >= 2 and _TABLE_SEP_RE.match(lines[1]):
        head = rows[0]
        for c in rows[1]:
            c = c.strip()
            aligns.append("center" if c.startswith(":") and c.endswith(":") else
                          "right" if c.endswith(":") else "left")
        rows = rows[2:]
    out = ['<table class="md">']
    if head:
        out.append("<tr>" + "".join(f'<th style="text-align:{aligns[i] if i < len(aligns) else "left"}">'
                                    f"{c.strip()}</th>" for i, c in enumerate(head)) + "</tr>")
    for r in rows:
        out.append("<tr>" + "".join(f'<td style="text-align:{aligns[i] if i < len(aligns) else "left"}">'
                                    f"{c.strip()}</td>" for i, c in enumerate(r)) + "</tr>")
    out.append("</table>")
    return "".join(out)


def markup_to_html(text: str) -> str:
    """Patch content markup -> HTML.

    Blank line = new paragraph; newline inside a paragraph = line break; ``- `` / ``• `` / ``1. ``
    lines = list items (marker in its own column); ``$..$`` / ``$$..$$`` LaTeX (KaTeX);
    ```` ``` ```` fenced code (see :func:`code_block_html`); `` `code` ``; ``**bold**``; ``*italic*``;
    ``|pipe|tables|``; a whitelist of HTML tags with class/style attributes."""
    slots: list[str] = []

    def stash(fragment: str) -> str:
        slots.append(fragment)
        return f"\x00{len(slots) - 1}\x00"

    s = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "").replace("\t", "    ")
    s = s.replace("\\$", stash("&#36;"))
    s = _FENCE_RE.sub(lambda m: "\n" + stash(code_block_html(m.group(1), m.group(2))) + "\n", s)
    s = _INLINE_CODE_RE.sub(lambda m: stash(f"<code>{html.escape(m.group(1), quote=False)}</code>"), s)
    s = _DISPLAY_MATH_RE.sub(lambda m: stash(_math_html(m.group(1), True)), s)
    s = _INLINE_MATH_RE.sub(lambda m: stash(_math_html(m.group(1), False)), s)
    s = _TAG_RE.sub(lambda m: stash(_clean_tag(m)), s)
    s = _ENTITY_RE.sub(lambda m: stash(m.group(0)), s)
    s = html.escape(s, quote=False)
    s = _BOLD_RE.sub(r"<b>\1</b>", s)
    s = _ITALIC_RE.sub(r"<i>\1</i>", s)

    blocks: list[str] = []
    para: list[str] = []
    items: list[tuple[str, str]] = []
    table: list[str] = []

    def flush() -> None:
        if para:
            first = _SLOT_RE.match(para[0])
            raw_block = first and re.match(r"<(p|div|table)\b", slots[int(first.group(1))])
            body = "<br>".join(para)
            blocks.append(body if raw_block else "<p>" + body + "</p>")
            para.clear()
        if items:
            for mk, it in items:
                blocks.append(f'<div class="li"><span class="mk">{html.escape(mk)}</span>'
                              f'<span class="tx">{it}</span></div>')
            items.clear()
        if table:
            blocks.append(_table_html(table))
            table.clear()

    for raw in s.split("\n"):
        line = raw.rstrip()
        stripped = line.strip()
        slot = _SLOT_RE.fullmatch(stripped)
        if slot and re.match(r'<div class="code', slots[int(slot.group(1))]):
            flush()
            blocks.append(stripped)
        elif not stripped:
            flush()
        elif stripped.startswith("|") and stripped.count("|") >= 2:
            if para or items:
                flush()
            table.append(stripped)
        elif (b := _BULLET_RE.match(line)) and not table:
            if para:
                flush()
            mk = b.group(1)
            items.append(("•" if mk in ("-", "*") else mk, b.group(2)))
        else:
            if items or table:
                flush()
            para.append(line.lstrip() if not para else stripped)
    flush()
    out = "".join(blocks)
    for _ in range(8):
        new = _SLOT_RE.sub(lambda m: slots[int(m.group(1))], out)
        if new == out:
            break
        out = new
    return out


_SVG_BAD = re.compile(r"<\s*/?\s*(script|foreignObject|iframe|image|use|object|embed|link|a)\b"
                      r"|\son\w+\s*=|(?:xlink:)?href\s*=|@import|url\s*\(\s*['\"]?\s*(?!#)", re.I)


def clean_svg(svg: str) -> str:
    """Inline SVG for figure patches: no scripts, event handlers, links or external resources."""
    m = _SVG_BAD.search(svg)
    if m:
        raise MarkupError(f"svg may not contain scripts, event handlers, links, images or external "
                          f"resources (found {m.group(0).strip()!r})")
    s = svg.strip()
    s = re.sub(r"^<\?xml[^>]*\?>\s*", "", s)
    if not s.lower().startswith("<svg"):
        raise MarkupError("svg must start with an <svg> element")
    return _svg_points(s)


_SVG_ROOT_RE = re.compile(r"<svg\b[^>]*>", re.I | re.S)
_SVG_DIM_RE = re.compile(r"""(\s(width|height)\s*=\s*)(["'])\s*([\d.]+)\s*(px)?\s*\3""", re.I)


def _svg_points(s: str) -> str:
    """Unitless (or px) ``width``/``height`` on the root ``<svg>`` mean PDF points, like every other
    coordinate in a patch spec; a root without a ``viewBox`` gets one, so the drawing scales."""
    m = _SVG_ROOT_RE.match(s)
    if not m:
        return s
    root = m.group(0)
    dims = {d.group(2).lower(): d.group(4) for d in _SVG_DIM_RE.finditer(root)}
    new = _SVG_DIM_RE.sub(lambda d: f"{d.group(1)}{d.group(3)}{d.group(4)}pt{d.group(3)}", root)
    if "viewbox" not in root.lower() and "width" in dims and "height" in dims:
        new = new[:-1].rstrip("/") + f' viewBox="0 0 {dims["width"]} {dims["height"]}"' + \
            ("/>" if root.rstrip().endswith("/>") else ">")
    return new + s[m.end():]


# ============================================================================ fragment typesetting
FRAG_CSS = """
@page { size: %(pw).2fpt %(ph).2fpt; margin: 0; }
html, body { margin: 0; padding: 0; background: transparent; }
body { -webkit-print-color-adjust: exact; print-color-adjust: exact; }
.fpage { position: relative; width: %(pw).2fpt; height: %(ph).2fpt; overflow: hidden;
         break-after: page; page-break-after: always; }
.fpage:last-child { break-after: auto; page-break-after: auto; }
.frag { position: absolute; left: 0; top: 0; box-sizing: border-box; margin: 0; padding: 0;
        font-family: %(serif)s; color: #000; text-align: left; overflow-wrap: break-word;
        hyphens: manual; font-kerning: normal; font-variant-ligatures: common-ligatures;
        text-rendering: geometricPrecision; --pgap: 0pt; --mk: 1.1em; --katex-scale: %(ks).3f;
        --disp-align: center; }
.frag.f-sans { font-family: %(sans)s; } .frag.f-mono { font-family: %(mono)s; }
.frag.nowrap, .frag.nowrap * { white-space: nowrap; }
.frag p { margin: 0; }
.frag p + p, .frag p + .li, .frag .li + p, .frag div.code + p, .frag p + div.code { margin-top: var(--pgap); }
.frag.justify p, .frag.justify .tx { text-align: justify; text-align-last: left; }
.frag.center p, .frag.center .tx { text-align: center; }
.frag.right p, .frag.right .tx { text-align: right; }
.frag .li { display: flex; align-items: baseline; }
.frag .li > .mk { flex: 0 0 var(--mk); }
.frag .li > .tx { flex: 1 1 auto; min-width: 0; }
.frag b, .frag strong { font-weight: 700; }
.frag code { font-family: %(mono)s; font-size: 0.95em; }
.frag div.code { font-family: %(mono)s; font-size: 1em; line-height: inherit; white-space: pre; }
.frag div.code .ln { position: relative; white-space: pre; min-height: 1em; }
.frag div.code.serif { font-family: inherit; }
.frag div.code .ln.tab { display: flex; align-items: baseline; }
.frag div.code .ln.tab > .cd { display: inline-block; white-space: pre; padding-right: 5pt; flex: 0 0 auto;
                               box-sizing: border-box; }
.frag div.code .ln.tab > .cmt { white-space: pre; flex: 0 0 auto; }
.frag div.code .ind { display: inline-block; height: 1px; }
.frag .kw { color: #0000FF; } .frag .str { color: #A31515; } .frag .cm { color: #008000; }
.frag div.code.serif .cm { color: #538135; }
.frag .hl, .frag mark { background: #FFF2CC; color: inherit; } .frag .hl-y { background: #FFFF00; }
.frag .hl-b { background: #BDD6EE; } .frag .hl-g { background: #C5E0B3; }
.frag .red { color: #C00000; } .frag .green { color: #538135; } .frag .blue { color: #0000FF; }
.frag .navy { color: #1F4E79; } .frag .gray { color: #595959; } .frag .orange { color: #C55A11; }
.frag .purple { color: #7030A0; } .frag .black { color: #000; }
.frag .b { font-weight: 700; } .frag .it { font-style: italic; } .frag .ul { text-decoration: underline; }
.frag .sans { font-family: %(sans)s; } .frag .serif-f { font-family: %(serif)s; } .frag .mono { font-family: %(mono)s; }
.frag sub, .frag sup { font-size: 0.65em; line-height: 0; }
.frag sup { vertical-align: 0.38em; } .frag sub { vertical-align: -0.16em; }
.frag table { border-collapse: collapse; }
.frag table.md td, .frag table.md th { padding: 0 4pt; vertical-align: baseline; }
.frag table.md th { font-weight: 700; }
.frag .math.display { display: block; text-align: var(--disp-align); margin: 1.5pt 0; }
.frag .katex { font-size: calc(var(--katex-scale) * 1em); text-rendering: geometricPrecision; text-align-last: auto; }
.frag .katex-display { margin: 0 !important; }
.frag .katex-display > .katex { text-align: inherit; }
.frag .fig { display: block; line-height: 0; }
.frag .fig svg { display: block; max-width: 100%%; height: auto; }
.frag .bl0, .frag .bl1 { display: inline-block; width: 0; height: 0; vertical-align: baseline; }
.frag .katex-error { color: #cc0000 !important; }
"""

FRAG_JS = r"""
(function () {
  var PX = 96 / 72;
  var report = {total: 0, errors: [], katexErrorNodes: 0, frags: [], rawLeaks: [], ready: false,
                fonts: '', katexVersion: null};
  function write() {
    var s = document.getElementById('render-report');
    if (!s) { s = document.createElement('script'); s.type = 'application/json'; s.id = 'render-report';
              document.body.appendChild(s); }
    s.textContent = JSON.stringify(report).replace(/</g, '\\u003c');
  }
  function owner(el) { var c = el.closest('.frag'); return c ? c.getAttribute('data-pid') : ''; }
  function renderAll() {
    var nodes = document.querySelectorAll('.math');
    if (!nodes.length) return;
    if (typeof katex === 'undefined') {
      report.errors.push({pid: '', tex: '', msg: 'KaTeX is not loaded (run: surgical-pdf fetch-katex)'});
      return;
    }
    report.katexVersion = katex.version;
    var opts = {throwOnError: true, strict: false, trust: false, output: 'html'};
    nodes.forEach(function (el) {
      report.total++;
      var tex = el.getAttribute('data-tex'), disp = el.classList.contains('display');
      try { katex.render(tex, el, Object.assign({}, opts, {displayMode: disp})); }
      catch (e) {
        report.errors.push({pid: owner(el), tex: tex, msg: String((e && e.message) || e)});
        katex.render(tex, el, Object.assign({}, opts, {displayMode: disp, throwOnError: false}));
      }
      el.removeAttribute('data-tex');
    });
    report.katexErrorNodes = document.querySelectorAll('.katex-error').length;
  }
  function lineHost(frag, last) {
    var el = last ? frag.lastElementChild : frag.firstElementChild;
    while (el) {
      if (el.matches('p, .li > .tx, .ln')) return el;
      if (el.matches('.li')) { el = el.querySelector('.tx'); continue; }
      if (el.matches('div.code')) { el = last ? el.lastElementChild : el.firstElementChild; continue; }
      if (el.matches('div') && !el.matches('.fig, .math')) { el = last ? el.lastElementChild : el.firstElementChild; continue; }
      return null;
    }
    return null;
  }
  function edgeDisplayBase(host, last) {
    // a line host that starts (ends) with display math: the baseline is the formula's own, so the
    // marker goes into the first (last) KaTeX base box instead of an empty line box beside it
    if (!host) return null;
    var el = last ? host.lastElementChild : host.firstElementChild;
    if (!el || !el.matches('.math.display')) return null;
    var bases = el.querySelectorAll('.katex-html > .base');
    return bases.length ? bases[last ? bases.length - 1 : 0] : null;
  }
  function addMarkers(frag) {
    var h0 = lineHost(frag, false), h1 = lineHost(frag, true);
    var d0 = edgeDisplayBase(h0, false), d1 = edgeDisplayBase(h1, true);
    if (h0) { var m0 = document.createElement('span'); m0.className = 'bl0';
              if (d0) d0.insertBefore(m0, d0.firstChild); else h0.insertBefore(m0, h0.firstChild); }
    if (h1) { var m1 = document.createElement('span'); m1.className = 'bl1';
              if (d1) d1.appendChild(m1);
              else if (h1.matches('.ln') && h1.querySelector('.cd')) h1.querySelector('.cd').appendChild(m1);
              else h1.appendChild(m1); }
  }
  function extent(frag) {
    var q = frag.getBoundingClientRect(), r = q.left, b = q.top, l = q.left;
    function take(rs) {
      for (var i = 0; i < rs.length; i++) {
        if (rs[i].width === 0 && rs[i].height === 0) continue;
        r = Math.max(r, rs[i].right); b = Math.max(b, rs[i].bottom); l = Math.min(l, rs[i].left);
      }
    }
    frag.querySelectorAll('*').forEach(function (n) {
      if (n.matches('.bl0, .bl1, script, p, div')) return;
      // KaTeX: only its outer boxes count, never the hidden MathML copy
      if (n.closest('.katex') && !n.matches('.katex-base, .katex-html > .tag')) return;
      take(n.getClientRects());
    });
    var tw = document.createTreeWalker(frag, NodeFilter.SHOW_TEXT, null), tn, rg = document.createRange();
    while ((tn = tw.nextNode())) {
      if (!tn.nodeValue.replace(/[\s\u200b]/g, '')) continue;
      if (tn.parentElement && tn.parentElement.closest('.katex-mathml')) continue;
      rg.selectNodeContents(tn); take(rg.getClientRects());
    }
    frag.querySelectorAll('p, div').forEach(function (n) {
      var rs = n.getClientRects();
      for (var i = 0; i < rs.length; i++) b = Math.max(b, rs[i].bottom);
    });
    return {right: r - q.left, bottom: b - q.top, left: l - q.left};
  }
  function shrinkFormulas(frag, minScale) {
    var avail = frag.clientWidth, worst = 1;
    frag.querySelectorAll('.math.display').forEach(function (el) {
      var kat = el.querySelector('.katex'); if (!kat) return;
      for (var pass = 0; pass < 4; pass++) {
        var need = el.scrollWidth; if (!(need > avail + 0.5)) break;
        var cur = parseFloat(el.getAttribute('data-scale') || '1');
        var k = Math.max(minScale, cur * avail / need * 0.99); if (k >= cur) break;
        kat.style.fontSize = 'calc(var(--katex-scale) * ' + k.toFixed(4) + 'em)';
        el.setAttribute('data-scale', k.toFixed(3));
      }
      if (el.hasAttribute('data-scale')) worst = Math.min(worst, parseFloat(el.getAttribute('data-scale')));
    });
    return worst;
  }
  function vext(frag) {
    var q = frag.getBoundingClientRect(), fs = parseFloat(getComputedStyle(frag).fontSize);
    var top = Infinity, bot = -Infinity;
    var plain = false, tw = document.createTreeWalker(frag, NodeFilter.SHOW_TEXT, null), tn;
    while ((tn = tw.nextNode())) {
      if (tn.nodeValue.replace(/[\s\u200b]/g, '') && !(tn.parentElement && tn.parentElement.closest('.katex'))) { plain = true; break; }
    }
    if (plain) frag.querySelectorAll('.bl0, .bl1').forEach(function (m) {
      var b = m.getBoundingClientRect().bottom - q.top;
      top = Math.min(top, b - 0.80 * fs); bot = Math.max(bot, b + 0.24 * fs);
    });
    frag.querySelectorAll('.katex .strut, .katex .katex-strut, .fig, svg, img, .hl, .hl-y, .hl-b, .hl-g, mark, table').forEach(function (n) {
      var rs = n.getClientRects();
      for (var i = 0; i < rs.length; i++) {
        if (rs[i].width === 0 && rs[i].height === 0) continue;
        top = Math.min(top, rs[i].top - q.top); bot = Math.max(bot, rs[i].bottom - q.top);
      }
    });
    if (!isFinite(top)) { top = 0; bot = q.height; }
    return {top: top, bottom: bot};
  }
  function measure(frag) {
    var q = frag.getBoundingClientRect(), info = {pid: frag.getAttribute('data-pid'),
      i: +frag.getAttribute('data-i'), kind: frag.getAttribute('data-kind')};
    var m0 = frag.querySelector('.bl0'), m1 = frag.querySelector('.bl1');
    info.w = q.width / PX; info.h = q.height / PX;
    info.bl0 = m0 ? (m0.getBoundingClientRect().bottom - q.top) / PX : null;
    info.bl1 = m1 ? (m1.getBoundingClientRect().bottom - q.top) / PX : null;
    var ext = extent(frag);
    info.needW = ext.right / PX; info.needH = ext.bottom / PX; info.left = ext.left / PX;
    info.overflowX = Math.max(0, ext.right - q.width) / PX;
    info.overflowL = Math.max(0, -ext.left) / PX;
    var clash = 0;     // code comments placed in a column must not run into the code
    frag.querySelectorAll('.ln').forEach(function (ln) {
      var cd = ln.querySelector('.cd'), cm = ln.querySelector('.cmt');
      if (cd && cm && cd.getBoundingClientRect().right > cm.getBoundingClientRect().left + 0.5) clash++;
    });
    info.commentClash = clash;
    info.fs = parseFloat(getComputedStyle(frag).fontSize) / PX;
    var v = vext(frag);
    info.vtop = v.top / PX; info.vbot = v.bottom / PX;
    return info;
  }
  function fitBox(frag) {
    var W = parseFloat(frag.getAttribute('data-w')) * PX, H = parseFloat(frag.getAttribute('data-h')) * PX;
    var base = parseFloat(frag.getAttribute('data-fs'));
    var ks = [1, 0.98, 0.96, 0.94, 0.92, 0.90, 0.88, 0.86, 0.84, 0.82, 0.80, 0.75, 0.70, 0.65, 0.6];
    var chosen = null;
    for (var i = 0; i < ks.length; i++) {
      var k = ks[i];
      frag.style.fontSize = (base * k).toFixed(3) + 'pt';
      var e = extent(frag), v = vext(frag);
      if (e.right <= W + 0.2 && (v.bottom - v.top) <= H + 0.6 && e.left >= -0.2) { chosen = k; break; }
    }
    if (chosen === null) chosen = ks[ks.length - 1];
    frag.setAttribute('data-k', chosen);
    return chosen;
  }
  function findLeaks() {
    var leak = /\$|\\(?:[dt]?frac|begin|end|sqrt|sum|prod|int|cdot|times|lVert|rVert|math(?:bb|rm|cal|bf)|text|left|right|top|approx|[lc]?dots|quad|Rightarrow|alpha|beta|gamma|delta|lambda|sigma|kappa|theta|tau|mu|xi|rho|le|ge|ne|in|to|infty|partial|nabla|hat|bar|tilde|vec|over|underbrace)(?![a-zA-Z])/;
    var walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, null), node;
    while ((node = walker.nextNode())) {
      var p = node.parentElement;
      if (!p || p.closest('code, div.code, .katex, script, style, svg')) continue;
      if (leak.test(node.nodeValue) || /<\/?(?:span|div|p|b|i|u|sup|sub|br|mark|table|td|tr)\b|class\s*=|style\s*=/.test(node.nodeValue))
        report.rawLeaks.push({pid: owner(p), text: node.nodeValue.trim().slice(0, 160)});
    }
  }
  function finish() {
    try {
      document.querySelectorAll('.frag').forEach(function (frag) {
        addMarkers(frag);
        var kind = frag.getAttribute('data-kind'), info;
        if (kind === 'box') { fitBox(frag); }
        var fscale = shrinkFormulas(frag, parseFloat(frag.getAttribute('data-mink')));
        info = measure(frag);
        info.k = kind === 'box' ? parseFloat(frag.getAttribute('data-k')) : 1;
        info.formulaScale = fscale;
        report.frags.push(info);
      });
      findLeaks();
    } catch (err) { report.errors.push({pid: '', tex: '', msg: 'layout script failed: ' + err}); }
    var loaded = {};
    document.fonts.forEach(function (f) { if (f.status === 'loaded') loaded[f.family.replace(/"/g, '')] = 1; });
    report.fonts = Object.keys(loaded).sort().join(', ');
    report.ready = true;
    write();
  }
  try { renderAll(); } catch (err) { report.errors.push({pid: '', tex: '', msg: 'render failed: ' + err}); }
  write();
  void document.body.offsetWidth;
  var loads = [];
  document.fonts.forEach(function (f) { if (/KaTeX/.test(f.family)) loads.push(f.load().then(null, function () { return null; })); });
  Promise.all(loads).then(function () { return document.fonts.ready; }).then(finish, finish);
})();
"""


@dataclass
class FragSpec:
    """One fragment to typeset (built by the composer from a patch and its page)."""

    i: int
    pid: str
    style: str
    kind: str                 # box | slice
    width: float              # layout width (pt)
    height: float | None      # box inner height (pt), None for slices
    font_pt: float
    line_height: str          # CSS value
    classes: list
    css: str
    body: str                 # inner HTML
    min_k: float = MIN_BOX_SCALE


@dataclass
class FragResult:
    spec: Any
    w: float
    h: float
    bl0: float | None
    bl1: float | None
    k: float
    formula_scale: float
    overflow_x: float
    overflow_l: float
    comment_clash: int
    fs: float
    page_index: int = -1                       # page of the printed fragment PDF
    ink: fitz.Rect | None = None             # ink box on that page (fragment coordinates, pt)
    rows: list = field(default_factory=list)   # [(y0, y1)] ink rows (text lines, displays ...)
    cuts: list = field(default_factory=list)   # [(y_cut, ink_bottom_above, ink_top_below, rows_above)]


@dataclass
class FragRender:
    results: dict                              # patch id -> FragResult
    doc: fitz.Document | None
    report: dict
    problems: list
    warnings: list


_REPORT_RE = re.compile(r'<script type="application/json" id="render-report">(.*?)</script>', re.S)


def fragments_html(specs: Sequence[FragSpec], katex_dir: Path | None, page_w: float, page_h: float,
                   katex_scale: float = 1.0, with_script: bool = True) -> str:
    css = FRAG_CSS % {"pw": page_w, "ph": page_h, "serif": SERIF_FONT, "sans": SANS_FONT,
                      "mono": MONO_FONT, "ks": katex_scale}
    parts = ['<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">', "<title>fragments</title>"]
    if katex_dir is not None:
        uri = Path(katex_dir).resolve().as_uri()
        parts.append(f'<link rel="stylesheet" href="{uri}/katex.min.css">')
    parts.append(f'<style id="frag-css">{css}</style>')
    if with_script and katex_dir is not None:
        parts.append(f'<script src="{Path(katex_dir).resolve().as_uri()}/katex.min.js"></script>')
    parts.append("</head><body>")
    for s in specs:
        style = f"width: {s.width:.3f}pt; font-size: {s.font_pt:.3f}pt; line-height: {s.line_height}; " + s.css
        h_attr = f' data-h="{s.height:.3f}"' if s.height is not None else ""
        parts.append(f'<div class="fpage"><div class="{" ".join(s.classes)}" data-i="{s.i}" '
                     f'data-pid="{html.escape(s.pid)}" data-kind="{s.kind}" data-w="{s.width:.3f}"'
                     f'{h_attr} data-fs="{s.font_pt:.3f}" data-mink="{s.min_k}" style="{html.escape(style)}">'
                     f"{s.body}</div></div>")
    if with_script:
        parts.append(f"<script>{FRAG_JS}</script>")
    parts.append("</body></html>")
    return "\n".join(parts)


def needs_katex(specs: Sequence[FragSpec]) -> bool:
    return any('class="math' in s.body for s in specs)


def render_fragments(specs: Sequence[FragSpec], chrome: Chrome, work: Path, katex_dir: Path | None, *,
                     print_pdf: bool = True, katex_scale: float = 1.0, max_strip_h: float = 760.0) -> FragRender:
    """Measure (and print) every fragment.  Problems are fatal for a build; warnings are not."""
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    problems: list[str] = []
    warns: list[str] = []
    if not specs:
        return FragRender({}, None, {"total": 0}, [], [])
    if needs_katex(specs) and katex_dir is None:
        return FragRender({}, None, {"total": 0}, ["the patches contain math but KaTeX is not installed: "
                                                    "run `surgical-pdf fetch-katex`"], [])
    page_w = max(s.width for s in specs) + 4
    html1 = work / "fragments_measure.html"
    html1.write_text(fragments_html(specs, katex_dir, page_w, 2400.0, katex_scale), encoding="utf-8")
    dom = chrome.dump_dom(html1)
    m = _REPORT_RE.search(dom)
    if not m:
        raise RenderError("fragment render report missing (the layout script did not run)")
    report = json.loads(m.group(1))
    if not report.get("ready"):
        problems.append("fonts were not ready when the fragment DOM was dumped")
    if report.get("total") and "KaTeX_Main" not in report.get("fonts", ""):
        problems.append(f"KaTeX fonts not loaded (loaded: {report.get('fonts')!r})")
    for e in report.get("errors", []):
        problems.append(f"KaTeX error in {e.get('pid') or '?'}: {e.get('msg')} :: {e.get('tex', '')[:140]}")
    if report.get("katexErrorNodes"):
        problems.append(f"{report['katexErrorNodes']} .katex-error node(s) in the fragments")
    for leak in report.get("rawLeaks", []):
        problems.append(f"raw LaTeX/markup leak in {leak.get('pid') or '?'}: {leak.get('text')!r}")
    by_i = {s.i: s for s in specs}
    results: dict[str, FragResult] = {}
    for info in report.get("frags", []):
        spec = by_i[info["i"]]
        r = FragResult(spec=spec, w=info["w"], h=info["h"], bl0=info.get("bl0"), bl1=info.get("bl1"),
                       k=float(info.get("k") or 1), formula_scale=float(info.get("formulaScale") or 1),
                       overflow_x=float(info.get("overflowX") or 0), overflow_l=float(info.get("overflowL") or 0),
                       comment_clash=int(info.get("commentClash") or 0), fs=float(info.get("fs") or spec.font_pt))
        results[spec.pid] = r
        pid = spec.pid
        if spec.kind == "box" and r.k < spec.min_k - 1e-6:
            problems.append(f"{pid}: replacement does not fit target_rect even at {spec.min_k}x "
                            f"(would need about {r.k:.2f}x) -- enlarge the box or use slice_replace")
        if r.overflow_x > 0.6 or r.overflow_l > 0.6:
            problems.append(f"{pid}: content is {max(r.overflow_x, r.overflow_l):.1f} pt wider than its "
                            f"{spec.width:.1f} pt column (horizontal overflow)")
        if r.formula_scale < spec.min_k - 1e-6:
            problems.append(f"{pid}: a display formula had to shrink to {r.formula_scale:.2f}x (< {spec.min_k})")
        if r.comment_clash:
            problems.append(f"{pid}: {r.comment_clash} code line(s) run into their comment column")
        if spec.kind == "slice" and r.h > max_strip_h:
            problems.append(f"{pid}: replacement strip is {r.h:.0f} pt tall -- split it into two patches")
    for s in specs:
        if s.pid not in results:
            problems.append(f"{s.pid}: no measurement came back from Chrome")
    if not print_pdf or (problems and not results):
        return FragRender(results, None, report, problems, warns)

    # ---- print the measured DOM (scripts removed, fitted sizes baked in) as vector PDF
    page_h = max((r.h for r in results.values()), default=100) + 40      # drawings may hang below their box
    dom2 = re.sub(r"<script\b.*?</script>", "", dom, flags=re.S)
    css = FRAG_CSS % {"pw": page_w, "ph": page_h, "serif": SERIF_FONT, "sans": SANS_FONT, "mono": MONO_FONT,
                      "ks": katex_scale}
    dom2 = re.sub(r'<style id="frag-css">.*?</style>', lambda _m: f'<style id="frag-css">{css}</style>', dom2,
                  count=1, flags=re.S)
    html2 = work / "fragments_print.html"
    html2.write_text(dom2, encoding="utf-8")
    pdf = work / "fragments.pdf"
    chrome.print_pdf(html2, pdf)
    doc = fitz.open(pdf)
    order = [s for s in specs if s.pid in results]
    if doc.page_count != len(order):
        problems.append(f"fragment PDF has {doc.page_count} pages for {len(order)} fragments "
                        "(a fragment broke across pages)")
    fonts_seen = set()
    for idx, s in enumerate(order):
        if idx >= doc.page_count:
            break
        r = results[s.pid]
        r.page_index = idx
        page = doc[idx]
        ink = None
        for item in page.get_bboxlog():
            q = fitz.Rect(item[1])
            if q.is_empty or q.width <= 0 or q.height <= 0:
                continue
            if q.x0 < -1 or q.y0 < -1 or q.x0 > page_w + 1:
                continue
            ink = q if ink is None else ink | q
        r.ink = ink
        if s.kind == "slice":
            r.rows = fragment_rows(page, page_w)
            r.cuts = [((a[1] + b[0]) / 2, a[1], b[0], i + 1)
                      for i, (a, b) in enumerate(zip(r.rows, r.rows[1:])) if b[0] - a[1] >= 1.0]
        if ink is not None:
            if ink.y1 > page_h or ink.y0 < -40:
                problems.append(f"{s.pid}: ink {rect_list(ink)} leaves the {page_h:.0f} pt fragment page "
                                "and would be cut off")
            if ink.y1 > r.h + 1.2 or ink.y0 < -1.2:
                warns.append(f"{s.pid}: printed ink {rect_list(ink)} leaves the measured box "
                             f"0..{r.h:.1f} pt (kept, clip widened)")
        for f in page.get_fonts():
            fonts_seen.add(f[3])
    report["pdf_fonts"] = sorted(fonts_seen)
    bad_fonts = [f for f in fonts_seen if re.search(r"DejaVu|Noto|FreeSerif|FreeSans|Ubuntu", f)]
    if bad_fonts:
        warns.append(f"fallback fonts used in fragments (glyphs missing from the chosen fonts?): {sorted(bad_fonts)}")
    return FragRender(results, doc, report, problems, warns)


def fragment_rows(page, page_w: float) -> list[tuple[float, float]]:
    """Ink rows of a printed fragment page: merged vertical extents of its glyphs and non-text
    marks.  A strip may only be split in the whitespace between two rows."""
    ivs = []
    for _bi, _l, _s, c in iter_chars(page):
        if not c["c"].strip():
            continue
        b = fitz.Rect(c["bbox"])
        if b.is_empty or b.height <= 0:
            continue
        ivs.append((b.y0, b.y1))
    for kind, rect in page.get_bboxlog():
        if "text" in kind:
            continue
        q = fitz.Rect(rect)
        if q.is_empty or q.width <= 0 or q.height <= 0 or q.x0 < -1 or q.y0 < -1 or q.x0 > page_w + 1:
            continue
        ivs.append((q.y0, q.y1))
    rows: list[list[float]] = []
    for a, b in sorted(ivs):
        if rows and a <= rows[-1][1] + 0.3:
            rows[-1][1] = max(rows[-1][1], b)
        else:
            rows.append([a, b])
    return [(round(a, 2), round(b, 2)) for a, b in rows]


def html_to_pdf(html_text: str, pdf_path: Path, chrome: Chrome | None = None, work: Path | None = None) -> Path:
    """Print a self-contained HTML document to a vector PDF (used by the demo generator)."""
    chrome = chrome or Chrome()
    work = Path(work) if work else Path(tempfile.mkdtemp(prefix="surgical-pdf-html-"))
    work.mkdir(parents=True, exist_ok=True)
    src = work / "document.html"
    src.write_text(html_text, encoding="utf-8")
    return chrome.print_pdf(src, Path(pdf_path))
