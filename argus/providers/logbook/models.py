from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class LogbookEntry:
    id: str
    title: str
    text: str
    logbooks: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    created_at: datetime | None = None
    author: str | None = None
    # A link to the entry's page, when the source has one (the Knowledge
    # Hub's ready-made Markdown link); None from Olog.
    url: str | None = None
    # Files attached in Olog: [{"id", "filename", "mime_type"}].
    attachments: list[dict[str, str]] = field(default_factory=list)


@dataclass
class LogbookAttachment:
    """A file to upload with an entry (e.g. a chart as PNG).

    `id` is Olog's attachment id, chosen by the client: the entry's text can
    show an image before it is uploaded, as ![](attachment/<id>)."""

    filename: str
    content: bytes
    mime_type: str
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
