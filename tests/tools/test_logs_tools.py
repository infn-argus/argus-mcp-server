import json

import httpx
import respx

from argus.core.excerpt import MAX_CHARS
from argus.mcp_server.server import build_registry


async def test_search_pod_logs_unconfigured_returns_structured_error(app_context):
    registry = build_registry()
    response = await registry.dispatch("search_pod_logs", {"namespace": "btf"}, app_context)
    payload = json.loads(response[0].text)
    assert payload["status"] == "error"
    assert payload["code"] == "loki_unconfigured"


@respx.mock
async def test_search_pod_logs_success(app_context):
    app_context.loki._settings.base_url = "http://loki.test"
    respx.get("http://loki.test/loki/api/v1/query_range").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "resultType": "streams",
                    "result": [
                        {
                            "stream": {"namespace": "btf", "pod": "ioc-qf12-abc", "container": "ioc"},
                            "values": [["1700000000000000000", "IOC started"]],
                        }
                    ],
                },
            },
        )
    )
    registry = build_registry()
    response = await registry.dispatch(
        "search_pod_logs", {"namespace": "btf", "pod": "ioc-qf12-abc"}, app_context
    )
    payload = json.loads(response[0].text)
    assert payload["status"] == "success"
    assert payload["lines_read"] == 1
    (source,) = payload["logs"]
    assert (source["namespace"], source["pod"], source["container"]) == ("btf", "ioc-qf12-abc", "ioc")
    assert source["lines"] == [{"time": "2023-11-14T22:13:20.000+00:00", "line": "IOC started"}]
    assert "older_lines_not_read" not in payload and "not_shown" not in payload


async def _search(app_context, streams, **arguments):
    """search_pod_logs on a Loki that holds {pod: [lines, newest first]}, one second apart."""
    app_context.loki._settings.base_url = "http://loki.test"
    newest = 1_900_000_000
    result = [
        {
            "stream": {"namespace": "lab", "pod": pod, "container": "ioc"},
            "values": [[str((newest - n) * 10**9), line] for n, line in enumerate(texts)],
        }
        for pod, texts in streams.items()
    ]
    with respx.mock:
        respx.get("http://loki.test/loki/api/v1/query_range").mock(
            return_value=httpx.Response(200, json={"status": "success", "data": {"result": result}})
        )
        response = await build_registry().dispatch("search_pod_logs", arguments, app_context)
    return json.loads(response[0].text), response[0].text


async def test_search_pod_logs_groups_similar_lines_and_names_what_differs(app_context):
    texts = [f"port {4001 + n % 2} QF0{1 + n % 2}: No reply" for n in range(100)]
    payload, _ = await _search(app_context, {"ioc-psu-0": texts})
    (line,) = payload["logs"][0]["lines"]
    assert line["line"] == "port 4001 QF01: No reply"
    assert line["similar_lines"] == 100
    assert line["values_that_differ"] == ["4001, 4002", "QF01:, QF02:"]
    assert line["first_time"] < line["time"]
    assert payload["lines_read"] == 100


async def test_search_pod_logs_every_line(app_context):
    payload, _ = await _search(app_context, {"ioc-psu-0": ["val=1", "val=2", "val=2"]}, every_line=True)
    assert [x["line"] for x in payload["logs"][0]["lines"]] == ["val=1", "val=2", "val=2"]


async def test_search_pod_logs_says_when_older_lines_were_not_read(app_context):
    payload, _ = await _search(app_context, {"ioc-psu-0": ["timeout"] * 50}, limit=50)
    assert "newest 50 lines" in payload["older_lines_not_read"]
    payload, _ = await _search(app_context, {"ioc-psu-0": ["timeout"] * 49}, limit=50)
    assert "older_lines_not_read" not in payload


async def test_search_pod_logs_names_the_pods_it_could_not_show(app_context):
    words = [a + b + c for a in "abcdefghij" for b in "abcdefghij" for c in "ab"]
    streams = {f"ioc-{pod}": [f"{word} {pod} " + "z" * 400 for word in words] for pod in ("one", "two")}
    payload, text = await _search(app_context, streams, limit=5000)
    assert len(text) < MAX_CHARS + 1_000
    shown = sum(x.get("similar_lines", 1) for source in payload["logs"] for x in source["lines"])
    assert shown + payload["not_shown"]["lines"] == payload["lines_read"] == 400
    assert set(payload["not_shown"]["pods"]) == {"ioc-one", "ioc-two"}


async def test_search_pod_logs_cuts_a_long_line_around_the_query(app_context):
    payload, _ = await _search(app_context, {"ioc-psu-0": ["x" * 9000 + " 4001 refused " + "y" * 9000]}, query="4001")
    line = payload["logs"][0]["lines"][0]["line"]
    assert "4001 refused" in line and "cut by ARGUS" in line and len(line) < 700


async def test_search_pod_logs_hides_a_token_that_the_cut_would_break(app_context):
    token = "eyJ" + "a" * 40 + "." + "b" * 40 + "." + "c" * 40
    _, text = await _search(app_context, {"hub-0": ["x" * 460 + " " + token + " " + "y" * 400]})
    assert "eyJ" not in text


async def test_search_pod_logs_every_line_must_be_a_boolean(app_context):
    payload, _ = await _search(app_context, {"ioc-psu-0": ["timeout"]}, every_line="yes")
    assert payload["code"] == "validation_error"


async def test_get_logs_missing_query_returns_validation_error(app_context):
    registry = build_registry()
    response = await registry.dispatch("get_logs", {}, app_context)
    payload = json.loads(response[0].text)
    assert payload["status"] == "error"
    assert payload["code"] == "validation_error"


async def test_search_pod_logs_of_many_pods_with_short_lines_stays_within_the_limit(app_context):
    # Most of such a result is not the lines but the names and times around them.
    words = [a + b for a in "abcdefghij" for b in "abcdefghij"]
    streams = {f"ioc-{w}-0": [f"{w} {v} started {n}" for v in words for n in range(2)] for w in words[:20]}
    payload, text = await _search(app_context, streams, limit=5000)
    assert MAX_CHARS * 0.8 < len(text) < MAX_CHARS + 2_000
    shown = sum(x.get("similar_lines", 1) for source in payload["logs"] for x in source["lines"])
    assert shown + payload["not_shown"]["lines"] == payload["lines_read"]
