"""Composition and verification regressions (no Chrome needed: fragments are faked)."""
from __future__ import annotations

import json
import re

import pytest

fitz = pytest.importorskip("pymupdf")

from surgical_pdf import composer as C  # noqa: E402
from surgical_pdf.composer import (  # noqa: E402
    ApplyError, Options, StrokeWidths, apply_patches, box_offsets, check_spec, redaction_keeps_advances,
    remove_glyphs, stroke_widths_of, stroke_widths_restored, validate_geometry,
)
from surgical_pdf.geometry import analyze_page, glyphs_inside, open_pdf  # noqa: E402
from surgical_pdf.schema import validate_spec_data  # noqa: E402
from surgical_pdf.verifier import manifest_path_for, text_leaks, verify_documents  # noqa: E402

from conftest import fake_frag  # noqa: E402

SIGN_BOX = [247, 188, 258, 204]          # the "+" of "r_new = r + a * A p" on every page of normal.pdf
CODE_SLICE = [280, 360]                  # the 4-line code listing, cut lines in white space
FIGURE_BOX = [86, 456, 300, 534]         # arrow figure with its "-g" label


def _glyph_positions(page):
    geo_doc = page.parent
    geo = analyze_page(geo_doc, page.number + 1)
    return [(g.c, round(g.origin[0], 2), round(g.origin[1], 2)) for g in geo.glyphs if not g.space]


# ----------------------------------------------------------------------------- the redaction engine
def test_redaction_engine_keeps_advances():
    """The installed MuPDF must leave the text after a removed glyph where it was."""
    assert redaction_keeps_advances(), C.ENGINE_MESSAGE.format(v=fitz.VersionBind)


def test_engine_check_blocks_unsafe_engines(monkeypatch, normal_pdf):
    monkeypatch.setattr(C, "_ENGINE_OK", False)
    doc = open_pdf(normal_pdf[0])
    geo = analyze_page(doc, 1)
    with pytest.raises(ApplyError, match="shifts the text"):
        remove_glyphs(doc[0], glyphs_inside(geo, SIGN_BOX))


def test_micro_redaction_removes_only_the_target_glyphs(normal_pdf):
    doc = open_pdf(normal_pdf[0])
    before = _glyph_positions(doc[0])
    geo = analyze_page(doc, 1)
    target = glyphs_inside(geo, SIGN_BOX)
    assert "".join(g.c for g in target).strip() == "+"
    assert remove_glyphs(doc[0], target) == len(target)
    doc = fitz.open("pdf", doc.tobytes())
    after = _glyph_positions(doc[0])
    expected = [t for t in before if not (t[0] == "+" and 247 <= t[1] <= 258 and 188 <= t[2] <= 204)]
    assert after == expected
    assert "r_new = r" in doc[0].get_text() and "a * A p" in doc[0].get_text()
    # images and vector graphics are untouched
    assert len(doc[0].get_drawings()) == len(open_pdf(normal_pdf[0])[0].get_drawings())


# ----------------------------------------------------------------------------- fake bold (2 Tr) widths
def test_stroke_widths_restored_on_the_stream():
    original = b"BT /F1 10.56 Tf 2 Tr 0.30171 w (SUM) Tj 0 Tr (x) Tj ET BT /F1 14 Tf 2 Tr .7 w (B) Tj ET"
    widths = stroke_widths_of(original)
    assert widths.by_size == {10.56: 0.30171, 14.0: 0.7}
    redacted = b"BT /F1 10.56 Tf 2 Tr (SU) Tj 0 Tr (x) Tj ET BT /F1 14 Tf 2 Tr (B) Tj ET"
    fixed = stroke_widths_restored(redacted, widths)
    assert b"2 Tr 0.30171 w (SU)" in fixed and b"2 Tr 0.70000 w (B)" in fixed
    assert b"0 Tr (x)" in fixed                                      # fill-only text untouched
    assert stroke_widths_restored(fixed, widths) == fixed            # idempotent
    # no information: the size/35 word-processor convention
    assert StrokeWidths().width_for(10.5) == pytest.approx(0.3)


