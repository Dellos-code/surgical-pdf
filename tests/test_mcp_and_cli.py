"""The command line and the MCP tool handlers (the stdio server itself is exercised when the SDK is
installed)."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys

import pytest

fitz = pytest.importorskip("pymupdf")

from surgical_pdf import mcp_server as M  # noqa: E402
from surgical_pdf.cli import main  # noqa: E402

SIGN_BOX = [247, 188, 258, 204]
ERASE = {"version": 1, "patches": [{"id": "sign", "page": 2, "mode": "box_replace", "target_rect": SIGN_BOX}]}


def run_cli(capsys, *args):
    code = main([str(a) for a in args])
    out = capsys.readouterr()
    return code, out.out, out.err


# ----------------------------------------------------------------------------- CLI
def test_cli_inspect_text_and_json(normal_pdf, capsys):
    code, out, _ = run_cli(capsys, "inspect", normal_pdf[0], "--page", 1, "--rect", "247,188,258,204")
    assert code == 0 and "frame: rules" in out and "removes 1 glyph" in out
    code, out, _ = run_cli(capsys, "inspect", normal_pdf[0], "--pages", "1-2", "--json")
    data = json.loads(out)
    assert [p["page"] for p in data["pages"]] == [1, 2] and data["profile"]["pages"] == 3


def test_cli_guide(normal_pdf, tmp_path, capsys):
    png = tmp_path / "g.png"
    code, out, _ = run_cli(capsys, "guide", normal_pdf[0], "--page", 1, "--crop", "180,180,330,240",
                           "--highlight", "fix=247,188,258,204", "-o", png)
    assert code == 0 and png.exists() and out.strip() == str(png)


def test_cli_validate(normal_pdf, tmp_path, capsys):
    good = tmp_path / "good.json"
    good.write_text(json.dumps(ERASE))
    code, out, _ = run_cli(capsys, "validate", normal_pdf[0], good)
    assert code == 0 and out.strip().endswith("OK")
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"version": 1, "patches": [{"id": "x", "page": 1, "mode": "box_replace",
                                                           "target_rect": [247, 188, 252, 204]}]}))
    code, out, _ = run_cli(capsys, "validate", normal_pdf[0], bad, "--json")
    assert code == 1 and json.loads(out)["ok"] is False


def test_cli_apply_and_verify(normal_pdf, tmp_path, capsys):
    spec = tmp_path / "s.json"
    spec.write_text(json.dumps(ERASE))
    out_pdf = tmp_path / "o.pdf"
    code, out, _ = run_cli(capsys, "apply", normal_pdf[0], spec, "-o", out_pdf, "--json")
    rep = json.loads(out)
    assert code == 0 and rep["result"] == "OK"
    code, out, _ = run_cli(capsys, "verify", normal_pdf[0], out_pdf)
    assert code == 0 and "VERIFIED" in out
    code, out, _ = run_cli(capsys, "verify", normal_pdf[0], out_pdf, "--json", "--report", tmp_path / "v.json")
    assert json.loads(out)["ok"] and json.loads((tmp_path / "v.json").read_text())["ok"]


def test_cli_apply_failure_writes_nothing(normal_pdf, tmp_path, capsys):
    spec = tmp_path / "s.json"
    spec.write_text(json.dumps({"version": 1, "patches": [{"id": "x", "page": 1, "mode": "box_replace",
                                                            "target_rect": [247, 188, 252, 204]}]}))
    code, _, err = run_cli(capsys, "apply", normal_pdf[0], spec, "-o", tmp_path / "o.pdf")
    assert code == 1 and "FAILED" in err and not (tmp_path / "o.pdf").exists()


def test_cli_errors_and_version(tmp_path, capsys):
    code, _, err = run_cli(capsys, "inspect", tmp_path / "missing.pdf")
    assert code == 2 and "error" in err
    with pytest.raises(SystemExit) as e:
        main(["--version"])
    assert e.value.code == 0


def test_cli_doctor(capsys):
    code, out, _ = run_cli(capsys, "doctor", "--json")
    d = json.loads(out)
    assert d["redaction_engine_ok"] is True and "chrome" in d
    assert code == (0 if d["ready"] else 1)


def test_console_script_module_entry(normal_pdf):
    r = subprocess.run([sys.executable, "-m", "surgical_pdf.cli", "inspect", str(normal_pdf[0]), "--json",
                        "--max-pages", "1"], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and json.loads(r.stdout)["profile"]["pages_profiled"] == 1


# ----------------------------------------------------------------------------- MCP handlers
def test_tool_profile_pdf(normal_pdf):
    d = M.profile_pdf(str(normal_pdf[0]), pages="1", rect=SIGN_BOX, search=["a * A p"])
    page = d["pages"][0]
    assert page["box_report"]["text"].strip() == "+" and page["search"][0]["rects"]
    assert M.call("profile_pdf", pdf_path=str(normal_pdf[0]), pages="1-3", rect=SIGN_BOX)["error"]
    assert "does not exist" in M.call("profile_pdf", pdf_path="/no/such.pdf")["error"]


def test_tool_render_coordinate_guide(normal_pdf, tmp_path):
    d = M.render_coordinate_guide(str(normal_pdf[0]), 1, output_png=str(tmp_path / "g.png"), crop=[180, 180, 330, 240],
                                  highlights=[{"label": "fix", "rects": [SIGN_BOX]}])
    assert os.path.exists(d["png"]) and d["safe_cut_gaps"]
    assert "outside" in M.call("render_coordinate_guide", pdf_path=str(normal_pdf[0]), page=9)["error"]


def test_tool_validate_apply_verify(normal_pdf, tmp_path):
    v = M.validate_patches(str(normal_pdf[0]), ERASE)
    assert v["ok"] and v["removed"]["sign"] == 1
    v = M.validate_patches(str(normal_pdf[0]), json.dumps(ERASE))       # JSON text works too
    assert v["ok"]
    out = tmp_path / "o.pdf"
    rep = M.apply_patches(str(normal_pdf[0]), ERASE, str(out))
    assert rep["result"] == "OK"
    assert M.verify_pdf(str(normal_pdf[0]), str(out))["ok"]
    bad = M.apply_patches(str(normal_pdf[0]), {"version": 1, "patches": [{"id": "x", "page": 1, "mode": "nope"}]},
                          str(tmp_path / "b.pdf"))
    assert bad["result"] == "FAILED" and bad["problems"]


def test_tools_respect_the_root(normal_pdf, tmp_path, monkeypatch):
    monkeypatch.setenv("SURGICAL_PDF_ROOT", str(tmp_path))
    assert "outside SURGICAL_PDF_ROOT" in M.call("profile_pdf", pdf_path=str(normal_pdf[0]))["error"]


def test_tool_schemas_are_documented():
    for fn in M.TOOLS:
        assert fn.__doc__ and len(fn.__doc__) > 80
    assert {f.__name__ for f in M.TOOLS} == {"profile_pdf", "render_coordinate_guide", "validate_patches",
                                             "apply_patches", "verify_pdf"}


# ----------------------------------------------------------------------------- the real server (needs the SDK)
def test_server_registers_the_five_tools(normal_pdf):
    pytest.importorskip("mcp")
    server = M.build_server()
    tools = asyncio.run(server.list_tools())
    names = {t.name for t in tools}
    assert names == {"profile_pdf", "render_coordinate_guide", "validate_patches", "apply_patches", "verify_pdf"}


def test_stdio_round_trip(normal_pdf):
    pytest.importorskip("mcp")
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def go():
        params = StdioServerParameters(command=sys.executable, args=["-m", "surgical_pdf.mcp_server"])
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                listed = await s.list_tools()
                res = await s.call_tool("profile_pdf", {"pdf_path": str(normal_pdf[0]), "pages": "1",
                                                        "rect": SIGN_BOX})
                err = await s.call_tool("profile_pdf", {"pdf_path": "/no/such.pdf"})
                return listed, res, err

    listed, res, err = asyncio.run(go())
    assert len(listed.tools) == 5
    body = json.loads(res.content[0].text)
    assert body["pages"][0]["box_report"]["text"].strip() == "+"
    is_error = getattr(err, "is_error", None)
    if is_error is None:
        is_error = err.isError
    assert is_error and "does not exist" in err.content[0].text
