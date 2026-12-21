#!/usr/bin/env python3
"""Generate the demo document: a 3-page, purely vector, English STEM handout with three flaws.

    python examples/generate_demo.py [--out examples/demo.pdf]

The text, code and figure are original to this project.  Every block is positioned absolutely
(in PDF points), so the coordinates in ``demo_patches.json`` do not depend on the browser's line
breaking.  The three deliberate mistakes:

  page 1  equation (3) has the wrong sign:  r_{k+1} = r_k + alpha_k A p_k      -> box_replace
  page 2  the Python listing never refreshes the preconditioned residual z      -> slice_replace
          (the fix needs one more line, so everything below it moves down)
  page 3  the figure labels the gradient as the descent direction (arrow points
          uphill)                                                               -> figure_replace

Needs headless Chrome/Chromium and KaTeX (``surgical-pdf fetch-katex``).
"""
from __future__ import annotations

import argparse
import html
import sys
from pathlib import Path

from surgical_pdf.renderer import Chrome, find_katex, html_to_pdf

W, H = 595.28, 841.89                 # A4 in points
FRAME = (36.0, 36.0, W - 36.0, H - 44.0)
LEFT, RIGHT = 72.0, W - 72.0

CSS = """
@page { size: 595.28pt 841.89pt; margin: 0; }
html, body { margin: 0; padding: 0; }
body { font-family: "Liberation Serif", "Times New Roman", serif; color: #111; }
.page { position: relative; width: 595.28pt; height: 841.89pt; overflow: hidden; page-break-after: always; }
.page:last-child { page-break-after: auto; }
.frame { position: absolute; box-sizing: border-box; border: 0.75pt solid #222; }
.b { position: absolute; left: 72pt; width: 451.28pt; font-size: 11pt; line-height: 15pt; text-align: justify; }
.h1 { font-family: "Liberation Sans", Arial, sans-serif; font-weight: 700; font-size: 18pt; line-height: 22pt; text-align: left; }
.h2 { font-family: "Liberation Sans", Arial, sans-serif; font-weight: 700; font-size: 13pt; line-height: 16pt; text-align: left; }
.sub { font-style: italic; color: #444; text-align: left; }
.eq { position: absolute; left: 72pt; width: 400pt; height: 36pt; display: flex; align-items: center;
      justify-content: center; font-size: 11pt; }
.eqn { position: absolute; left: 480pt; width: 43.28pt; height: 36pt; line-height: 36pt; text-align: right; font-size: 11pt; }
.eq .katex-display { margin: 0; }
.code { position: absolute; left: 84pt; font-family: "Liberation Mono", "Courier New", monospace; font-size: 9.5pt;
        line-height: 12.5pt; white-space: pre; }
.code .kw { color: #0000FF; } .code .cm { color: #008000; } .code .st { color: #A31515; }
.cap { position: absolute; left: 72pt; width: 451.28pt; font-size: 10pt; line-height: 13pt; text-align: center; color: #333; }
.pno { position: absolute; top: 812pt; left: 0; width: 595.28pt; text-align: center; font-size: 10pt; }
table.t { border-collapse: collapse; font-size: 10.5pt; }
table.t td, table.t th { padding: 1.5pt 10pt; border-bottom: 0.5pt solid #999; }
table.t th { font-weight: 700; border-bottom: 0.75pt solid #333; }
"""

JS = r"""
document.querySelectorAll('[data-tex]').forEach(function (el) {
  katex.render(el.getAttribute('data-tex'), el, {displayMode: el.classList.contains('d'), throwOnError: true});
});
"""


def block(top: float, inner: str, cls: str = "b", style: str = "") -> str:
    return f'<div class="{cls}" style="top:{top}pt;{style}">{inner}</div>'


def tex(t: str, display: bool = False) -> str:
    return f'<span class="{"d" if display else "i"}" data-tex="{html.escape(t)}"></span>'


def equation(top: float, t: str, number: int) -> str:
    return (f'<div class="eq" style="top:{top}pt;">{tex(t, True)}</div>'
            f'<div class="eqn" style="top:{top}pt;">({number})</div>')


def frame() -> str:
    x0, y0, x1, y1 = FRAME
    return f'<div class="frame" style="left:{x0}pt;top:{y0}pt;width:{x1 - x0}pt;height:{y1 - y0}pt;"></div>'


def page(n: int, body: str) -> str:
    return f'<div class="page">{frame()}{body}<div class="pno">{n}</div></div>'


