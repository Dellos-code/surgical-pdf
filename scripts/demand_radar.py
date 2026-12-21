#!/usr/bin/env python3
"""Read-only demand radar: recent public questions about the problems surgical-pdf solves.

    python scripts/demand_radar.py --days 30 --output radar.md

Searches two public, unauthenticated JSON APIs -- Hacker News (Algolia) and Stack Overflow
(StackExchange) -- and prints a Markdown digest of matching threads with title, link and date.

It only ever sends GET requests to the two hosts in ``ALLOWED_HOSTS``.  It has no credentials and no
code that could post, comment, vote or log in.  Standard library only.

Exit codes: 0 digest written (possibly empty), 1 every request failed, 2 usage error.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import gzip
import html
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HN_API = "https://hn.algolia.com/api/v1/search_by_date"
SE_API = "https://api.stackexchange.com/2.3/search/advanced"
ALLOWED_HOSTS = frozenset({"hn.algolia.com", "api.stackexchange.com"})
QUERIES = (
    '"in-place" pdf',
    "pymupdf redact shift",
    "mcp server edit pdf",
    "replace text pdf preserve layout",
)
PER_QUERY = 30
TIMEOUT = 20
MAX_BACKOFF = 60
HEADERS = {"User-Agent": "demand-radar/1.0 (read-only search)", "Accept": "application/json", "Accept-Encoding": "gzip"}


@dataclasses.dataclass(frozen=True)
class Thread:
    source: str
    title: str
    url: str
    date: dt.date


# ----------------------------------------------------------------------------- fetching
def fetch_json(url: str) -> dict:
    """GET one JSON document from an allowed host."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in ALLOWED_HOSTS:
        raise ValueError(f"refusing to contact {parts.scheme}://{parts.hostname}")
    request = urllib.request.Request(url, headers=HEADERS, method="GET")
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        body = response.read()
    if body[:2] == b"\x1f\x8b":  # StackExchange compresses every response
        body = gzip.decompress(body)
    return json.loads(body)


def _day(timestamp: int) -> dt.date:
    return dt.datetime.fromtimestamp(int(timestamp), dt.timezone.utc).date()


def _plain(markup: str | None) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", markup or "")).split())


def matches(query: str, text: str) -> bool:
    """True when every word and every "quoted phrase" of `query` occurs in `text`.

    Both APIs rank loosely, so their results are filtered again here.  Case and hyphens are ignored,
    and words match inside longer ones ("redact" finds "redaction")."""

    def norm(s: str) -> str:
        return " ".join(s.lower().replace("-", " ").split())

    haystack = norm(text)
    return all(norm(phrase or word) in haystack for phrase, word in re.findall(r'"([^"]+)"|(\S+)', query))


def search_hacker_news(query: str, since: int) -> list[Thread]:
    params = {
        "query": query,
        "tags": "(story,comment)",
        "numericFilters": f"created_at_i>{since}",
        "hitsPerPage": PER_QUERY,
    }
    data = fetch_json(f"{HN_API}?{urllib.parse.urlencode(params)}")
    found = []
    for hit in data.get("hits", []):
        title = _plain(hit.get("title") or hit.get("story_title")) or "(untitled)"
        text = " ".join([title, _plain(hit.get("story_text")), _plain(hit.get("comment_text"))])
        if not matches(query, text):
            continue
        if hit.get("comment_text"):
            title = f"Comment on: {title}"
        url = f"https://news.ycombinator.com/item?id={int(hit['objectID'])}"
        found.append(Thread("Hacker News", title, url, _day(hit["created_at_i"])))
    return found


def search_stack_overflow(query: str, since: int) -> list[Thread]:
    params = {
        "order": "desc",
        "sort": "creation",
        "q": query,
        "fromdate": since,
        "pagesize": PER_QUERY,
        "site": "stackoverflow",
        "filter": "withbody",
    }
    data = fetch_json(f"{SE_API}?{urllib.parse.urlencode(params)}")
    if data.get("backoff"):  # the API asks clients to pause before the next call
        time.sleep(min(int(data["backoff"]), MAX_BACKOFF))
    found = []
    for item in data.get("items", []):
        title = _plain(item.get("title")) or "(untitled)"
        if matches(query, " ".join([title, _plain(item.get("body")), *item.get("tags", [])])):
            url = f"https://stackoverflow.com/q/{int(item['question_id'])}"
            found.append(Thread("Stack Overflow", title, url, _day(item["creation_date"])))
    return found


SOURCES = {"Hacker News": search_hacker_news, "Stack Overflow": search_stack_overflow}


def collect(queries=QUERIES, *, since: int) -> tuple[dict[str, list[Thread]], list[str]]:
    """Threads per query (newest first, each thread listed once) and the requests that failed."""
    seen: set[str] = set()
    results: dict[str, list[Thread]] = {}
    failures: list[str] = []
    for query in queries:
        threads: list[Thread] = []
        for name, search in SOURCES.items():
            try:
                threads += search(query, since)
            except (OSError, ValueError, KeyError, TypeError) as exc:  # URLError and JSON errors included
                failures.append(f"{name}, {query}: {type(exc).__name__}: {exc}")
        fresh = [t for t in threads if t.url not in seen]
        seen.update(t.url for t in fresh)
        results[query] = sorted(fresh, key=lambda t: (t.date, t.url), reverse=True)
    return results, failures


# ----------------------------------------------------------------------------- the digest
def escape(text: str) -> str:
    """Thread titles are written by strangers: show them as plain text, never as Markdown or HTML."""
    return re.sub(r"([\\`*_{}\[\]()<>#+!|~&@])", r"\\\1", " ".join(text.split()))


def render(results: dict[str, list[Thread]], failures: list[str], *, days: int, today: dt.date) -> str:
    total = sum(map(len, results.values()))
    lines = [
        f"# Demand radar, {today.isoformat()}",
        "",
        f"{total} thread(s) from the last {days} day(s) on Hacker News and Stack Overflow. Read-only search; "
        "nothing was posted.",
    ]
    for query, threads in results.items():
        lines += ["", f"## `{query}`", ""]
        lines += [f"- {t.date.isoformat()} | {t.source} | [{escape(t.title)}]({t.url})" for t in threads]
        if not threads:
            lines.append("No matching threads.")
    if failures:
        lines += ["", "## Requests that failed", "", "Results above are incomplete.", ""]
        lines += [f"- {escape(f)}" for f in failures]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only digest of recent public questions about in-place PDF editing.")
    ap.add_argument("--days", type=int, default=30, help="how far back to search (1-365, default 30)")
    ap.add_argument("--output", "-o", type=Path, help="write the digest here instead of stdout")
    args = ap.parse_args(argv)
    if not 1 <= args.days <= 365:
        ap.error("--days must be between 1 and 365")
    now = dt.datetime.now(dt.timezone.utc)
    results, failures = collect(since=int((now - dt.timedelta(days=args.days)).timestamp()))
    digest = render(results, failures, days=args.days, today=now.date())
    if args.output:
        args.output.write_text(digest, encoding="utf-8")
    else:
        print(digest, end="")
    for failure in failures:
        print(f"warning: {failure}", file=sys.stderr)
    return 1 if len(failures) == len(QUERIES) * len(SOURCES) else 0


if __name__ == "__main__":
    sys.exit(main())
