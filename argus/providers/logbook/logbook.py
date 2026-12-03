"""Electronic logbook provider, against an olog-compatible REST API.

Olog/phoebus-olog is the de facto standard EPICS-world electronic logbook
(used at SNS, ESS, BNL, etc.); this client is generic enough to also work
against olog-API-compatible forks.

Authentication: when the tool call carries the caller's own access token
(core/request_context.current_caller_token - forwarded by LibreChat from the
user's INFN AAI login), Olog is called as that person, Bearer token - Olog
validates it as an OAuth2 resource server (its oauth2.issueUri), so reads
follow their permissions and entries they create are theirs. Otherwise the
configured account (LOGBOOK_USERNAME/LOGBOOK_PASSWORD), if any, is used.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import ClassVar

import httpx

from argus.config.settings import LogbookSettings
from argus.core.jwt_claims import expired as token_expired
from argus.core.request_context import current_caller_token
from argus.providers.base import ProviderHealth, ProviderStatus
from argus.providers.logbook.exceptions import (
    LogbookQueryError,
    LogbookRefusedError,
    LogbookSignInError,
    LogbookTimeoutError,
    LogbookUnavailableError,
    LogbookUnconfiguredError,
)
from argus.providers.logbook.models import LogbookAttachment, LogbookEntry


class LogbookProvider:
    name: ClassVar[str] = "logbook"

    def __init__(self, settings: LogbookSettings) -> None:
        self._settings = settings

    def is_configured(self) -> bool:
        return bool(self._settings.base_url)

    def _auth(self) -> tuple[str, str] | None:
        if self._settings.username and self._settings.password:
            return (self._settings.username, self._settings.password)
        return None

    def _client(self, timeout: float) -> httpx.AsyncClient:
        """As the caller when this tool call carries their token, else as the configured account."""
        token = current_caller_token()
        if token:
            return httpx.AsyncClient(timeout=timeout, headers={"Authorization": f"Bearer {token}"})
        return httpx.AsyncClient(timeout=timeout, auth=self._auth())

    def require_writer(self) -> None:
        """Stop a write that could only reach Olog without a valid sign-in, saying why.

        LibreChat forwards the user's INFN AAI access token, taken when the
        user's message arrived, with each call while it is valid, and nothing
        at all once it has expired - which happens within one long answer,
        since AAI tokens last minutes. A new message carries a renewed one.
        Sent on without credentials, Olog would just answer 403."""
        token = current_caller_token()
        if token and token_expired(token):
            raise LogbookSignInError(
                "The user's sign-in token expired during this answer, so the logbook would refuse this. "
                "Nothing was written. Do not retry now: tell the user, and ask them to send the request again "
                "in a new message (that renews the sign-in; if it keeps failing, reload the page)."
            )
        if not token and self._auth() is None:
            raise LogbookSignInError(
                "No valid sign-in reached ARGUS with this call (the user's token has probably expired during this "
                "answer), and the logbook only accepts entries from signed-in users. Nothing was written. Do not "
                "retry now: tell the user, and ask them to send the request again in a new message (that renews "
                "the sign-in; if it keeps failing, reload the page)."
            )

    async def resolve_logbooks(self, names: list[str], *, timeout: float = 5.0) -> list[str]:
        """The logbook names as Olog spells them ('Operations' -> 'operations'); an unknown one is refused
        here, with the valid names, before anything is sent. Unchanged when Olog's list can't be read.

        A name spelled exactly as a logbook is that logbook. Otherwise case is ignored - unless that
        fits several logbooks: BTF has both "TEST" and "test", and "Test" must not pick one silently."""
        known = await self.list_logbooks(timeout=timeout)
        if not known:
            return list(names)
        resolved, unknown, ambiguous = [], [], []
        for name in names:
            wanted = name.strip()
            if wanted in known:
                resolved.append(wanted)
                continue
            matches = [k for k in known if k.lower() == wanted.lower()]
            if len(matches) == 1:
                resolved.append(matches[0])
            elif matches:
                ambiguous.append((name, matches))
            else:
                unknown.append(name)
        if unknown:
            raise LogbookRefusedError(
                f"No logbook named {', '.join(repr(n) for n in unknown)} here. The logbooks are: "
                f"{', '.join(known)}. Ask the user which one if it is not clear."
            )
        if ambiguous:
            name, matches = ambiguous[0]
            raise LogbookRefusedError(
                f"{name!r} could be any of the logbooks {', '.join(repr(m) for m in matches)}, which differ only "
                "in case. Ask the user which one, and use that name exactly as written."
            )
        return list(dict.fromkeys(resolved))

    async def _refusal(self, exc: httpx.HTTPStatusError, action: str, timeout: float) -> LogbookRefusedError:
        """Olog's own reason for refusing, with the valid logbook names when a name was the problem."""
        try:
            reason = exc.response.json().get("message") or exc.response.text
        except ValueError:
            reason = exc.response.text
        reason = (reason or exc.response.reason_phrase or "").strip()[:300]
        status = exc.response.status_code
        message = f"Olog refused to {action} (HTTP {status}): {reason}"
        if status == 401 or status == 403:
            if current_caller_token() or self._auth():
                message += " - the signed-in user (or ARGUS's configured account) may not do this in Olog."
            else:
                message += (" - no sign-in reached ARGUS with this call (it has probably expired): ask the "
                            "user to send the request again in a new message.")
        if "logbook" in reason.lower() and "invalid" in reason.lower():
            names = await self.list_logbooks(timeout=timeout)
            if names:
                message += f". Valid logbooks here: {', '.join(names)}."
        return LogbookRefusedError(message)

    async def list_logbooks(self, *, timeout: float = 5.0) -> list[str]:
        """The logbook names Olog knows (as the caller); empty if they can't be read."""
        try:
            async with self._client(timeout) as client:
                resp = await client.get(f"{self._settings.base_url}/Olog/logbooks")
                resp.raise_for_status()
                return sorted(lb.get("name") for lb in resp.json() if isinstance(lb, dict) and lb.get("name"))
        except (httpx.HTTPError, ValueError, TypeError):
            return []

    async def health(self) -> ProviderHealth:
        if not self.is_configured():
            return ProviderHealth(name=self.name, status=ProviderStatus.UNCONFIGURED)
        try:
            async with httpx.AsyncClient(timeout=3, auth=self._auth()) as client:
                resp = await client.get(f"{self._settings.base_url}/Olog/logbooks")
            if resp.status_code < 500:
                return ProviderHealth(name=self.name, status=ProviderStatus.OK)
        except httpx.HTTPError as exc:
            return ProviderHealth(name=self.name, status=ProviderStatus.UNAVAILABLE, detail=str(exc))
        return ProviderHealth(name=self.name, status=ProviderStatus.UNAVAILABLE)

    def _require_configured(self) -> None:
        if not self.is_configured():
            raise LogbookUnconfiguredError("Logbook is not configured (set LOGBOOK_BASE_URL).")

    async def search_entries(
        self,
        *,
        logbook: str | None = None,
        tags: list[str] | None = None,
        text: str | None = None,
        since: datetime | None = None,
        limit: int = 20,
        timeout: float = 5.0,
    ) -> list[LogbookEntry]:
        self._require_configured()
        params: dict[str, str] = {"limit": str(limit)}
        if logbook:
            params["logbooks"] = logbook
        if tags:
            params["tags"] = ",".join(tags)
        if text:
            # "text" (also accepted as "desc"/"description") is the real
            # olog service's free-text-in-description search param -- "search"
            # is not recognized at all and was silently ignored server-side
            # (LogSearchUtil.java's param switch has an explicit "unsupported
            # search parameters are ignored" default case), confirmed by
            # reading phoebus-olog's actual source. This means every existing
            # caller passing `text` (get_alarm_history, get_maintenance_history)
            # was never actually filtering by it.
            params["text"] = text
        if since:
            # phoebus-olog parses start/end with its own TimestampFormats
            # (phoebus-olog/src/main/java/org/phoebus/util/time/), which only
            # knows space-separated patterns - "yyyy-MM-dd HH:mm:ss.SSS" and
            # shorter - and no ISO form at all: "2026-10-20T15:10:00Z" is
            # rejected with 400 "Invalid start and end times", confirmed live
            # against BTF's Olog (the copy in phoebus/core/util does accept
            # ISO_INSTANT, which is what an earlier fix was based on). Those
            # patterns carry no zone: Olog reads them in the `tz` parameter's
            # zone, else the server's own. So send UTC and say so.
            params["start"] = _olog_timestamp(since)
            params["tz"] = "UTC"

        url = f"{self._settings.base_url}/Olog/logs"
        try:
            async with self._client(timeout) as client:
                resp = await client.get(url, params=params)
                resp.raise_for_status()
                payload = resp.json()
        except httpx.TimeoutException as exc:
            raise LogbookTimeoutError("Timeout searching logbook entries") from exc
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code < 500:
                raise await self._refusal(exc, "search the logbook", timeout) from exc
            raise LogbookUnavailableError(f"Logbook error: {exc}") from exc
        except httpx.HTTPError as exc:
            raise LogbookUnavailableError(f"Logbook unreachable: {exc}") from exc

        try:
            return [_to_entry(item) for item in payload]
        except (KeyError, TypeError) as exc:
            raise LogbookQueryError(f"Unexpected logbook response shape: {exc}") from exc

    async def create_entry(
        self,
        title: str,
        text: str,
        logbooks: list[str],
        tags: list[str] | None = None,
        *,
        attachments: list[LogbookAttachment] | None = None,
        timeout: float = 5.0,
    ) -> LogbookEntry:
        """Post a new entry; with attachments, entry and files go in one multipart request,
        so the entry never exists without them."""
        self._require_configured()
        self.require_writer()
        logbooks = await self.resolve_logbooks(logbooks, timeout=timeout)
        body = {
            "title": title,
            "description": text,
            "logbooks": [{"name": lb} for lb in logbooks],
            "tags": [{"name": t} for t in (tags or [])],
        }
        url = f"{self._settings.base_url}/Olog/logs"
        try:
            async with self._client(_upload_timeout(timeout, attachments)) as client:
                if attachments:
                    body["attachments"] = [_attachment_meta(a) for a in attachments]
                    resp = await client.put(f"{url}/multipart", files=_multipart(body, attachments))
                else:
                    resp = await client.put(url, json=body)
                resp.raise_for_status()
                payload = resp.json()
        except httpx.TimeoutException as exc:
            raise LogbookTimeoutError("Timeout creating logbook entry") from exc
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code < 500:
                raise await self._refusal(exc, "create the entry", timeout) from exc
            raise LogbookUnavailableError(f"Logbook error: {exc}") from exc
        except httpx.HTTPError as exc:
            raise LogbookUnavailableError(f"Logbook unreachable: {exc}") from exc

        return _to_entry(payload)

    async def _get_raw(self, client: httpx.AsyncClient, olog_id: str) -> dict:
        resp = await client.get(f"{self._settings.base_url}/Olog/logs/{olog_id}")
        if resp.status_code == 404:
            raise LogbookQueryError(f"No logbook entry {olog_id}.")
        resp.raise_for_status()
        return resp.json()

    async def get_entry(self, entry_id: str | int, *, timeout: float = 5.0) -> LogbookEntry:
        """One entry, read straight from Olog - e.g. before changing it."""
        self._require_configured()
        olog_id = olog_entry_id(entry_id)
        try:
            async with self._client(timeout) as client:
                payload = await self._get_raw(client, olog_id)
        except httpx.TimeoutException as exc:
            raise LogbookTimeoutError(f"Timeout reading logbook entry {olog_id}") from exc
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code < 500:
                raise await self._refusal(exc, f"read entry {olog_id}", timeout) from exc
            raise LogbookUnavailableError(f"Logbook error: {exc}") from exc
        except httpx.HTTPError as exc:
            raise LogbookUnavailableError(f"Logbook unreachable: {exc}") from exc
        return _to_entry(payload)

    async def update_entry(
        self,
        entry_id: str | int,
        *,
        title: str | None = None,
        text: str | None = None,
        logbooks: list[str] | None = None,
        tags: list[str] | None = None,
        attachments: list[LogbookAttachment] | None = None,
        append_text: str | None = None,
        timeout: float = 5.0,
    ) -> LogbookEntry:
        """Change an existing entry. Olog keeps the previous version as history.

        Olog's update replaces the whole record (POST /Olog/logs/{id}), so the
        current one is read first and only the given fields change - its
        attachments, properties and anything else ARGUS doesn't model are sent
        back untouched. Olog checks that the caller may write to every logbook
        involved, so with a forwarded user token this is that person's edit.

        New attachments are added to the ones the entry has, in the same
        update (POST /Olog/logs/multipart: the record lists old and new
        attachments, and a file part comes with each new one). `append_text`
        is added after the text - the new one, or else the stored Markdown
        (Olog's "source"; "description" is only its plain-text rendering).
        """
        self._require_configured()
        self.require_writer()
        if logbooks is not None:
            logbooks = await self.resolve_logbooks(logbooks, timeout=timeout)
        olog_id = olog_entry_id(entry_id)
        try:
            async with self._client(timeout) as client:
                record = await self._get_raw(client, olog_id)
                if title is not None:
                    record["title"] = title
                if append_text:
                    current = text if text is not None else (record.get("source") or record.get("description") or "")
                    text = f"{current.rstrip()}\n\n{append_text}" if current.strip() else append_text
                if text is not None:
                    record["description"] = text
                    if "source" in record:
                        record["source"] = text
                if logbooks is not None:
                    record["logbooks"] = [{"name": lb} for lb in logbooks]
                if tags is not None:
                    record["tags"] = [{"name": t} for t in tags]
                if attachments:
                    record["attachments"] = [*(record.get("attachments") or []),
                                             *(_attachment_meta(a) for a in attachments)]
                    resp = await client.post(f"{self._settings.base_url}/Olog/logs/multipart",
                                             files=_multipart(record, attachments),
                                             timeout=_upload_timeout(timeout, attachments))
                else:
                    resp = await client.post(f"{self._settings.base_url}/Olog/logs/{olog_id}", json=record)
                resp.raise_for_status()
                payload = resp.json()
        except httpx.TimeoutException as exc:
            raise LogbookTimeoutError(f"Timeout updating logbook entry {olog_id}") from exc
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code < 500:
                raise await self._refusal(exc, f"update entry {olog_id}", timeout) from exc
            raise LogbookUnavailableError(f"Logbook error: {exc}") from exc
        except httpx.HTTPError as exc:
            raise LogbookUnavailableError(f"Logbook unreachable: {exc}") from exc
        return _to_entry(payload)