def kw(s: str) -> str:
    return f'<span class="kw">{s}</span>'


def cm(s: str) -> str:
    return f'<span class="cm">{html.escape(s)}</span>'


# ----------------------------------------------------------------------------- page 1: the algorithm
P1 = page(1, "".join([
    block(62, "Preconditioned Conjugate Gradient: A Field Guide", "b h1"),
    block(88, "Lecture notes on iterative solvers for sparse symmetric systems", "b sub"),
    block(118, "Large sparse linear systems " + tex("Ax = b") + " with a symmetric positive definite matrix "
          + tex("A") + " appear in finite element models, graph problems and least-squares fits. Direct "
          "factorizations fill in and quickly exhaust memory, while Krylov methods only need products with "
          + tex("A") + ". The conjugate gradient (CG) method builds search directions that are mutually "
          + tex("A") + "-orthogonal, so each step minimizes the energy norm of the error over a growing "
          "subspace. A preconditioner " + tex("M \\approx A") + " clusters the spectrum and reduces the "
          "number of iterations, at the price of one solve with " + tex("M") + " per step."),
    block(236, "1. The iteration", "b h2"),
    block(258, "Start from " + tex("x_0") + ", set " + tex("r_0 = b - Ax_0") + ", " + tex("z_0 = M^{-1} r_0")
          + " and " + tex("p_0 = z_0") + ". For " + tex("k = 0, 1, 2, \\dots") + " repeat:"),
    equation(286, r"\alpha_k = \frac{r_k^{\top} z_k}{p_k^{\top} A\, p_k}", 1),
    equation(326, r"x_{k+1} = x_k + \alpha_k\, p_k", 2),
    equation(362, r"r_{k+1} = r_k + \alpha_k\, A\, p_k", 3),       # FLAW 1: the sign must be minus
    equation(398, r"z_{k+1} = M^{-1} r_{k+1}", 4),
    equation(440, r"\beta_k = \frac{r_{k+1}^{\top} z_{k+1}}{r_k^{\top} z_k}, \qquad p_{k+1} = z_{k+1} + \beta_k\, p_k", 5),
    block(500, "Equation (3) keeps the residual consistent with the new iterate: since "
          + tex("r_{k+1} = b - A x_{k+1}") + ", subtracting " + tex("A") + " times equation (2) from the old "
          "residual gives the update directly, without a second product with " + tex("A") + ". In exact "
          "arithmetic the residuals are mutually " + tex("M^{-1}") + "-orthogonal and the method terminates "
          "in at most " + tex("n") + " steps; in floating point it is used as a genuinely iterative solver."),
    block(590, "2. Choosing a preconditioner", "b h2"),
    block(612, "The Jacobi preconditioner " + tex("M = \\operatorname{diag}(A)") + " is free to build and "
          "often removes the effect of badly scaled unknowns. Incomplete Cholesky factorizations capture "
          "more of the coupling and usually cut the iteration count by a larger factor, while multigrid "
          "preconditioners make the count nearly independent of the mesh size. A useful rule of thumb: "
          "a preconditioner pays off when the time it saves in iterations exceeds the time spent "
          "building and applying it."),
    block(712, "The convergence rate depends on the condition number "
          + tex("\\kappa = \\lambda_{\\max}/\\lambda_{\\min}") + " of the preconditioned operator: the "
          "energy-norm error shrinks at least by the factor "
          + tex("(\\sqrt{\\kappa} - 1)/(\\sqrt{\\kappa} + 1)") + " per iteration."),
]))

# ----------------------------------------------------------------------------- page 2: the code
CODE = "\n".join([
    f"{kw('import')} numpy {kw('as')} np",
    "",
    "",
    f"{kw('def')} pcg(A, b, M_inv, x0, tol=1e-8, max_iter=200):",
    f"    {html.escape(chr(34) * 3)}Preconditioned CG for a symmetric positive definite A.{html.escape(chr(34) * 3)}",
    "    x = x0.copy()",
    "    r = b - A @ x",
    "    z = M_inv(r)",
    "    p = z.copy()",
    "    rz = r @ z",
    f"    {kw('for')} k {kw('in')} range(max_iter):",
    "        Ap = A @ p",
    "        alpha = rz / (p @ Ap)",
    "        x += alpha * p",
    "        r -= alpha * Ap",
    f"        {kw('if')} np.linalg.norm(r) &lt; tol * np.linalg.norm(b):",
    f"            {kw('break')}",
    "        rz_new = r @ z            " + cm("# reuses the previous z"),       # FLAW 2: z is never refreshed
    "        p = z + (rz_new / rz) * p",
    "        rz = rz_new",
    f"    {kw('return')} x, k + 1",
])

