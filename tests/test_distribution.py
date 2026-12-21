"""Package metadata, MCP manifests and workflows: consistent with each other and with the code."""
from __future__ import annotations

import html
import json
import re
from pathlib import Path

import pytest

import surgical_pdf

ROOT = Path(__file__).resolve().parents[1]
NAME = "io.github.Dellos-code/surgical-pdf"
UVX_ARGS = ["--from", "surgical-pdf[mcp]", "surgical-pdf-mcp"]


def read(name):
    return (ROOT / name).read_text(encoding="utf-8")


def active(name):
    """A workflow without its comments."""
    return "\n".join(line.split(" #")[0] for line in read(name).splitlines() if not line.lstrip().startswith("#"))


@pytest.fixture(scope="module")
def project():
    tomllib = pytest.importorskip("tomllib")            # Python 3.11+
    return tomllib.loads(read("pyproject.toml"))["project"]


# ----------------------------------------------------------------------------- manifests
def test_server_json():
    d = json.loads(read("server.json"))
    assert re.fullmatch(r"https://static\.modelcontextprotocol\.io/schemas/[\d-]+/server\.schema\.json", d["$schema"])
    assert d["name"] == NAME and re.fullmatch(r"[a-zA-Z0-9.-]+/[a-zA-Z0-9._-]+", d["name"])
    assert 1 <= len(d["description"]) <= 100                                # limits of the registry schema
    (package,) = d["packages"]
    assert d["version"] == package["version"] == surgical_pdf.__version__
    assert (package["registryType"], package["identifier"]) == ("pypi", "surgical-pdf")
    assert package["transport"] == {"type": "stdio"} and package["runtimeHint"] == "uvx"
    option, script = package["runtimeArguments"]
    assert (option["name"], option["value"]) == ("--from", f"surgical-pdf[mcp]=={surgical_pdf.__version__}")
    assert script["value"] == "surgical-pdf-mcp"
    source = read("src/surgical_pdf/mcp_server.py") + read("src/surgical_pdf/renderer.py")
    assert all(f'"{v["name"]}"' in source for v in package["environmentVariables"])


def test_registry_ownership_marker_is_in_the_pypi_readme(project):
    assert project["readme"] == "README.md" and f"mcp-name: {NAME} " in read("README.md")


def test_glama_json():
    assert json.loads(read("glama.json")) == {"$schema": "https://glama.ai/mcp/schemas/server.json",
                                              "maintainers": ["Dellos-code"]}


def test_client_snippets_are_valid_and_identical_everywhere():
    readme = re.findall(r"```json\n(.*?)```", read("README.md"), re.S)
    site = [html.unescape(b) for b in re.findall(r"<pre[^>]*><code>(.*?)</code></pre>", read("site/index.html"), re.S)]
    configs = [json.loads(b) for b in readme + site if '"mcpServers"' in b]
    assert len(configs) == 4                                                # Claude Desktop and Cursor, twice
    for c in configs:
        server = c["mcpServers"]["surgical-pdf"]
        assert server["command"] == "uvx" and server["args"] == UVX_ARGS
    command = 'claude mcp add surgical-pdf -- uvx --from "surgical-pdf[mcp]" surgical-pdf-mcp'
    assert command in read("README.md") and command in site


# ----------------------------------------------------------------------------- pyproject.toml
def test_project_metadata(project):
    assert project["version"] == surgical_pdf.__version__
    assert project["scripts"]["surgical-pdf-mcp"] == "surgical_pdf.mcp_server:main"
    assert project["license"] == "AGPL-3.0-only"
    assert not [c for c in project["classifiers"] if c.startswith("License ::")]    # setuptools refuses both
    assert set(project["urls"]) == {"Homepage", "Repository", "Documentation", "Issues", "Commercial License"}
    for url in project["urls"].values():                                    # links into the repository resolve
        path = url.partition("/blob/main/")[2]
        assert not path or (ROOT / path).is_file(), url


def test_supported_pythons_are_the_tested_ones(project):
    claimed = re.findall(r"Python :: (3\.\d+)", " ".join(project["classifiers"]))
    tested = re.findall(r'"(3\.\d+)"', re.search(r"python-version: (\[.*\])", read(".github/workflows/ci.yml")).group(1))
    assert claimed == tested and project["requires-python"] == f">={claimed[0]}"


def test_readme_links_work_on_pypi():
    targets = re.findall(r"\]\(([^)]+)\)", read("README.md"))
    assert targets and all(t.startswith("https://") for t in targets)        # relative links break there
    repo = r"https://(?:github\.com/Dellos-code/surgical-pdf/blob|raw\.githubusercontent\.com/Dellos-code/surgical-pdf)/main/"
    local = [re.sub(repo, "", t) for t in targets if re.match(repo, t)]
    assert len(local) >= 10 and all((ROOT / p).is_file() for p in local)


# ----------------------------------------------------------------------------- workflows
def test_radar_is_manual_and_cannot_write():
    text = active(".github/workflows/radar.yml")
    assert "workflow_dispatch:" in text and "schedule:" not in text and "cron:" not in text
    assert re.search(r"^permissions:\n  contents: read\n\n", text, re.M) and "write" not in text
    assert "secrets." not in text and "# schedule:" in read(".github/workflows/radar.yml")


def test_publish_uses_trusted_publishing_behind_the_gates():
    text = active(".github/workflows/publish.yml")
    assert "types: [published]" in text and "workflow_dispatch:" in text
    assert "needs: [gate, build]" in text and "id-token: write" in text
    for step in ("pytest", "scripts/leak_audit.py", "python -m build", "twine check", "pypa/gh-action-pypi-publish@release/v1"):
        assert step in text, step
    assert "password" not in text and "secrets." not in text
    guide = read("docs/DISTRIBUTION.md")
    assert "| Workflow name | `publish.yml` |" in guide and "| Environment name | `pypi` |" in guide
    assert "name: pypi" in text


def test_pages_deploys_what_the_tests_check():
    text = active(".github/workflows/pages.yml")
    for part in ("branches: [main]", '"site/**"', '"docs/images/**"', "workflow_dispatch:", "contents: read",
                 "pages: write", "id-token: write", "scripts/build_site.py --out _site", "path: _site"):
        assert part in text, part


# ----------------------------------------------------------------------------- the leak audit
def test_contact_address_is_allowed_only_where_it_is_published():
    import leak_audit
    contact = re.search(r"\*\*(\S+@\S+)\*\*", read("COMMERCIAL_LICENSE.md")).group(1)
    for name in ("COMMERCIAL_LICENSE.md", "site/index.html"):
        assert not leak_audit.scan_text(name, contact)
    for name in ("README.md", "docs/DISTRIBUTION.md", "server.json", "site/mupdf-redaction-bug.html"):
        assert leak_audit.scan_text(name, contact) and contact not in read(name)