def test_fakebold_widths_survive_micro_redaction(fakebold_pdf):
    path, lay = fakebold_pdf
    doc = open_pdf(path)
    widths = stroke_widths_of(doc[0].read_contents())
    assert widths.by_size, "fixture has stroked text"
    geo = analyze_page(doc, 1)
    remove_glyphs(doc[0], glyphs_inside(geo, lay["remove_rect"]), widths)
    after = stroke_widths_of(doc[0].read_contents())
    for size, w in widths.by_size.items():
        assert after.by_size.get(size) == pytest.approx(w, abs=1e-4)


def _engine_that_drops_widths(monkeypatch):
    """Simulate a MuPDF whose redaction drops the ``w`` of stroked text runs."""
    real = C._redact_points

    def lossy(page, points):
        real(page, points)
        xref = page.get_contents()[0]
        data = re.sub(rb"(?<![\w.])\d*\.?\d+\s+w\b", b"", page.read_contents())
        page.parent.update_stream(xref, data)
        page.set_contents(xref)
    monkeypatch.setattr(C, "_redact_points", lossy)


def test_restore_follows_the_graphics_state():
    widths = StrokeWidths(by_size={10.56: 0.3})
    kept = b"q .3 w BT /F1 10.56 Tf 2 Tr (A) Tj ET Q"
    assert stroke_widths_restored(kept, widths) == kept                    # already right: untouched
    unknown = b"q .25 w BT /F1 10.56 Tf 2 Tr (A) Tj ET Q"
    assert stroke_widths_restored(unknown, StrokeWidths()) == unknown      # set, origin unknown: keep
    lost = b"q BT /F1 10.56 Tf 2 Tr (A) Tj ET Q"
    assert b"2 Tr 0.30000 w" in stroke_widths_restored(lost, widths)


@pytest.mark.parametrize("restore", [True, False])
def test_pixel_gate_sees_lost_stroke_widths(fakebold_pdf, build, monkeypatch, restore):
    path, lay = fakebold_pdf
    _engine_that_drops_widths(monkeypatch)
    if not restore:
        monkeypatch.setattr(C, "restore_stroke_widths", lambda page, widths=None: None)
    res = build(path, [{"id": "w", "page": 1, "mode": "box_replace", "target_rect": list(lay["remove_rect"])}])
    clusters = res.v.summary["pixel_clusters"]
    assert (clusters == 0) is restore, res.v.problems
    assert res.v.ok is restore


# ----------------------------------------------------------------------------- whole-page builds
def test_box_and_slice_on_a_framed_page(normal_pdf, build):
    path, _ = normal_pdf
    res = build(path, [
        {"id": "sign", "page": 1, "mode": "box_replace", "target_rect": SIGN_BOX},
        {"id": "code", "page": 1, "mode": "slice_replace", "slice_y": CODE_SLICE, "content": "x"},
    ], [("code", 480.0, 100.0, "slice")])
    assert res.geom.problems == []
    assert res.v.ok, res.v.problems
    s = res.v.summary
    assert s["untouched_total"] == s["untouched_verbatim"] == 2
    assert s["kept_missing"] == s["unexpected"] == s["pixel_clusters"] == 0
    assert s["removed_glyphs"] > 40
    rec = res.records[1]
    assert rec.parts == 1 and rec.shrink == 1.0
    # the page object, outline and metadata survive
    assert res.out.get_toc() == open_pdf(path).get_toc()
    assert res.out.metadata["title"] == "Synthetic fixture"


