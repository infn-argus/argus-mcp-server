"""Config history and issue/ticket knowledge base tools, spanning GitHub and
GitLab. Read-only: no issue creation, no commenting, no commits — ARGUS can
surface past problems/solutions and config history, never write to a repo.
"""

from __future__ import annotations

import dataclasses
from typing import Any

from argus.core.context import AppContext
from argus.core.errors import ValidationError
from argus.core.excerpt import MAX_CHARS, outline, read_lines, search_lines
from argus.core.redact import redact_text
from argus.mcp_server.tools.registry import ToolDefinition
from argus.providers.git.models import FileContent, FileDiff

_REPO_URL_DESC = (
    "A git URL, e.g. https://baltig.infn.it/lnf-da-control/epik8s-btf.git (a beamline's own deploy repo) "
    "or https://github.com/infn-epics/ioc-chart.git (the shared IOC template repo)."
)

_DEFAULT_CONFIG_PATH = "deploy/values.yaml"
_DEFAULT_LINES = 200

_SEARCH_KB_SCHEMA = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "description": "Free-text search query, e.g. 'BTF2 magnet interlock'."},
        "repos": {
            "type": "array",
            "items": {"type": "string"},
            "description": f"Repos to search. {_REPO_URL_DESC} Defaults to the configured repo list if omitted.",
        },
        "state": {
            "type": "string",
            "enum": ["all", "open", "closed"],
            "description": "Filter by issue state. Defaults to all.",
        },
    },
    "required": ["query"],
}

_CONFIG_HISTORY_SCHEMA = {
    "type": "object",
    "properties": {
        "repo": {
            "type": "string",
            "description": (
                "Optional - defaults to this beamline's own configured repo (GIT_DEFAULT_REPOS) when "
                f"omitted, which is correct for almost every call. Only pass this to look at a *different* "
                f"repo instead. {_REPO_URL_DESC}"
            ),
        },
        "path": {
            "type": "string",
            "description": (
                f"File path within the repo. Optional - defaults to '{_DEFAULT_CONFIG_PATH}' (this "
                "beamline's own deployment config) when omitted."
            ),
        },
        "limit": {"type": "integer", "description": "Maximum number of commits to return. Defaults to 20."},
        "commit_sha": {
            "type": "string",
            "description": "If given, return this commit's diff instead of the file's commit history.",
        },
        "ref": {
            "type": "string",
            "description": (
                "If given (e.g. 'HEAD' for the current version, or a branch/tag/commit sha), return the "
                "file's full content at that ref instead of its commit history. 'HEAD' resolves to "
                "whatever branch this beamline is actually deployed from (GIT_DEFAULT_REF) — not "
                "necessarily the repo's default branch, some beamlines deploy from a non-default one — "
                "so it's always safe to pass literally 'HEAD' for 'the current deployed config', never "
                "guess a branch name. Use this to read the current beamline inventory (IOCs, devices, "
                "zones, geo, devgroup/devtype, connection IPs) straight out of a config file like "
                "deploy/values.yaml. A long file comes back as an outline: use search or start_line."
            ),
        },
        "search": {
            "type": "string",
            "description": (
                "Return only the parts of the file that contain this text (any case), each with the whole "
                "entry it belongs to and its line numbers: a device or IOC name, an IP, a port. The best way "
                "to read a long config file. Uses the current version unless ref is given."
            ),
        },
        "start_line": {
            "type": "integer",
            "description": "Read the file from this line on (or search from it on). Line numbers are in the outline.",
        },
        "max_lines": {
            "type": "integer",
            "description": f"With start_line: how many lines to read. Defaults to {_DEFAULT_LINES}.",
        },
    },
    "required": [],
}


