import base64
import json

import httpx
import respx

from argus.config.settings import GitHubSettings
from argus.core.context import AppContext
from argus.mcp_server.server import build_registry
from argus.providers.git.github import GitHubProvider
from argus.providers.git.models import FileDiff
from argus.services.knowledge_service import KnowledgeService


def _disabled_github_context(app_context: AppContext) -> AppContext:
    disabled_github = GitHubProvider(GitHubSettings(_env_file=None, GITHUB_BASE_URL=""))
    return AppContext(
        **{
            **app_context.__dict__,
            "github": disabled_github,
            "knowledge_service": KnowledgeService(github=disabled_github, gitlab=app_context.gitlab),
        }
    )


async def test_search_knowledge_base_without_repos_returns_empty_list(app_context):
    registry = build_registry()
    response = await registry.dispatch("search_knowledge_base", {"query": "magnet interlock"}, app_context)
    payload = json.loads(response[0].text)
    assert payload == {"status": "success", "issues": []}


async def test_search_knowledge_base_missing_query_returns_validation_error(app_context):
    registry = build_registry()
    response = await registry.dispatch("search_knowledge_base", {}, app_context)
    payload = json.loads(response[0].text)
    assert payload["status"] == "error"
    assert payload["code"] == "validation_error"


async def test_get_config_history_unconfigured_repo_returns_structured_error(app_context):
    registry = build_registry()
    response = await registry.dispatch(
        "get_config_history",
        {"repo": "https://github.com/infn-epics/ioc-chart.git", "path": "values.yaml"},
        _disabled_github_context(app_context),
    )
    payload = json.loads(response[0].text)
    assert payload["status"] == "error"
    assert payload["code"] == "github_unconfigured"


async def test_get_config_history_unknown_host_returns_structured_error(app_context):
    registry = build_registry()
    response = await registry.dispatch(
        "get_config_history",
        {"repo": "https://gitea.example.org/x/y.git", "path": "values.yaml"},
        app_context,
    )
    payload = json.loads(response[0].text)
    assert payload["status"] == "error"
    assert payload["code"] == "unsupported_git_host"


@respx.mock
async def test_get_config_history_with_ref_returns_file_content(app_context: AppContext):
    configured_github = GitHubProvider(GitHubSettings(_env_file=None, GITHUB_TOKEN="ghp_test"))
    configured_context = AppContext(
        **{
            **app_context.__dict__,
            "github": configured_github,
            "knowledge_service": KnowledgeService(github=configured_github, gitlab=app_context.gitlab),
        }
    )
    encoded = base64.b64encode(b"beamline: BTF\ndevgroup: mag\n").decode()
    respx.get("https://api.github.com/repos/infn-epics/epik8s-btf/contents/deploy/values.yaml").mock(
        return_value=httpx.Response(200, json={"content": encoded, "encoding": "base64", "sha": "abc123"})
    )
    registry = build_registry()
    response = await registry.dispatch(
        "get_config_history",
        {
            "repo": "https://github.com/infn-epics/epik8s-btf.git",
            "path": "deploy/values.yaml",
            "ref": "HEAD",
        },
        configured_context,
    )
    payload = json.loads(response[0].text)
    assert payload["status"] == "success"
    assert "devgroup: mag" in payload["content"]
    assert payload["sha"] == "abc123"


async def test_get_config_history_missing_path_defaults_to_deploy_values_yaml(app_context):
    # No "path" given - should default to deploy/values.yaml and proceed all the way to
    # the explicitly disabled provider rather than bailing out on a validation error
    # for the omitted path.
    registry = build_registry()
    response = await registry.dispatch(
        "get_config_history",
        {"repo": "https://github.com/infn-epics/ioc-chart.git"},
        _disabled_github_context(app_context),
    )
    payload = json.loads(response[0].text)
    assert payload["status"] == "error"
    assert payload["code"] == "github_unconfigured"


async def test_get_config_history_missing_repo_without_default_returns_validation_error(app_context):
    # app_context's KnowledgeService has no default_repos configured, so omitting repo
    # here has nothing to fall back to.
    registry = build_registry()
    response = await registry.dispatch("get_config_history", {"path": "deploy/values.yaml"}, app_context)
    payload = json.loads(response[0].text)
    assert payload["status"] == "error"
    assert payload["code"] == "validation_error"


@respx.mock
async def test_get_config_history_missing_repo_uses_configured_default(app_context: AppContext):
    configured_github = GitHubProvider(GitHubSettings(_env_file=None, GITHUB_TOKEN="ghp_test"))
    configured_context = AppContext(
        **{
            **app_context.__dict__,
            "github": configured_github,
            "knowledge_service": KnowledgeService(
                github=configured_github,
                gitlab=app_context.gitlab,
                default_repos=["https://github.com/infn-epics/epik8s-btf.git"],
            ),
        }
    )
    encoded = base64.b64encode(b"beamline: BTF\ndevgroup: mag\n").decode()
    respx.get("https://api.github.com/repos/infn-epics/epik8s-btf/contents/deploy/values.yaml").mock(
        return_value=httpx.Response(200, json={"content": encoded, "encoding": "base64", "sha": "abc123"})
    )
    registry = build_registry()
    # No repo, no path - both fall back to the configured default repo and deploy/values.yaml.
    response = await registry.dispatch("get_config_history", {"ref": "HEAD"}, configured_context)
    payload = json.loads(response[0].text)
    assert payload["status"] == "success"
    assert "devgroup: mag" in payload["content"]


# --- long files ---

_KEY_BODY = "MIIEowIBAAKCAQEA" + "q" * 48


