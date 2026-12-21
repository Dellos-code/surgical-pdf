# Patch spec, version 1

A patch spec is one JSON document that says *what* to replace on *which* page and *with what*.
`surgical-pdf validate` checks it, `surgical-pdf apply` executes it, and the MCP tools
`validate_patches` / `apply_patches` take the same object inline.

All coordinates are **PDF points** (1/72 in) in the page's own coordinate system: origin at the
**top-left** of the page, x to the right, y downwards, exactly as `surgical-pdf inspect` and the
coordinate-grid guides report them. Pages are **1-based**.

```json
{
  "version": 1,
  "description": "free text, ignored",
  "defaults": { "font_pt": 11, "font_family": "\"Liberation Serif\", serif", "katex_scale": 1.0 },
  "forbidden_patterns": ["TODO", "FIXME"],
  "patches": [
    { "id": "eq3-sign", "page": 1, "mode": "box_replace",
      "target_rect": [72, 360, 472, 398], "style": "formula_display", "align": "center",
      "content": "$$r_{k+1} = r_k - \\alpha_k\\, A\\, p_k$$" },
    { "id": "listing", "page": 2, "mode": "slice_replace", "slice_y": [376, 436], "style": "code_block",
      "content": "```python\n        z = M_inv(r)\n        rz_new = r @ z\n```" },
    { "id": "fig-1", "page": 3, "mode": "figure_replace", "target_rect": [147.6, 168, 447.6, 358],
      "fill": "#FFFFFF", "svg": "<svg xmlns='http://www.w3.org/2000/svg' width='300' height='190'>...</svg>" }
  ]
}
```

A bare JSON list of patches is accepted as shorthand for `{"version": 1, "patches": [...]}`.

## Top level

| key | type | meaning |
|---|---|---|
| `version` | `1` | required for forward compatibility (a missing version means 1) |
| `patches` | list | the patches (see below) |
| `defaults` | object | `font_family`, `mono_family`, `font_pt`, `katex_scale`, `style` applied to every patch that does not set them |
| `forbidden_patterns` | list of regex | no patch text may match; after the build, a patched page may not contain *more* matches than its original page |
| `description` | string | ignored |

## The three modes

### `box_replace` — replace what is inside a rectangle

* Needs `target_rect: [x0, y0, x1, y1]`.
* Every glyph whose font box centre lies inside the rectangle is removed by per-glyph
  micro-redaction; images and vector graphics are never touched. Glyphs only *partly* inside are
  reported as a problem (pick a rectangle that encloses whole glyphs; `inspect --rect` shows what a
  rectangle would remove).
* The rectangle is painted with `fill` (default: the background colour found under it — a vector
  fill that covers it, else the dominant light colour of the rendered original). `"fill": "none"`
  paints nothing.
* The new content is typeset to the rectangle's width (minus `padding_pt`) and placed:
  * horizontally by `align`; with no `align`, a short replacement (a sign, a symbol, a number) is
    centred on the removed ink and a longer one starts where the removed ink started;
  * vertically on the removed text's first baseline (`valign: "baseline"`, the default for a single
    line), or `top` / `middle` / `bottom` of the box. Display math aligns on the formula's own
    baseline.
* Nothing else on the page moves. Content that does not fit is shrunk down to 0.88× at most and is
  otherwise reported as an overflow problem before anything is written.
* Empty `content` erases (a warning, not a problem). `erase_extra: [[x0,y0,x1,y1], ...]` removes the
  glyphs of further rectangles too — for example a stray character below a page frame.

### `slice_replace` — replace a horizontal band and reflow the rest

* Needs `slice_y: [y0, y1]`. Both cut lines must run through white space: the profiler lists the
  safe gaps (`safe_cut_gaps`) and the guide shows them as green bars in the margins. A cut through
  any glyph is a problem.
* The band between the cut lines is replaced by the new content, typeset to the width of the text
  column. By default the strip starts where the band's text starts — for a code listing, where the
  whole listing starts — so patch code is written with its real indentation; `x_bounds:
  [x_left, x_right]` overrides this.
* The new strip is aligned on the band's first baseline. Everything below moves up or down by the
  difference. On a framed page only the inside of the frame moves; the frame, the margins and the
  footer stay where they are. If the page overflows, it is first shrunk (down to 0.94×), then
  continued on an inserted page whose footer reads `<n> (cont.)`.
* Two slices may touch (`[300, 360]` and `[360, 400]`) but not overlap.

### `figure_replace` — replace a drawing

* Takes `target_rect` (box behaviour) or `slice_y` (slice behaviour) and an inline `svg`.
* The box is painted with `fill` first, so the old vector artwork disappears under it; glyphs inside
  are removed as for `box_replace`. A figure box may cross a page frame's rule: the covered stretch
  of the rule is drawn again afterwards.
