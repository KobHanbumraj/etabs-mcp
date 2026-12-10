"""Descriptions from the ETABS API help file (oapi_docs) and their use in search/describe.

The pages below are written for these tests in the layout of the ETABS 22 help file;
no CSI text is copied here.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from etabs_mcp.etabs_client import oapi_docs, oapi_index
from etabs_mcp.etabs_client.errors import EtabsError
from etabs_mcp.tools import oapi

METHOD_PAGE = """﻿<html><head>
<title>cWidgetObj.GetColour Method </title>
<meta name="Microsoft.Help.Id" content="M:ETABSv1.cWidgetObj.GetColour(System.String,System.Int32@)" />
<meta name="Description" content="Reads the colour of a widget &amp; its shade." />
</head><body>
<div class="summary"> Reads the colour of a widget. </div>
<h4 class="subHeading">Parameters</h4>
<dl>
<dt>
<span class="parameter">Name</span>
</dt>
<dd>Type: <a href="x">System<script type="text/javascript">noise();</script>String</a>
<br />
 The name of a
 widget.
 </dd>
<dt>
<span class="parameter">Colour</span>
</dt>
<dd>Type: <a href="x">Int32</a><br />
 First line.<br />Second line.
 </dd>
</dl>
<h4 class="subHeading">Return Value</h4>Type: <a href="x">Int32</a>
<br />
 Zero when it worked.
 </div>
<div class="collapsibleAreaRegion">
<span class="collapsibleRegionTitle"><img id="ID3RBToggle" src="x" />Remarks</span>
</div>
<div id="ID3RBSection" class="collapsibleSection"><p>Widgets are
 made up.</p>
<div class="collapsibleAreaRegion">Examples</div>
</body></html>
"""

TYPE_PAGE = """<html><head>
<meta name="Microsoft.Help.Id" content="T:ETABSv1.eShade" />
</head><body><div class="summary"> The possible
 shades. </div></body></html>
