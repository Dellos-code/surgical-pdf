# Distribution checklist

One-time steps that only the repository owner can do. Nothing here posts anywhere on its own.
Checked in December 2026; if a form looks different, the linked page is right and this file is not.

Do steps 1 to 3 in this order: the website and the MCP listings tell people to install the PyPI
package, so the package should exist first.

## 1. PyPI

`.github/workflows/publish.yml` uploads with Trusted Publishing, so there is no token to create or store.

1. Open <https://pypi.org/manage/account/publishing/> and add a **pending publisher** for GitHub:

   | field | value |
   |---|---|
   | PyPI Project Name | `surgical-pdf` |
   | Owner | `Dellos-code` |
   | Repository name | `surgical-pdf` |
   | Workflow name | `publish.yml` |
   | Environment name | `pypi` |

2. Create a GitHub release with the tag `v0.1.0`. The workflow runs the tests, builds the package and
   publishes it. It can also be started by hand (Actions, publish, Run workflow) from `main`.

A pending publisher does **not** reserve the name: until the first upload, somebody else can register
`surgical-pdf` on PyPI. Publish soon after merging.

## 2. GitHub Pages

Settings, Pages, Build and deployment, Source: **GitHub Actions**. Then run the `pages` workflow once
(Actions, pages, Run workflow). Later pushes to `main` that touch `site/` or `docs/images/` deploy by
themselves. Until this setting is on, the workflow fails and nothing is published.

## 3. Official MCP Registry

Needs the PyPI release from step 1, because the registry looks for the `mcp-name:` line of `README.md`
in the package description on PyPI. `server.json` is the manifest.

Install `mcp-publisher` as described in the [quickstart](https://modelcontextprotocol.io/registry/quickstart), then:

```bash
mcp-publisher validate
mcp-publisher login github
mcp-publisher publish
```

Sign in as `Dellos-code`: the server name `io.github.Dellos-code/surgical-pdf` belongs to that account.

## 4. Glama

Open <https://glama.ai/mcp/servers>, choose **Add Server** and enter
`https://github.com/Dellos-code/surgical-pdf`. `glama.json` names `Dellos-code` as maintainer, which is
what the "claim ownership" button checks.

## 5. Curated lists

**[awesome-mcp-servers](https://github.com/punkpeye/awesome-mcp-servers)**: one line in the section for
documents or files, in alphabetical order. The badge works once the Glama listing exists.

```markdown
- [Dellos-code/surgical-pdf](https://github.com/Dellos-code/surgical-pdf) [![Dellos-code/surgical-pdf MCP server](https://glama.ai/mcp/servers/Dellos-code/surgical-pdf/badges/score.svg)](https://glama.ai/mcp/servers/Dellos-code/surgical-pdf) 🐍 🏠 🍎 🪟 🐧 - Edit existing PDFs in place (formulas, code, figures) and verify pixel by pixel that nothing else changed.
```

**[awesome-python](https://github.com/vinta/awesome-python)**: not yet. The list closes pull requests for
repositories younger than three months, or with fewer than 100 stars and no "hidden gem" justification.
Read its CONTRIBUTING.md again before trying, from late March 2027 at the earliest.

```markdown
- [surgical-pdf](https://github.com/Dellos-code/surgical-pdf) - Pixel-verified in-place editing of existing PDFs.
```

**Smithery**: nothing to do. Its accounts, API and CLI were shut down on 31 October 2026 after Arcade.dev
bought it; what remains is a directory without a known way to submit a local server.

## 6. Repository topics and homepage

On the repository page, the gear next to "About". Website: `https://dellos-code.github.io/surgical-pdf/`.
Topics:

```text
pdf, pdf-editor, pdf-editing, pdf-manipulation, pymupdf, mupdf, redaction, katex, typesetting, verification, python, cli, mcp, mcp-server, model-context-protocol, claude, claude-code, cursor, ai-agents
```

Or in one go with the GitHub CLI:

```bash
gh repo edit Dellos-code/surgical-pdf --homepage "https://dellos-code.github.io/surgical-pdf/" --add-topic pdf,pdf-editor,pdf-editing,pdf-manipulation,pymupdf,mupdf,redaction,katex,typesetting,verification,python,cli,mcp,mcp-server,model-context-protocol,claude,claude-code,cursor,ai-agents
```

## 7. Google Search Console

1. At <https://search.google.com/search-console> add a **URL prefix** property:
   `https://dellos-code.github.io/surgical-pdf/`
2. Verify with the HTML file method: put the `google….html` file into `site/` and push.
3. Under Sitemaps, submit `https://dellos-code.github.io/surgical-pdf/sitemap.xml`

Submit the sitemap by hand: crawlers read `robots.txt` only at the root of a host, so the one in `site/`
does not announce it for a project page. Bing Webmaster Tools can import the property from Google.

## Each release

The version is written in `pyproject.toml`, `src/surgical_pdf/__init__.py` and three places in
`server.json`. The tests fail when they differ, and the publish workflow stops when the release tag does
not match. After the PyPI upload, run `mcp-publisher publish` again.

## Demand radar

`.github/workflows/radar.yml` searches Hacker News and Stack Overflow for questions about in-place PDF
editing and shows the matches in the run summary. It only reads, and only runs when you start it. For a
weekly digest, uncomment its `schedule` lines.