async def _search_knowledge_base(arguments: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
    query = arguments.get("query")
    if not query or not isinstance(query, str):
        raise ValidationError("query cannot be empty and must be a string.")

    issues = await ctx.knowledge_service.search_knowledge_base(
        query, repos=arguments.get("repos"), state=arguments.get("state", "all")
    )
    return {"issues": [dataclasses.asdict(i) for i in issues]}


def _positive(arguments: dict[str, Any], name: str) -> int | None:
    value = arguments.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValidationError(f"{name} must be a whole number from 1.")
    return value


async def _get_config_history(arguments: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
    repo = arguments.get("repo")
    if repo is not None and not isinstance(repo, str):
        raise ValidationError("repo must be a string.")
    path = arguments.get("path") or _DEFAULT_CONFIG_PATH
    if not isinstance(path, str):
        raise ValidationError("path must be a string.")
    search = arguments.get("search") or None
    if search is not None and (not isinstance(search, str) or not search.strip()):
        raise ValidationError("search must be the text to look for.")
    start_line = _positive(arguments, "start_line")
    max_lines = _positive(arguments, "max_lines")

    commit_sha = arguments.get("commit_sha")
    if commit_sha:
        diff = await ctx.knowledge_service.get_commit_diff(repo, commit_sha)
        return _shown_diff(commit_sha, diff)

    ref = arguments.get("ref")
    if ref or search or start_line or max_lines:
        file = await ctx.knowledge_service.get_file(repo, path, ref or "HEAD")
        return _shown_file(file, search.strip() if search else None, start_line, max_lines)

    limit = arguments.get("limit", 20)
    history = await ctx.knowledge_service.get_config_history(repo, path, limit=limit)
    return {"history": [dataclasses.asdict(c) for c in history]}


def _shown_file(
    file: FileContent, search: str | None, start_line: int | None, max_lines: int | None
) -> dict[str, Any]:
    """The whole file when it is short; otherwise what was asked for, or an outline to ask from."""
    # Hidden before cutting: a private key whose first line is left out would not be recognised. It also
    # keeps search from telling whether a guessed password is in the file.
    text = redact_text(file.content)
    total = len(text.splitlines())
    result: dict[str, Any] = {"repo": file.repo, "path": file.path, "ref": file.ref, "sha": file.sha}
    if start_line and start_line > max(total, 1):
        raise ValidationError(f"start_line is {start_line}, but the file has {total} lines.")

    if search:
        found = search_lines(text, search, start_line or 1)
        whole = "the whole file" if not start_line or start_line == 1 else f"line {start_line} to the end"
        result |= {"search": search, "searched": f"{whole} ({total} lines in all)", "matching_lines": found.matches}
        if not found.matches:
            return result | {"note": f"No line contains this text in {whole}. Names may be spelled differently here."}
        result["content"] = found.text
        if found.next_start_line:
            result |= {
                "matching_lines_shown": found.shown,
                "next_start_line": found.next_start_line,
                "note": "Not all matches are shown. Use a more precise search, or repeat it with start_line = "
                        "next_start_line for the rest.",
            }
        return result

    if start_line or max_lines:
        first = start_line or 1
        part, last = read_lines(text, first, max_lines or _DEFAULT_LINES)
        result |= {"content": part, "lines_shown": f"{first}-{last} of {total}"}
        if last < total:
            result["next_start_line"] = last + 1
        return result

    if len(text) <= MAX_CHARS:
        return result | {"content": text}

    headings, complete = outline(text)
    return result | {
        "outline": headings,
        "total_lines": total,
        "note": (
            f"This file is too long to show ({total} lines, {len(text)} characters). This is only an outline of it, "
            f"as 'line number| text'{'' if complete else ', and the outline itself is cut'}; what it does not "
            "list may still be in the file. Call again with search='<device, IOC, IP...>' for the entries that "
            "contain it, or with start_line for a part."
        ),
    }


def _shown_diff(commit_sha: str, diff: list[FileDiff]) -> dict[str, Any]:
    """The changes of a commit, cut to what fits, with the files whose changes are not all there."""
    left = MAX_CHARS
    files = []
    cut = []
    for change in diff:
        entry = dataclasses.asdict(change)
        patch = redact_text(change.patch or "")
        if len(patch) > left:
            entry["patch"] = patch[: patch.rfind("\n", 0, left) + 1] if left else ""
            cut.append(change.path)
        elif change.patch is not None:
            entry["patch"] = patch
        left = max(0, left - len(patch))
        files.append(entry)
    result: dict[str, Any] = {"commit_sha": commit_sha, "diff": files}
    if cut:
        result["note"] = (
            f"Too long to show: the changes of {', '.join(cut[:20])}{' and others' if len(cut) > 20 else ''} are "
            "cut or left out. To see how a file was after this commit, read it with ref = this commit and search."
        )
    return result


TOOLS = [
    ToolDefinition(
        name="search_knowledge_base",
        description="Search issues/tickets across configured repos for past problems and how they were resolved.",
        input_schema=_SEARCH_KB_SCHEMA,
        handler=_search_knowledge_base,
    ),
    ToolDefinition(
        name="get_config_history",
        description=(
            "Read a config file from a beamline's deployment repo (pass ref='HEAD' for its current "
            "content), its git commit history, or a specific commit's diff — the source of truth for "
            "static beamline metadata: IOCs, devices, zones, connection details (IPs, ports, servers), "
            "geo coordinates, asset/documentation links, and other per-device/per-IOC configuration. "
            "Both repo and path are optional and default to THIS beamline's own deploy repo and "
            f"'{_DEFAULT_CONFIG_PATH}'. To read one device or IOC in it, pass search='<its name>': you get "
            "its whole entry. ref='HEAD' alone returns a short file whole and a long one as an outline with "
            "line numbers, to read further with search or start_line; no arguments at all return the list of "
            "commits. Never say that something is not configured from an outline: search for it. Only pass repo "
            "explicitly to look at a *different* repo (e.g. the shared ioc-chart template repo). For "
            "narrative, non-structured context deploy/values.yaml can't carry — what this beamline is "
            "for, PV/terminology conventions, who to contact, common operational procedures, safety "
            "notes — pass path='ARGUS.md' with ref='HEAD' instead, if that beamline's repo has one; it "
            "won't exist for every beamline. For "
            "'what magnets/quadrupoles/vacuum devices/etc. exist on this beamline' specifically, use "
            "list_beamline_devices instead — it parses and classifies this same file for you (including "
            "iocDefaults template inheritance, which a raw read of this file will miss). For live PV "
            "values/status of a device you already know the name of, use get_device/device_status/"
            "diagnose_device instead; ChannelFinder only resolves a known device name to its PVs, it "
            "doesn't enumerate devices by category or carry this static metadata."
        ),
        input_schema=_CONFIG_HISTORY_SCHEMA,
        handler=_get_config_history,
    ),
]