def _device(n: int) -> str:
    return f"    - name: QF{n:03}\n      server: moxa-{n % 7}\n      port: {4001 + n % 16}\n      zone: LAB\n"


_LONG = (
    "beamline: lab\nadmin_password: Correct-Horse-9\nepicsConfiguration:\n  iocs:\n"
    + "".join(_device(n) for n in range(800))
    + "sshKey: |\n  -----BEGIN RSA PRIVATE KEY-----\n" + f"  {_KEY_BODY}\n" * 20 + "  -----END RSA PRIVATE KEY-----\n"
)


async def _read(app_context: AppContext, content: str, **arguments):
    github = GitHubProvider(GitHubSettings(_env_file=None, GITHUB_TOKEN="ghp_test"))
    service = KnowledgeService(
        github=github, gitlab=app_context.gitlab, default_repos=["https://github.com/example/lab.git"]
    )
    context = AppContext(**{**app_context.__dict__, "github": github, "knowledge_service": service})
    encoded = base64.b64encode(content.encode()).decode()
    with respx.mock:
        respx.get("https://api.github.com/repos/example/lab/contents/deploy/values.yaml").mock(
            return_value=httpx.Response(200, json={"content": encoded, "encoding": "base64", "sha": "abc123"})
        )
        response = await build_registry().dispatch("get_config_history", arguments, context)
    return json.loads(response[0].text), response[0].text


async def test_long_file_comes_back_as_an_outline_that_says_so(app_context):
    payload, text = await _read(app_context, _LONG, ref="HEAD")
    assert len(_LONG) > 50_000 and len(text) < 20_000
    assert "content" not in payload
    assert "4|   iocs:" in payload["outline"]
    assert payload["total_lines"] > 3000
    assert "only an outline" in payload["note"] and "search=" in payload["note"]


async def test_search_reads_one_device_without_a_ref(app_context):
    payload, text = await _read(app_context, _LONG, search="qf123")
    assert payload["matching_lines"] == 1 and "note" not in payload
    assert "- name: QF123" in payload["content"] and "zone: LAB" in payload["content"]
    assert "epicsConfiguration:" in payload["content"]
    assert len(text) < 1500


async def test_search_without_a_match_says_what_was_searched(app_context):
    payload, _ = await _read(app_context, _LONG, search="QF999")
    assert payload["matching_lines"] == 0 and "content" not in payload
    assert payload["searched"].startswith("the whole file")
    payload, _ = await _read(app_context, _LONG, search="QF001", start_line=2000)
    assert payload["matching_lines"] == 0 and payload["searched"].startswith("line 2000 to the end")


async def test_search_with_too_many_matches_says_so_and_can_go_on(app_context):
    payload, text = await _read(app_context, _LONG, search="zone: LAB")
    assert payload["matching_lines"] == 800 > payload["matching_lines_shown"]
    assert "Not all matches are shown" in payload["note"] and len(text) < 30_000
    following, _ = await _read(app_context, _LONG, search="zone: LAB", start_line=payload["next_start_line"])
    assert following["matching_lines"] == 800 - payload["matching_lines_shown"]


async def test_start_line_reads_a_part_and_says_where_to_go_on(app_context):
    payload, _ = await _read(app_context, _LONG, start_line=5, max_lines=4)
    assert payload["content"].startswith("5|     - name: QF000")
    assert payload["lines_shown"].startswith("5-8 of ") and payload["next_start_line"] == 9


async def test_wrong_line_numbers_are_refused(app_context):
    for arguments in ({"start_line": 0}, {"start_line": "5"}, {"start_line": True}, {"start_line": 10**6},
                      {"start_line": 1, "max_lines": -1}, {"search": 5}, {"search": "  "}):
        payload, _ = await _read(app_context, _LONG, **arguments)
        assert payload["code"] == "validation_error", arguments


async def test_a_part_of_a_private_key_is_never_shown(app_context):
    # Without its BEGIN line a key is not recognised any more: it must be hidden before the file is cut.
    for arguments in ({"search": _KEY_BODY[:12]}, {"start_line": 3205, "max_lines": 50}, {"start_line": 3215},
                      {"search": "sshKey"}):
        _, text = await _read(app_context, _LONG, **arguments)
        assert _KEY_BODY not in text, arguments


async def test_search_does_not_reveal_whether_a_guessed_password_is_right(app_context):
    payload, _ = await _read(app_context, _LONG, search="Correct-Horse-9")
    assert payload["matching_lines"] == 0
    payload, text = await _read(app_context, _LONG, search="admin_password")
    assert payload["matching_lines"] == 1 and "Correct-Horse-9" not in text


async def test_long_commit_diff_is_cut_and_names_the_files(app_context):
    class Service:
        async def get_commit_diff(self, repo, sha):
            return [
                FileDiff(path="small.yaml", patch="+a: 1\n"),
                FileDiff(path="big.yaml", patch="+line of a big change\n" * 3000),
                FileDiff(path="last.yaml", patch="+b: 2\n"),
                FileDiff(path="image.png"),
            ]

    context = AppContext(**{**app_context.__dict__, "knowledge_service": Service()})
    response = await build_registry().dispatch("get_config_history", {"commit_sha": "abc"}, context)
    payload = json.loads(response[0].text)
    small, big, last, image = payload["diff"]
    assert small["patch"] == "+a: 1\n" and image["patch"] is None
    assert big["patch"].endswith("+line of a big change\n") and len(big["patch"]) <= 20_000
    assert last["patch"] == ""
    assert "big.yaml, last.yaml" in payload["note"] and "small.yaml" not in payload["note"]