def test_untouched_pages_are_verbatim_and_damage_is_caught(normal_pdf, build):
    path, _ = normal_pdf

    def damage(out):
        out[1].draw_rect(fitz.Rect(300, 420, 303, 423), color=None, fill=(0, 0, 0))

    clean = build(path, [{"id": "code", "page": 1, "mode": "slice_replace", "slice_y": CODE_SLICE,
                          "content": "x"}], [("code", 480.0, 100.0, "slice")])
    assert clean.v.ok
    bad = build(path, [{"id": "code", "page": 1, "mode": "slice_replace", "slice_y": CODE_SLICE,
                        "content": "x"}], [("code", 480.0, 100.0, "slice")], damage=damage)
    assert not bad.v.ok
    assert any("not a verbatim copy" in p for p in bad.v.problems)


@pytest.mark.parametrize("damage_it", [False, True])
def test_pixel_gate_on_a_patched_page(normal_pdf, build, damage_it):
    path, _ = normal_pdf

    def damage(out):        # one small dot in kept white space of the patched page
        out[0].draw_rect(fitz.Rect(450, 600, 454, 604), color=None, fill=(0, 0, 0))

    res = build(path, [{"id": "sign", "page": 1, "mode": "box_replace", "target_rect": SIGN_BOX}],
                damage=damage if damage_it else None)
    assert (res.v.summary["pixel_clusters"] > 0) is damage_it
    assert res.v.ok is not damage_it


@pytest.mark.parametrize("damage_it", [False, True])
def test_pixel_gate_on_a_shrunk_page(dense_pdf, build, damage_it):
    path, _ = dense_pdf

    def damage(out):
        out[0].draw_rect(fitz.Rect(450, 700, 454, 704), color=None, fill=(0, 0, 0))

    res = build(path, [{"id": "p", "page": 1, "mode": "slice_replace", "slice_y": [120, 135], "content": "x"}],
                [("p", 480.0, 60.0, "slice")], damage=damage if damage_it else None)
    rec = res.records[1]
    assert C.MIN_PAGE_SHRINK <= rec.shrink < 1.0 and rec.parts == 1
    assert res.v.ok is not damage_it, res.v.problems


def test_continuation_page_when_shrinking_is_not_enough(dense_pdf, build):
    path, _ = dense_pdf
    res = build(path, [{"id": "p", "page": 1, "mode": "slice_replace", "slice_y": [120, 135], "content": "x"}],
                [("p", 480.0, 160.0, "slice")])
    rec = res.records[1]
    assert rec.parts == 2 and res.out.page_count == 2
    assert "7 (cont.)" in res.out[1].get_text()
    assert res.v.ok, res.v.problems
    # the frame is drawn on the continuation page too
    assert analyze_page(res.out, 2).frame is not None


def test_no_shrink_option_continues_instead(dense_pdf, build):
    path, _ = dense_pdf
    res = build(path, [{"id": "p", "page": 1, "mode": "slice_replace", "slice_y": [120, 135], "content": "x"}],
                [("p", 480.0, 60.0, "slice")], opts=Options(allow_shrink=False))
    assert res.records[1].shrink == 1.0 and res.records[1].parts == 2
    assert res.v.ok, res.v.problems


def test_box_only_page_never_shrinks(dense_pdf, build):
    path, _ = dense_pdf
    res = build(path, [{"id": "b", "page": 1, "mode": "box_replace", "target_rect": [56, 55, 120, 63],
                        "content": "x"}], [("b", 64.0, 8.0, "box", 6.0)])
    rec = res.records[1]
    assert rec.shrink == 1.0 and rec.parts == 1
    assert res.v.ok, res.v.problems


def test_touching_slices_compose(normal_pdf, build):
    path, _ = normal_pdf
    res = build(path, [
        {"id": "a", "page": 1, "mode": "slice_replace", "slice_y": [280, 304], "content": "x"},
        {"id": "b", "page": 1, "mode": "slice_replace", "slice_y": [304, 360], "content": "y"},
    ], [("a", 480.0, 30.0, "slice"), ("b", 480.0, 60.0, "slice")])
    assert res.geom.problems == []
    assert res.v.ok, res.v.problems