# A bare Olog id, or the Knowledge Hub's code for that entry: OLOG-<FACILITY>-<id>,
# with a workspace suffix when two workspaces share a facility (olog_logbook.py).
# Strict on purpose: a device name like "QF12" must not become entry 12.
_OLOG_ID = re.compile(r"^(?:OLOG-[A-Za-z0-9_]+-)?(\d+)(?:-[A-Za-z0-9-]+)?$", re.IGNORECASE)


def olog_entry_id(entry_id: str | int) -> str:
    """Olog's numeric id from "1234", 1234, or the Knowledge Hub's code for that entry ("OLOG-SPARC-1234")."""
    text = str(entry_id).strip()
    match = _OLOG_ID.match(text)
    if not text or match is None or (not text.isdigit() and not text.upper().startswith("OLOG-")):
        raise LogbookQueryError(f"Not a logbook entry id: {entry_id!r} (expected e.g. 1234 or OLOG-SPARC-1234).")
    return match.group(1)


def _olog_timestamp(when: datetime) -> str:
    """`when` in UTC, as Olog's "yyyy-MM-dd HH:mm:ss.SSS"; a naive datetime is taken as UTC."""
    utc = when.astimezone(timezone.utc) if when.tzinfo else when.replace(tzinfo=timezone.utc)
    return utc.strftime("%Y-%m-%d %H:%M:%S.") + f"{utc.microsecond // 1000:03d}"