P2 = page(2, "".join([
    block(62, "3. A reference implementation", "b h2"),
    block(86, "The listing below follows equations (1)&ndash;(5) line by line. The preconditioner is passed "
          "as a function " + tex("r \\mapsto M^{-1} r") + ", so the same code runs with a diagonal scaling, "
          "an incomplete factorization or a multigrid cycle. Vectors are NumPy arrays and " + tex("A") +
          " may be any object that supports the matrix product operator."),
    f'<div class="code" style="top:166pt;">{CODE}</div>',
    block(440, "Each iteration costs one product with " + tex("A") + ", one application of the "
          "preconditioner, two inner products and three vector updates. Memory use is four vectors besides "
          + tex("A") + " and the preconditioner, which is what makes the method attractive for very large "
          "problems."),
    block(510, "4. Measured iteration counts", "b h2"),
    block(534, "Iterations to reduce the relative residual below " + tex("10^{-8}") + " for the "
          "five-point Laplacian on an " + tex("N \\times N") + " grid:"),
    block(570, '<table class="t"><tr><th>grid</th><th>unknowns</th><th>CG</th><th>Jacobi PCG</th>'
          '<th>IC(0) PCG</th></tr>'
          '<tr><td>64 &times; 64</td><td>4 096</td><td>198</td><td>198</td><td>61</td></tr>'
          '<tr><td>128 &times; 128</td><td>16 384</td><td>392</td><td>392</td><td>117</td></tr>'
          '<tr><td>256 &times; 256</td><td>65 536</td><td>781</td><td>781</td><td>226</td></tr></table>',
          style="left:110pt;width:380pt;"),
    block(660, "On this model problem the diagonal of " + tex("A") + " is constant, so Jacobi scaling "
          "changes nothing; the incomplete Cholesky preconditioner cuts the count by a factor of about "
          "three, and the count still grows like " + tex("N") + ", as the condition number "
          + tex("\\kappa = O(N^2)") + " predicts."),
]))

# ----------------------------------------------------------------------------- page 3: the figure
# level sets of f(x) = 1/2 x^T A x - b^T x (rotated ellipses), the iterate x_k and -- the flaw --
# an arrow along +grad f labelled as the descent direction
FIG_W, FIG_H = 300.0, 190.0
FIG_TOP, FIG_LEFT = 168.0, (W - FIG_W) / 2


def figure_svg(descent: bool) -> str:
    """The demo figure; ``descent=False`` is the flawed version (arrow uphill, wrong label)."""
    cx, cy = 130.0, 100.0
    rings = "".join(
        f'<ellipse cx="{cx}" cy="{cy}" rx="{rx}" ry="{rx * 0.45:.1f}" transform="rotate(-25 {cx} {cy})" '
        f'fill="none" stroke="#7a8ca3" stroke-width="0.8"/>' for rx in (22, 48, 76, 104))
    px, py = 196.0, 62.0                                     # the iterate x_k, on the third ring
    if descent:
        tip, label, lx, ly = (151.0, 100.0), "\u2212\u2207f(x\u2096)", 150.0, 56.0
    else:
        tip, label, lx, ly = (241.0, 24.0), "+\u2207f(x\u2096)", 247.0, 40.0
    color = "#c62828"
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{FIG_W:g}pt" height="{FIG_H:g}pt" '
        f'viewBox="0 0 {FIG_W:g} {FIG_H:g}">'
        '<defs><marker id="head" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
        f'orient="auto"><path d="M0 0L10 5L0 10z" fill="{color}"/></marker></defs>'
        f'<rect x="0.5" y="0.5" width="{FIG_W - 1:g}" height="{FIG_H - 1:g}" fill="none" stroke="#999" '
        'stroke-width="0.5"/>'
        f'{rings}'
        f'<circle cx="{cx}" cy="{cy}" r="2" fill="#333"/>'
        f'<text x="{cx - 8}" y="{cy + 16}" font-family="Liberation Serif, serif" font-style="italic" '
        'font-size="10">x*</text>'
        f'<line x1="{px}" y1="{py}" x2="{tip[0]}" y2="{tip[1]}" stroke="{color}" stroke-width="1.4" '
        'marker-end="url(#head)"/>'
        f'<circle cx="{px}" cy="{py}" r="2.4" fill="#1a1a1a"/>'
        f'<text x="{px + 6}" y="{py + 14}" font-family="Liberation Serif, serif" font-style="italic" '
        'font-size="10">x\u2096</text>'
        f'<text x="{lx}" y="{ly}" font-family="Liberation Serif, serif" '
        f'font-style="italic" font-size="10" fill="{color}" stroke="#ffffff" stroke-width="3" '
        f'paint-order="stroke">{label}</text>'
        f'<text x="{FIG_W - 8:g}" y="{FIG_H - 8:g}" text-anchor="end" font-family="Liberation Sans, sans-serif" '
        'font-size="8" fill="#555">level sets of f</text>'
        '</svg>')


