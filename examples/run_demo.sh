#!/usr/bin/env bash
# End-to-end demo: generate the flawed handout, patch it, verify it, render BEFORE/AFTER images.
#
#   bash examples/run_demo.sh            # writes build/demo/* and docs/images/*.png
#
# Needs: pip install -e ".[dev]", headless Chrome/Chromium, and KaTeX (`surgical-pdf fetch-katex`).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="${ROOT}/build/demo"
IMAGES="${ROOT}/docs/images"
mkdir -p "${OUT}" "${IMAGES}"

echo "== 0. tools"
surgical-pdf doctor || { echo "doctor reported a missing piece (see above)"; exit 1; }

echo "== 1. generate the flawed demo document"
python "${ROOT}/examples/generate_demo.py" --out "${ROOT}/examples/demo.pdf"

echo "== 2. inspect + validate (with the typesetting pre-flight)"
surgical-pdf inspect "${ROOT}/examples/demo.pdf" --page 1 --rect 72,360,472,398 | tail -n 4
surgical-pdf validate "${ROOT}/examples/demo.pdf" "${ROOT}/examples/demo_patches.json" --preflight

echo "== 3. apply"
rm -rf "${OUT}/previews"
surgical-pdf apply "${ROOT}/examples/demo.pdf" "${ROOT}/examples/demo_patches.json" \
    -o "${OUT}/demo.fixed.pdf" --previews "${OUT}/previews" --preview-dpi 180 --report "${OUT}/report.json"

echo "== 4. independent re-verification (manifest + pixel gate)"
surgical-pdf verify "${ROOT}/examples/demo.pdf" "${OUT}/demo.fixed.pdf" --report "${OUT}/verify.json"

echo "== 5. BEFORE/AFTER images (180 DPI) -> docs/images"
cp "${OUT}/previews/page001_eq3-sign_before_after.png"      "${IMAGES}/demo_box_replace.png"
cp "${OUT}/previews/page002_pcg-refresh-z_before_after.png" "${IMAGES}/demo_slice_replace.png"
cp "${OUT}/previews/page003_descent-arrow_before_after.png" "${IMAGES}/demo_figure_replace.png"
cp "${OUT}/previews/page002_side_by_side.png"               "${IMAGES}/demo_page2_side_by_side.png"
surgical-pdf guide "${ROOT}/examples/demo.pdf" --page 2 --crop 60,330,540,450 \
    --highlight "slice=84,376,523,436" -o "${IMAGES}/demo_guide_crop.png" >/dev/null

echo "done: ${OUT}/demo.fixed.pdf"
ls -1 "${IMAGES}"