def _attachment_meta(attachment: LogbookAttachment) -> dict[str, str]:
    # Olog pairs each file part with this record by filename, and stores it under this id.
    return {"id": attachment.id, "filename": attachment.filename, "fileMetadataDescription": attachment.mime_type}


def _multipart(record: dict, attachments: list[LogbookAttachment]) -> list[tuple[str, tuple]]:
    """Olog's multipart form: the record as a JSON part "logEntry", then one "files" part per file."""
    names = [a.filename for a in attachments]
    if len(set(names)) != len(names):
        raise LogbookQueryError(f"Attachment file names must differ (Olog matches files by name): {names}")
    return [
        ("logEntry", (None, json.dumps(record), "application/json")),
        *(("files", (a.filename, a.content, a.mime_type)) for a in attachments),
    ]


def _upload_timeout(timeout: float, attachments: list[LogbookAttachment] | None) -> float:
    """Files take longer than a JSON record: at least 30 s when there are any."""
    return max(timeout, 30.0) if attachments else timeout


def _to_entry(payload: dict) -> LogbookEntry:
    created = payload.get("createdDate")
    return LogbookEntry(
        id=str(payload.get("id", "")),
        title=payload.get("title", ""),
        # The Markdown as written ("source"), not Olog's plain-text rendering of it
        # ("description"): sent back on an edit, it keeps formatting and images.
        text=payload.get("source") or payload.get("description", ""),
        logbooks=[lb.get("name") for lb in payload.get("logbooks", [])],
        tags=[t.get("name") for t in payload.get("tags", [])],
        created_at=datetime.fromtimestamp(created / 1000) if isinstance(created, (int, float)) else None,
        author=payload.get("owner"),
        attachments=[
            {"id": a.get("id", ""), "filename": a.get("filename", ""), "mime_type": a.get("fileMetadataDescription", "")}
            for a in payload.get("attachments") or [] if isinstance(a, dict)
        ],
    )