P3 = page(3, "".join([
    block(62, "5. Geometry of a descent step", "b h2"),
    block(86, "For symmetric positive definite " + tex("A") + ", solving " + tex("Ax = b") + " is the same "
          "as minimizing the quadratic " + tex("f(x) = \\tfrac12 x^{\\top} A x - b^{\\top} x") + ", whose "
          "gradient is " + tex("\\nabla f(x) = Ax - b = -r") + ". The level sets are ellipsoids centred at "
          "the solution " + tex("x^{*}") + "; the residual therefore points downhill."),
    f'<div style="position:absolute;left:{FIG_LEFT}pt;top:{FIG_TOP}pt;width:{FIG_W}pt;height:{FIG_H}pt;">'
    f'{figure_svg(descent=False)}</div>',                                 # FLAW 3: uphill arrow
    block(FIG_TOP + FIG_H + 8, "Figure 1. Level sets of the quadratic and the steepest-descent "
          "direction at the iterate.", "cap"),
    block(400, "Steepest descent moves along the residual with the step that minimizes " + tex("f") +
          " on that line. On elongated level sets it zig-zags, because consecutive residuals are "
          "orthogonal. Conjugate gradient instead makes each new direction " + tex("A") + "-conjugate to "
          "all previous ones, which removes the zig-zag and gives convergence in at most " + tex("n") +
          " steps in exact arithmetic."),
    block(490, "6. Practical checklist", "b h2"),
    block(514, "&bull; Check symmetry of " + tex("A") + " and of the preconditioner before blaming the "
          "solver.<br>&bull; Monitor the true residual " + tex("\\lVert b - Ax_k \\rVert") + " now and then: "
          "the recursively updated residual can drift.<br>&bull; Use a relative stopping test so that the "
          "tolerance does not depend on the scale of " + tex("b") + ".<br>&bull; Restarting is never "
          "needed for CG, unlike for GMRES.", style="text-align:left;"),
]))

DOC = (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>PCG field guide</title>'
       f'<link rel="stylesheet" href="{{katex}}/katex.min.css"><style>{CSS}</style>'
       f'<script src="{{katex}}/katex.min.js"></script></head><body>{P1}{P2}{P3}'
       f'<script>{JS}</script></body></html>')


def build(out: Path, katex_dir: Path | None = None, chrome: str | None = None) -> Path:
    kdir = find_katex(katex_dir)
    if kdir is None:
        raise SystemExit("KaTeX not found: run `surgical-pdf fetch-katex` first")
    doc = DOC.replace("{katex}", kdir.resolve().as_uri())
    out.parent.mkdir(parents=True, exist_ok=True)
    html_to_pdf(doc, out, Chrome(chrome))
    import pymupdf
    pdf = pymupdf.open(str(out))
    pdf.set_metadata({"title": "Preconditioned Conjugate Gradient: A Field Guide (surgical-pdf demo)",
                      "author": "surgical-pdf demo", "subject": "synthetic demo document",
                      "creator": "examples/generate_demo.py", "producer": "surgical-pdf"})
    pdf.set_toc([[1, "The iteration", 1], [1, "A reference implementation", 2],
                 [1, "Geometry of a descent step", 3]])
    tmp = out.with_suffix(".tmp.pdf")
    pdf.save(str(tmp), garbage=3, deflate=True)
    pdf.close()
    tmp.replace(out)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=str(Path(__file__).with_name("demo.pdf")))
    ap.add_argument("--katex-dir")
    ap.add_argument("--chrome")
    ap.add_argument("--fixed-svg", action="store_true", help="print the corrected figure SVG and exit")
    a = ap.parse_args(argv)
    if a.fixed_svg:
        print(figure_svg(descent=True))
        return 0
    print(build(Path(a.out), Path(a.katex_dir) if a.katex_dir else None, a.chrome))
    return 0


if __name__ == "__main__":
    sys.exit(main())
