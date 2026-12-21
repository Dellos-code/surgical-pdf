"""Patch-spec schema (pure Python: no PyMuPDF needed)."""
from __future__ import annotations

import json

import pytest

from surgical_pdf.schema import JSON_SCHEMA, SpecError, load_spec, load_spec_data, validate_spec_data


def spec(*patches, **top):
    return {"version": 1, "patches": list(patches), **top}


BOX = {"id": "eq-1", "page": 3, "mode": "box_replace", "target_rect": [100, 200, 180, 216], "content": "$x-y$"}
SLICE = {"id": "code-1", "page": 3, "mode": "slice_replace", "slice_y": [300, 360], "content": "```py\nx = 1\n```"}
FIG = {"id": "fig-1", "page": 4, "mode": "figure_replace", "target_rect": [80, 400, 300, 520],
       "svg": "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 10 10'><path d='M0 0L10 10'/></svg>"}


def test_valid_spec_round_trips():
    rep = validate_spec_data(spec(BOX, SLICE, FIG))
    assert rep.ok, rep.problems
    s = rep.spec
    assert [p.kind for p in s.patches] == ["box", "slice", "box"]
    assert sorted(s.by_page()) == [3, 4]
    again = validate_spec_data(s.to_json())
    assert again.ok and again.spec.to_json() == s.to_json()
    assert json.loads(json.dumps(rep.as_json()))["ok"] is True


@pytest.mark.parametrize("patch, needle", [
    ({**BOX, "mode": "box_swap"}, "mode"),
    ({**BOX, "targett_rect": [1, 2, 3, 4]}, "target_rect"),            # typo gets a suggestion
    ({k: v for k, v in BOX.items() if k != "id"}, "id"),
    ({**BOX, "page": 0}, "page"),
    ({**BOX, "target_rect": [10, 10, 5, 20]}, "target_rect"),
    ({**SLICE, "slice_y": [360, 300]}, "slice_y"),
    ({**BOX, "content": "$x-y"}, "$"),
    ({**BOX, "fill": "red"}, "fill"),
    ({**BOX, "font_pt": 200}, "font_pt"),
    ({**BOX, "id": "has space"}, "id"),
    ({**SLICE, "target_rect": [1, 2, 3, 4]}, "slice_replace"),
    ({**FIG, "slice_y": [1, 2]}, "exactly one"),
    ({**SLICE, "content": "   "}, "empty replacement"),
])
def test_invalid_patches_are_reported(patch, needle):
    rep = validate_spec_data(spec(patch))
    assert not rep.ok
    assert any(needle in p for p in rep.problems), rep.problems


def test_unknown_key_suggestion():
    rep = validate_spec_data(spec({**BOX, "targett_rect": [1, 2, 3, 4]}))
    assert any("target_rect" in p and "did you mean" in p.lower() for p in rep.problems), rep.problems


def test_duplicate_ids_and_overlaps():
    rep = validate_spec_data(spec(BOX, dict(BOX)))
    assert any("duplicate" in p for p in rep.problems)
    rep = validate_spec_data(spec(SLICE, {**SLICE, "id": "code-2", "slice_y": [350, 400]}))
    assert any("overlap" in p for p in rep.problems)
    touching = validate_spec_data(spec(SLICE, {**SLICE, "id": "code-2", "slice_y": [360, 400]}))
    assert touching.ok, touching.problems


def test_forbidden_patterns_apply_to_patch_text():
    rep = validate_spec_data(spec({**BOX, "content": "see the TODO note"}, forbidden_patterns=["TODO"]))
    assert not rep.ok and any("TODO" in p for p in rep.problems)
    bad = validate_spec_data(spec(BOX, forbidden_patterns=["(unclosed"]))
    assert not bad.ok


def test_erase_only_box_is_allowed_with_a_warning():
    rep = validate_spec_data(spec({k: v for k, v in BOX.items() if k != "content"}))
    assert rep.ok and rep.warnings
    assert rep.spec.patches[0].erase_only


def test_padding_scalar_or_four_values():
    assert validate_spec_data(spec({**BOX, "padding_pt": 2})).spec.patches[0].padding == (2, 2, 2, 2)
    assert validate_spec_data(spec({**BOX, "padding_pt": [1, 2, 3, 4]})).spec.patches[0].padding == (1, 2, 3, 4)
    assert not validate_spec_data(spec({**BOX, "padding_pt": [1, 2]})).ok


def test_load_from_text_file_and_data(tmp_path):
    f = tmp_path / "p.json"
    f.write_text(json.dumps(spec(BOX)), encoding="utf-8")
    assert load_spec(f).patches[0].id == "eq-1"
    assert load_spec(str(f)).patches[0].id == "eq-1"
    assert load_spec(json.dumps(spec(BOX))).patches[0].id == "eq-1"
    assert load_spec_data(spec(BOX))["version"] == 1
    with pytest.raises(SpecError):
        load_spec(spec({**BOX, "mode": "nope"}))
    with pytest.raises(SpecError):
        load_spec("{not json")


def test_version_and_top_level_keys():
    assert not validate_spec_data({"version": 2, "patches": [BOX]}).ok
    assert not validate_spec_data({"version": 1, "patches": [BOX], "extra": 1}).ok
    assert validate_spec_data([BOX]).ok                     # a bare list of patches is accepted
    assert not validate_spec_data(5).ok


def test_json_schema_is_a_json_document():
    text = json.dumps(JSON_SCHEMA)
    assert '"box_replace"' in text and '"slice_replace"' in text and '"figure_replace"' in text