def test_shorter_first_slice_does_not_push_later_strips_down(normal_pdf, build):
    """With the first strip 20 pt shorter, everything below it -- the second strip included --
    moves up by exactly 20 pt: no gap is left below the second strip."""
    path, _ = normal_pdf
    patches = [{"id": "a", "page": 1, "mode": "slice_replace", "slice_y": [86, 180], "content": "x"},
               {"id": "b", "page": 1, "mode": "slice_replace", "slice_y": CODE_SLICE, "content": "y"}]
    runs = [build(path, patches, [("a", 480.0, h, "slice"), ("b", 480.0, 80.0, "slice")]) for h in (94.0, 74.0)]
    for r in runs:
        assert r.v.ok, r.v.problems

    def below(rec, y):
        return {round(L.src.y0, 2): L.dy for L in rec.layers if L.kind == "piece" and L.src.y0 >= y - 0.01}

    full, short = (below(r.records[1], 180) for r in runs)
    assert full.keys() == short.keys() and len(full) >= 2
    for y0 in full:
        assert short[y0] - full[y0] == pytest.approx(-20.0, abs=0.01), (y0, full, short)
    zone_b = [max(z.y1 for _, z in r.records[1].zones) for r in runs]
    assert zone_b[1] - zone_b[0] == pytest.approx(-20.0, abs=0.01)


def test_centred_box_is_centred_once(normal_pdf):
    """A fragment that CSS already centred in a box-wide container is not shifted a second time."""
    doc = open_pdf(normal_pdf[0])
    geo = analyze_page(doc, 1)
    rep = validate_spec_data({"patches": [{"id": "c", "page": 1, "mode": "box_replace",
                                           "target_rect": [200, 188, 300, 204], "content": "x",
                                           "align": "center", "padding_pt": 0}]})
    p = rep.spec.patches[0]
    fr = fake_frag("c", 0, 100.0, 16.0, kind="box")
    fr.ink = fitz.Rect(40, 2, 60, 14)               # ink centred inside the fragment already
    x, y, w, h = box_offsets(p, fr, geo)
    assert x + (fr.ink.x0 + fr.ink.x1) / 2 == pytest.approx(250.0, abs=0.01)
    assert x == pytest.approx(200.0, abs=0.01)


def test_figure_replace_on_a_framed_page(normal_pdf, build):
    path, _ = normal_pdf
    res = build(path, [{"id": "fig", "page": 1, "mode": "figure_replace", "target_rect": FIGURE_BOX,
                        "svg": "<svg xmlns='http://www.w3.org/2000/svg' width='10' height='10'></svg>"}],
                [("fig", 214.0, 78.0, "box")])
    assert res.v.ok, res.v.problems
    assert "-g" not in res.out[0].get_text()


def test_crossed_frame_rule_is_put_back(normal_pdf, build, tmp_path):
    """A figure box that crosses the bottom frame rule is painted over, then the rule is restored."""
    path, _ = normal_pdf
    res = build(path, [{"id": "fig", "page": 2, "mode": "figure_replace", "target_rect": [320, 800, 440, 836],
                        "fill": "#FFFFFF", "valign": "top",
                        "svg": "<svg xmlns='http://www.w3.org/2000/svg' width='10' height='10'></svg>"}],
                [("fig", 20.0, 8.0, "box")])
    assert res.v.ok, res.v.problems
    clip = fitz.Rect(330, 812, 440, 822)
    got = res.out[1].get_pixmap(dpi=144, clip=clip, colorspace=fitz.csGRAY)
    want = res.src[1].get_pixmap(dpi=144, clip=clip, colorspace=fitz.csGRAY)
    w = got.width
    darkest = [min(got.samples[x::w]) for x in range(w)]
    assert max(darkest) < 128, "the bottom frame rule is drawn across the whole box"
    assert max(abs(a - b) for a, b in zip(got.samples, want.samples)) <= 56