* SVG `width`/`height` without a unit (or in `px`) mean **points**, like every other coordinate in
  the spec; a root without `viewBox` gets one, so the drawing scales. With no `align`/`valign` the
  figure sits at the box's top-left corner.
* The SVG is sanitised: no scripts, event handlers, `foreignObject`, links, external images or
  `url()` references other than `url(#local-id)`.

## Patch keys

| key | type | default | notes |
|---|---|---|---|
| `id` | string | — | required; `[A-Za-z0-9][A-Za-z0-9._:-]{0,63}`, unique |
| `page` | int | — | required; 1-based |
| `mode` | string | — | required; `box_replace`, `slice_replace`, `figure_replace` |
| `target_rect` | `[x0,y0,x1,y1]` | — | box geometry |
| `slice_y` | `[y0,y1]` | — | slice geometry |
| `x_bounds` | `[xl,xr]` | text column | slice geometry only |
| `content` | string | `""` | light markup, see below |
| `svg` | string | — | inline `<svg>` |
| `style` | string | `body_prose` (`figure` for figures) | `body_prose`, `bullet_item`, `formula_inline`, `formula_display`, `code_block`, `table`, `figure`, `heading`, `caption` |
| `font_pt` | number 3..72 | size of the removed text | |
| `font_family` | CSS font list | class of the removed text (serif/sans/mono) | |
| `line_height` | number or CSS length | pitch of the removed lines | a number > 4 means points, ≤ 4 a multiple |
| `align` | `left`/`center`/`right`/`justify` | see the modes | |
| `valign` | `baseline`/`top`/`middle`/`bottom` | `baseline` for one removed line | |
| `padding_pt` | number or `[t,r,b,l]` | 0 | |
| `nudge_pt` | `[dx,dy]` | `[0,0]` | final manual shift, ±24 pt |
| `baseline_y` | number | — | put the first baseline exactly here |
| `fill` | `#RRGGBB` or `none` | detected | box geometry |
| `css` | string | — | extra CSS declarations (whitelisted properties) |
| `erase_extra` | list of rects | `[]` | box geometry |
| `note` | string | — | free text, kept in the report |

Unknown keys are rejected with a "did you mean" suggestion.

## Content markup

* Paragraphs separated by a blank line; `- item` / `1. item` bullets.
* `$inline math$` and `$$display math$$` in TeX, rendered by KaTeX (a literal dollar sign is `\$`).
  The pre-flight rejects KaTeX errors and TeX that leaked outside math (`\alpha` typed as text).
* Fenced code: <code>```python</code> … <code>```</code> with a tiny built-in highlighter (python,
  matlab/octave, c-like, shell, julia; `plain` turns highlighting off, `serif` sets the code in the
  text font and colours only comments).
* `` `inline code` ``, `**bold**`, `*italic*`, pipe tables with alignment rows.
* A small HTML subset: `b strong i em u s sub sup small mark br span div p code table thead tbody
  tr th td`, attributes `class`, `style` (whitelisted CSS properties), `colspan`, `rowspan`.

## What the build guarantees

`apply` refuses to write anything when the schema, the geometry or the typesetting pre-flight
report a problem. After writing, it re-opens the written file and checks:

1. **Untouched pages are verbatim** — byte-identical content streams (or, with a binding gutter, a
   single unchanged form XObject placement).
2. **Glyph integrity** — every kept glyph of a patched page is present at the position the layout
   plan predicts (after shifts and shrink), no removed glyph survived, and no glyph appeared outside
   the replacement zones. Glyphs whose text extraction changes but whose font and glyph ID do not are
   reported as relabelled, not missing.
3. **Pixel gate** — each output page is rendered and compared with an expected image composed from
   the *original* page through the same layout plan; any differing pixel cluster outside the declared
   zones fails the build. Moved content may never overlap the fixed frame/margin/footer regions.
4. **Forbidden patterns** do not increase on any patched page.

The layout plan is saved next to the output as `<output>.surgical.json`, so
`surgical-pdf verify original.pdf patched.pdf` can repeat every check later and also detects a
patched file (or an original) that changed since the build.

## MCP setup

Install with the MCP extra, then register the stdio server:

```bash
pip install -e ".[mcp]"
claude mcp add surgical-pdf -- surgical-pdf-mcp
```

Cursor (`~/.cursor/mcp.json` or `.cursor/mcp.json` in a project):

```json
{
  "mcpServers": {
    "surgical-pdf": {
      "command": "surgical-pdf-mcp",
      "env": { "SURGICAL_PDF_ROOT": "/path/to/your/documents" }
    }
  }
}
```

`SURGICAL_PDF_ROOT` is optional; when set, the tools refuse every path outside that directory tree.
The tools are `profile_pdf`, `render_coordinate_guide`, `validate_patches`, `apply_patches` and
`verify_pdf`; their arguments are described in the tool schemas the server publishes.
