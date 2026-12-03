"""Tests acting as the person who confirms a write: the code is in the confirmation card, not the JSON."""

import json
import re


def card_code(response) -> str | None:
    """The code the confirmation card shows the person, if the response has a card."""
    for item in response[1:]:
        resource = getattr(item, "resource", None)
        if resource is not None and str(resource.uri).startswith("ui://argus/confirm/"):
            return re.search(r'data-confirmation-code="(\d+)"', resource.text).group(1)
    return None


def payload(response) -> dict:
    """The JSON answer; for a preview with a card, plus the code the person would type back as
    "confirmation_id" - so a test confirms the way the person does."""
    data = json.loads(response[0].text)
    code = card_code(response)
    if code is not None:
        assert "confirmation_id" not in data and code not in response[0].text  # never shown to the model
        data["confirmation_id"] = code
    return data