def test_text_outside_the_frame_can_be_removed(normal_pdf, build):
    """The page number sits below the frame: erase_extra takes it out of the text layer."""
    path, _ = normal_pdf
    res = build(path, [{"id": "s", "page": 3, "mode": "box_replace", "target_rect": SIGN_BOX,
                        "erase_extra": [[284, 820, 302, 838]]}])
    assert res.v.ok, res.v.problems
    text = res.out[2].get_text()
    assert "3\n" not in text.split("p\n")[-1] and "+" not in text.split("A p")[0].split("r_new")[-1]


def test_frameless_and_landscape_pages(frameless_pdf, landscape_pdf, build):
    res = build(frameless_pdf[0], [{"id": "c", "page": 1, "mode": "slice_replace", "slice_y": [185, 250],
                                    "content": "x"}], [("c", 450.0, 90.0, "slice")])
    assert res.v.ok, res.v.problems
    assert res.geos[1].frame is None and res.geos[1].footer is not None
    res = build(landscape_pdf[0], [{"id": "p", "page": 1, "mode": "slice_replace", "slice_y": [126, 140],
                                    "content": "x"}], [("p", 700.0, 40.0, "slice")])
    assert res.geom.problems == []
    assert res.v.ok, res.v.problems
    assert res.out[0].rect.width > res.out[0].rect.height


def test_gutter_and_duplex(normal_pdf, build):
    path, _ = normal_pdf
    res = build(path, [{"id": "code", "page": 2, "mode": "slice_replace", "slice_y": CODE_SLICE, "content": "x"}],
                [("code", 480.0, 100.0, "slice")], opts=Options(gutter_mm=12, duplex=True))
    assert res.v.ok, res.v.problems
    w = 595.28 + 12 * 72 / 25.4
    assert all(abs(p.rect.width - w) < 0.05 for p in res.out)


def test_forbidden_patterns_count_only_added_text(normal_pdf):
    doc = open_pdf(normal_pdf[0])
    import re
    assert text_leaks(doc, [re.compile("conjugate gradient")], pages=[0])
    assert not text_leaks(doc, [re.compile("NO SUCH PHRASE")], pages=[0])


# ----------------------------------------------------------------------------- geometry validation
def test_validation_flags_cut_lines_and_partial_boxes(normal_pdf):
    doc = open_pdf(normal_pdf[0])
    rep = validate_spec_data({"patches": [
        {"id": "cut", "page": 1, "mode": "slice_replace", "slice_y": [96, 180], "content": "x"},
        {"id": "half", "page": 2, "mode": "box_replace", "target_rect": [247, 188, 252, 204], "content": "x"},
        {"id": "far", "page": 9, "mode": "box_replace", "target_rect": [1, 1, 2, 2], "content": "x"}]})
    assert rep.ok
    geos = {p: analyze_page(doc, p) for p in (1, 2)}
    g = validate_geometry(rep.spec, doc, geos)
    text = "\n".join(g.problems)
    assert "cut:" in text and "slices through" in text
    assert "half:" in text
    assert "far:" in text and "page 9" in text


def test_frame_rules_may_only_be_crossed_by_figures(normal_pdf):
    doc = open_pdf(normal_pdf[0])
    rep = validate_spec_data({"patches": [
        {"id": "b", "page": 1, "mode": "box_replace", "target_rect": [320, 800, 440, 836], "content": "x"}]})
    g = validate_geometry(rep.spec, doc, {1: analyze_page(doc, 1)})
    assert any("frame" in p for p in g.problems)