"""

OTHER_PAGE = "<html><head><title>Overview</title></head><body>hi</body></html>"


# --- parsing one page ------------------------------------------------------


def test_parse_method_page():
    kind, key, doc = oapi_docs.parse_page(METHOD_PAGE)
    assert (kind, key) == ("M", "cWidgetObj.GetColour")
    assert doc["summary"] == "Reads the colour of a widget & its shade."
    assert doc["params"] == {"Name": "The name of a widget.", "Colour": "First line.\nSecond line."}
    assert doc["returns"] == "Zero when it worked."
    assert doc["remarks"] == "Widgets are made up."


def test_parse_type_page_and_other_pages():
    assert oapi_docs.parse_page(TYPE_PAGE) == ("T", "eShade", {"summary": "The possible shades."})
    assert oapi_docs.parse_page(OTHER_PAGE) is None


# --- decompiling and caching -------------------------------------------------


@pytest.fixture
def chm_env(tmp_path, monkeypatch):
    """A fake CHM, a fake hh.exe that writes our pages, and a private state folder."""
    chm = tmp_path / "ETABS 22" / "CSI API ETABS v1.chm"
    chm.parent.mkdir()
    chm.write_bytes(b"fake chm")
    monkeypatch.setenv(oapi_docs.CHM_ENV, str(chm))
    monkeypatch.setattr(oapi_docs, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(oapi_docs, "_hh_exe", lambda: "hh.exe")
    oapi_docs.set_docs_for_tests(None)
    calls: list[dict] = []
    pages = {"a.htm": METHOD_PAGE, "b.htm": TYPE_PAGE, "c.htm": OTHER_PAGE}

    def fake_run(args, cwd=None, **kwargs):
        calls.append({"args": list(args), "cwd": cwd})
        out = Path(cwd) / args[2]
        for name, text in pages.items():
            (out / name).write_text(text, encoding="utf-8")

    monkeypatch.setattr(oapi_docs.subprocess, "run", fake_run)
    yield chm, calls, pages
    oapi_docs.set_docs_for_tests(None)


def test_build_uses_relative_paths_and_deletes_the_html(chm_env):
    chm, calls, _pages = chm_env
    docs = oapi_docs.build_docs(chm)
    assert docs["methods"]["cWidgetObj.GetColour"]["params"]["Name"] == "The name of a widget."
    assert docs["types"] == {"eShade": {"summary": "The possible shades."}}
    (call,) = calls
    assert call["args"][1:] == ["-decompile", "html", "oapi.chm"]  # no spaces reach hh.exe
    assert not Path(call["cwd"]).exists()  # the decompiled HTML is not kept


def test_load_caches_texts_and_reuses_the_cache(chm_env, tmp_path):
    chm, calls, _pages = chm_env
    docs = oapi_docs.load_docs()
    cached = list((tmp_path / "state" / "oapi").glob("docs-*.json"))
    assert len(cached) == 1 and len(calls) == 1
    data = json.loads(cached[0].read_text(encoding="utf-8"))
    assert data["methods"] == docs["methods"] and "<" not in json.dumps(data["methods"])
    oapi_docs.set_docs_for_tests(None)  # a new process: memory empty, disk cache present
    assert oapi_docs.load_docs()["methods"] == docs["methods"]
    assert len(calls) == 1


def test_empty_decompile_is_an_error_and_never_cached(chm_env, tmp_path):
    chm, calls, pages = chm_env
    pages.clear()  # hh.exe "succeeds" but writes nothing
    with pytest.raises(EtabsError, match="No method pages"):
        oapi_docs.load_docs()
    assert not list((tmp_path / "state").rglob("docs-*.json"))
    docs, problem = oapi_docs.try_load_docs()  # remembered: hh.exe is not run again
    assert docs is None and "No method pages" in problem and len(calls) == 1
    pages["a.htm"] = METHOD_PAGE
    assert oapi_docs.load_docs(refresh=True)["methods"]  # refresh retries


def test_find_chm(tmp_path, monkeypatch):
    monkeypatch.setenv(oapi_docs.CHM_ENV, str(tmp_path / "missing.chm"))
    with pytest.raises(EtabsError, match=oapi_docs.CHM_ENV):
        oapi_docs.find_chm()
    monkeypatch.delenv(oapi_docs.CHM_ENV)
    tlb = tmp_path / "ETABS 22" / "NativeAPI" / "x64" / "ETABSv1.tlb"
    tlb.parent.mkdir(parents=True)
    chm = tmp_path / "ETABS 22" / oapi_docs.CHM_NAME
    chm.write_bytes(b"x")
    assert oapi_docs.find_chm(tlb) == chm


# --- search / describe with descriptions ------------------------------------

INDEX = {
    "methods": [
        {
            "class": "cWidgetObj", "path": "WidgetObj", "method": "GetColour", "name": "WidgetObj.GetColour",
            "params": [
                {"name": "Name", "type": "str", "direction": "in", "optional": False},
                {"name": "Colour", "type": "int", "direction": "inout", "optional": False},
            ],
            "returns": "int", "property_get": False, "read_only": True,
        },
        {
            "class": "cWidgetObj", "path": "WidgetObj", "method": "GetShadeList", "name": "WidgetObj.GetShadeList",
            "params": [], "returns": "int", "property_get": False, "read_only": True,
        },
    ],
    "enums": {"eShade": {"eShade_Light": 0, "eShade_Dark": 1}},
}
DOCS = {
    "methods": {
        "cWidgetObj.GetColour": oapi_docs.parse_page(METHOD_PAGE)[2],
        "cWidgetObj.GetShadeList": {"summary": "Lists the shades. Second sentence."},
    },
    "types": {"eShade": {"summary": "The possible shades."}},
}


def test_describe_adds_descriptions():
    d = oapi_index.describe(INDEX, "WidgetObj.GetColour", DOCS)
    assert d["summary"] == "Reads the colour of a widget & its shade."
    assert [p.get("description") for p in d["params"]] == ["The name of a widget.", "First line.\nSecond line."]
    assert d["returns_description"] == "Zero when it worked." and d["remarks"] == "Widgets are made up."
    assert "on this computer" in d["note"]
    plain = oapi_index.describe(INDEX, "WidgetObj.GetColour")
    assert "summary" not in plain and "description" not in plain["params"][0]
    assert oapi_index.describe(INDEX, "eshade", DOCS)["summary"] == "The possible shades."


def test_search_matches_descriptions_after_names():
    res = oapi_index.search(INDEX, "shade", docs=DOCS)
    # name match first, then the method whose summary mentions shades
    assert [m["name"] for m in res["methods"]] == ["WidgetObj.GetShadeList", "WidgetObj.GetColour"]
    assert res["methods"][0]["summary"] == "Lists the shades."
    assert [m["name"] for m in oapi_index.search(INDEX, "shade")["methods"]] == ["WidgetObj.GetShadeList"]


def test_tools_report_missing_descriptions(monkeypatch):
    monkeypatch.setattr(oapi_index, "load_index", lambda refresh=False: INDEX)
    monkeypatch.setattr(oapi.oapi_docs, "try_load_docs", lambda typelib=None: (None, "no help file"))
    d = asyncio.run(oapi.describe_oapi("WidgetObj.GetColour"))
    assert d["docs_note"] == "Descriptions unavailable: no help file" and "summary" not in d
    monkeypatch.setattr(oapi.oapi_docs, "try_load_docs", lambda typelib=None: (DOCS, None))
    s = asyncio.run(oapi.search_oapi("colour"))
    assert "docs_note" not in s and s["methods"][0]["summary"].startswith("Reads the colour")


# --- the real help file -------------------------------------------------------


def _real_chm() -> Path | None:
    if os.name != "nt":
        return None
    try:
        return oapi_docs.find_chm(oapi_index.find_typelib())
    except Exception:
        return None


@pytest.mark.skipif(_real_chm() is None, reason="ETABS API help file not installed")
def test_real_help_file():
    docs = oapi_docs.build_docs(_real_chm())
    assert len(docs["methods"]) > 1000
    gs = docs["methods"]["cFrameObj.GetSection"]
    assert set(gs["params"]) == {"Name", "PropName", "SAuto"} and gs["summary"]
    assert docs["methods"]["cAnalysisResults.StoryDrifts"]["summary"]
