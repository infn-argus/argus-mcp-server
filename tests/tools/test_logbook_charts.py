"""Charts in logbook entries: drawn by ARGUS from the archive, uploaded to Olog as PNG, shown in the text."""

import json
import re
import struct
from email import message_from_bytes
from email.policy import HTTP

import httpx
import respx

from argus.core.request_context import caller_token_scope
from argus.mcp_server.server import build_registry

_ARCHIVER = "http://archiver.test/retrieval/data/getData.json"
_OLOG = "http://olog.test/Olog"
_T0 = 1795680000  # 2026-11-26T08:00:00Z
_CHART = {"pvs": ["QUATM005:current"], "start": "2026-11-26T08:00:00+00:00", "end": "2026-11-26T09:00:00+00:00"}


def _archiver(request):
    data = [{"secs": _T0 + i * 60, "nanos": 0, "val": float(i % 8), "severity": 0} for i in range(60)]
    return httpx.Response(200, json=[{"meta": {"EGU": "A"}, "data": data}])


def _parts(request: httpx.Request) -> list[dict]:
    """The multipart form as sent: name, filename, content type and body of each part."""
    raw = b"Content-Type: " + request.headers["content-type"].encode() + b"\r\n\r\n" + request.content
    out = []
    for part in message_from_bytes(raw, policy=HTTP).iter_parts():
        out.append({"name": part.get_param("name", header="content-disposition"),
                    "filename": part.get_filename(), "type": part.get_content_type(),
                    "body": part.get_payload(decode=True)})
    return out


def _png_size(data: bytes) -> tuple[int, int]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    return struct.unpack(">II", data[16:24])


def _setup(app_context):
    app_context.archiver._settings.base_url = "http://archiver.test"
    app_context.logbook._settings.base_url = "http://olog.test"
    respx.get(_ARCHIVER).mock(side_effect=_archiver)
    respx.get(f"{_OLOG}/logbooks").mock(return_value=httpx.Response(200, json=[{"name": "operations"}]))


def _echo(request: httpx.Request) -> httpx.Response:
    """Olog's answer: the record it got, stored, with the source as written."""
    entry = json.loads(next(p for p in _parts(request) if p["name"] == "logEntry")["body"])
    return httpx.Response(200, json={"id": 77, "owner": "jdoe", **entry,
                                     "source": entry.get("source") or entry["description"]})


@respx.mock
async def test_create_entry_with_a_chart_uploads_the_png_and_shows_it_in_the_text(app_context):
    _setup(app_context)
    put = respx.put(f"{_OLOG}/logs/multipart").mock(side_effect=_echo)
    with caller_token_scope("eyJuser"):
        response = await build_registry().dispatch("create_logbook_entry", {
            "title": "QUATM005 ramp", "text": "Ramp test 2/4/8 A.", "logbooks": ["operations"],
            "charts": [{**_CHART, "title": "QUATM005 current"}],
        }, app_context)
    payload = json.loads(response[0].text)
    assert payload["status"] == "success", payload
    assert payload["charts_attached"][0]["chart"].startswith("QUATM005 current of QUATM005:current")

    parts = _parts(put.calls.last.request)
    assert [p["name"] for p in parts] == ["logEntry", "files"]
    entry = json.loads(parts[0]["body"])
    meta = entry["attachments"][0]
    file = parts[1]
    # Olog pairs the file with its record by filename, and keeps it under the record's id.
    assert file["filename"] == meta["filename"] == payload["charts_attached"][0]["file"]
    assert file["type"] == meta["fileMetadataDescription"] == "image/png"
    assert _png_size(file["body"]) == (1200, 560)
    # The text keeps what was written, then shows the image the way Olog's web client embeds one.
    assert entry["description"].startswith("Ramp test 2/4/8 A.\n\n")
    assert f"![QUATM005 current](attachment/{meta['id']}){{width=900 height=420}}" in entry["description"]
    assert "2026-11-26T08:00:00Z to 2026-11-26T09:00:00Z" in entry["description"]
    assert put.calls.last.request.headers["authorization"] == "Bearer eyJuser"
    assert payload["attachments"] == [{"id": meta["id"], "filename": meta["filename"], "mime_type": "image/png"}]


@respx.mock
async def test_charts_are_added_to_an_entry_after_its_markdown_and_beside_its_attachments(app_context):
    _setup(app_context)
    current = {
        "id": 1234, "title": "Shift", "owner": "jdoe", "logbooks": [{"name": "operations"}], "tags": [],
        "description": "Beam on\nall good", "source": "**Beam on**\n\n![](attachment/old){width=10 height=10}",
        "attachments": [{"id": "old", "filename": "argus-trend-1-aaaa.png", "fileMetadataDescription": "image/png"}],
    }
    respx.get(f"{_OLOG}/logs/1234").mock(return_value=httpx.Response(200, json=current))
    post = respx.post(f"{_OLOG}/logs/multipart").mock(side_effect=_echo)
    with caller_token_scope("eyJuser"):
        response = await build_registry().dispatch("update_logbook_entry", {
            "entry_id": "OLOG-BTF-1234", "charts": [_CHART, {**_CHART, "kind": "histogram"}],
        }, app_context)
    payload = json.loads(response[0].text)
    assert payload["status"] == "success", payload

    parts = _parts(post.calls.last.request)
    record = json.loads(parts[0]["body"])
    assert record["id"] == 1234 and record["title"] == "Shift"
    ids = [a["id"] for a in record["attachments"]]
    assert ids[0] == "old" and len(ids) == 3
    assert [p["filename"] for p in parts[1:]] == [a["filename"] for a in record["attachments"][1:]]
    # Appended to the Markdown as written, so the old image and the bold stay.
    text = record["source"]
    assert text.startswith(current["source"] + "\n\n")
    assert re.findall(r"attachment/([^)]+)\)", text) == ids
    assert record["description"] == text


@respx.mock
async def test_a_chart_that_cannot_be_drawn_stops_the_entry_before_anything_is_written(app_context):
    _setup(app_context)
    put = respx.put(f"{_OLOG}/logs/multipart")
    plain = respx.put(f"{_OLOG}/logs")
    for chart in ({**_CHART, "kind": "pie"}, {**_CHART, "kind": "scatter"}, {"kind": "trend"}, "QUATM005"):
        with caller_token_scope("eyJuser"):
            response = await build_registry().dispatch("create_logbook_entry", {
                "title": "t", "text": "body", "logbooks": ["operations"], "charts": [chart],
            }, app_context)
        assert json.loads(response[0].text)["code"] == "validation_error", chart
    assert not put.called and not plain.called


@respx.mock
async def test_the_preview_names_the_charts(app_context):
    from argus.mcp_server.tools.history_tools import TOOLS

    _setup(app_context)
    tool = next(t for t in TOOLS if t.name == "create_logbook_entry")
    with caller_token_scope("eyJuser"):
        preview = await tool.preview({"title": "t", "text": "body", "logbooks": ["operations"],
                                      "charts": [_CHART]}, app_context)
    assert "With 1 chart drawn by ARGUS" in preview
    assert "trend of QUATM005:current (2026-11-26T08:00:00Z to 2026-11-26T09:00:00Z)" in preview