# ----------------------------------------------------------------------------- the full pipeline (erase-only: no Chrome)
def test_apply_erase_only_writes_manifest_and_reverifies(normal_pdf, tmp_path):
    path, _ = normal_pdf
    spec = {"version": 1, "patches": [{"id": "sign", "page": 2, "mode": "box_replace", "target_rect": SIGN_BOX}]}
    out = tmp_path / "erased.pdf"
    rep = apply_patches(path, spec, out, Options(report_path=tmp_path / "r.json"), log=lambda *a: None)
    assert rep["result"] == "OK", rep["problems"]
    assert manifest_path_for(out).exists()
    assert json.loads((tmp_path / "r.json").read_text())["result"] == "OK"
    assert verify_documents(path, out).ok
    # tampering after the build is detected
    doc = open_pdf(out)
    doc[1].draw_rect(fitz.Rect(450, 600, 454, 604), color=None, fill=(0, 0, 0))
    tampered = tmp_path / "tampered.pdf"
    doc.save(str(tampered))
    res = verify_documents(path, tampered, manifest_path_for(out))
    assert not res.ok
    assert any("sha256" in p for p in res.problems)
    assert any("renders differently" in p for p in res.problems)


def test_verify_without_manifest_reports_changed_pages(normal_pdf, tmp_path):
    path, _ = normal_pdf
    same = verify_documents(path, path)
    assert same.ok and same.summary["identical_pages"] == 3
    doc = open_pdf(path)
    doc[2].draw_rect(fitz.Rect(450, 600, 454, 604), color=None, fill=(0, 0, 0))
    changed = tmp_path / "changed.pdf"
    doc.save(str(changed))
    res = verify_documents(path, changed)
    assert not res.ok and res.summary["changed_pages"] == 1
    assert res.pages[2]["visual_diffs"]


def test_apply_refuses_bad_input(normal_pdf, tmp_path):
    path, _ = normal_pdf
    with pytest.raises(ApplyError, match="overwrite"):
        apply_patches(path, {"patches": []}, path, log=lambda *a: None)
    with pytest.raises(ApplyError):
        apply_patches(path, {"version": 1, "patches": [{"id": "x", "page": 1, "mode": "box_replace",
                                                        "target_rect": [247, 188, 252, 204]}]},
                      tmp_path / "o.pdf", log=lambda *a: None)
    assert not (tmp_path / "o.pdf").exists()


def test_check_spec_reports_schema_and_geometry(normal_pdf):
    path, _ = normal_pdf
    res = check_spec(path, {"version": 1, "patches": [{"id": "a", "page": 1, "mode": "box_replace",
                                                       "target_rect": SIGN_BOX, "content": "$-$"}]})
    assert res["ok"] and res["removed"]["a"] == 1
    res = check_spec(path, {"version": 1, "patches": [{"id": "a", "page": 1, "mode": "boxx"}]})
    assert not res["ok"]


def test_moved_pieces_never_hang_over_the_frame(normal_pdf, build):
    """A piece pushed down by a grown strip is trimmed at the frame's inner edge: otherwise the
    antialiased edge of a side rule would reappear below the bottom rule."""
    path, _ = normal_pdf
    res = build(path, [{"id": "code", "page": 1, "mode": "slice_replace", "slice_y": CODE_SLICE, "content": "x"}],
                [("code", 480.0, 110.0, "slice")])
    assert res.v.ok, res.v.problems
    rec, inner = res.records[1], res.geos[1].frame.inner
    moved = [L for L in rec.layers if L.kind == "piece" and L.dy > 0]
    assert moved and all(rec.layer_dest(L).y1 <= inner.y1 + 0.01 for L in moved)
    below = res.out[0].get_pixmap(dpi=144, clip=fitz.Rect(18, 818.5, 30, 841), colorspace=fitz.csGRAY)
    assert min(below.samples) == 255


def test_overlapping_plan_is_reported(normal_pdf, build):
    from surgical_pdf.verifier import Layer, verify_pixels
    path, _ = normal_pdf
    res = build(path, [{"id": "code", "page": 1, "mode": "slice_replace", "slice_y": CODE_SLICE, "content": "x"}],
                [("code", 480.0, 110.0, "slice")])
    rec = res.records[1]
    rec.layers.append(Layer(0, fitz.Rect(24.75, 700, 570.53, 817.14), 30.0, True, "piece"))
    found = verify_pixels(res.src, res.out, rec)
    assert any("overlaps the fixed" in d.get("why", "") for d in found)
