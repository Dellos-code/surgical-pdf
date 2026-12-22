"""The demand radar with canned API answers: no test touches the network."""
from __future__ import annotations

import datetime as dt
import gzip
import io
import json
import re
import urllib.error
import urllib.parse
from pathlib import Path

import demand_radar as R
import pytest

HN = {"hits": [
    {"objectID": "101", "title": "Ask HN: In-place PDF editing?", "created_at_i": 1_790_000_000, "story_text": None},
    {"objectID": "102", "story_title": "Show HN: a viewer", "created_at_i": 1_790_100_000,
     "comment_text": "I want to edit a <i>PDF</i> in&#x2D;place"},
    {"objectID": "103", "title": "Unrelated post about databases", "created_at_i": 1_790_200_000},
]}
SO = {"items": [
    {"question_id": 7, "title": "PyMuPDF &quot;redact&quot; makes text shift", "creation_date": 1_790_300_000,
     "body": "<p>after a redaction</p>", "tags": ["pymupdf"], "link": "https://evil.example/"},
], "quota_remaining": 299}


@pytest.fixture
def web(monkeypatch):
    """Replaces urlopen; records the requests and answers from `answers` (host -> JSON or exception)."""
    class Web:
        answers = {"hn.algolia.com": HN, "api.stackexchange.com": SO}
        requests: list = []

    web = Web()
    web.requests = []

    def urlopen(request, timeout=None):
        assert timeout
        web.requests.append(request)
        answer = web.answers[urllib.parse.urlsplit(request.full_url).hostname]
        if isinstance(answer, Exception):
            raise answer
        body = json.dumps(answer).encode()
        return io.BytesIO(gzip.compress(body) if "stackexchange" in request.full_url else body)

    monkeypatch.setattr(R.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(R.time, "sleep", lambda s: web.requests.append(f"sleep {s}"))
    return web


def test_collect_filters_dedupes_and_links(web):
    results, failures = R.collect(since=1_789_000_000)
    assert not failures and list(results) == list(R.QUERIES)
    assert [(t.title, t.url) for t in results['"in-place" pdf']] == [
        ("Comment on: Show HN: a viewer", "https://news.ycombinator.com/item?id=102"),
        ("Ask HN: In-place PDF editing?", "https://news.ycombinator.com/item?id=101")]
    (thread,) = results["pymupdf redact shift"]
    assert thread.title == 'PyMuPDF "redact" makes text shift'
    assert thread.url == "https://stackoverflow.com/q/7"                    # built from the id, not from `link`
    assert thread.date == dt.date(2026, 9, 25)


def test_only_get_requests_to_the_two_public_apis(web):
    R.collect(since=1_789_000_000)
    assert len(web.requests) == 2 * len(R.QUERIES)
    for r in web.requests:
        assert r.get_method() == "GET" and r.data is None
        assert urllib.parse.urlsplit(r.full_url).hostname in R.ALLOWED_HOSTS
        assert not {"Authorization", "Cookie"} & set(r.headers)
        assert "1789000000" in r.full_url
    for url in ("https://example.com/", "http://hn.algolia.com/api", "https://hn.algolia.com.example.com/"):
        with pytest.raises(ValueError, match="refusing"):
            R.fetch_json(url)
    source = Path(R.__file__).read_text(encoding="utf-8")
    assert not re.search(r"POST|PUT|DELETE|data=|import (requests|http)|os\.environ", source)


def test_backoff_is_respected(web):
    web.answers = {"hn.algolia.com": {"hits": []}, "api.stackexchange.com": {"items": [], "backoff": 12}}
    R.collect(["x"], since=0)
    assert web.requests[-1] == "sleep 12"


@pytest.mark.parametrize("query, text, expected", [
    ('"in-place" pdf', "Editing PDFs in place", True),
    ('"in-place" pdf', "place a PDF in a folder", False),
    ("pymupdf redact shift", "PyMuPDF: redaction SHIFTS text", True),
    ("pymupdf redact shift", "PyMuPDF redaction", False),
])
def test_matches(query, text, expected):
    assert R.matches(query, text) is expected


def test_digest_shows_titles_as_plain_text():
    bad = R.Thread("Hacker News", "a](https://evil.example) <img src=x> @someone\n# b", "https://news.ycombinator.com/item?id=1",
                   dt.date(2026, 12, 1))
    text = R.render({"q": [bad], "empty": []}, ["Stack Overflow, q: HTTPError: 502"], days=7, today=dt.date(2026, 12, 21))
    line = next(ln for ln in text.splitlines() if ln.startswith("- 2026-12-01 | Hacker News | ["))
    assert line.endswith("](https://news.ycombinator.com/item?id=1)")
    assert "a\\]\\(https" in line and "\\<img" in line and "\\@someone" in line and "\\# b" in line
    assert "No matching threads." in text and "Results above are incomplete." in text


def test_main_writes_the_digest(web, tmp_path, capsys):
    out = tmp_path / "radar.md"
    assert R.main(["--days", "7", "--output", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert "3 thread(s) from the last 7 day(s)" in text and "failed" not in text
    assert R.main([]) == 0 and "# Demand radar" in capsys.readouterr().out


def test_failures_are_reported_and_total_failure_is_an_error(web, capsys):
    web.answers = {**web.answers, "api.stackexchange.com": urllib.error.URLError("down")}
    assert R.main([]) == 0
    assert "Requests that failed" in capsys.readouterr().out
    web.answers = dict.fromkeys(web.answers, urllib.error.URLError("down"))
    assert R.main([]) == 1


def test_days_are_checked(web):
    with pytest.raises(SystemExit) as e:
        R.main(["--days", "0"])
    assert e.value.code == 2 and not web.requests
