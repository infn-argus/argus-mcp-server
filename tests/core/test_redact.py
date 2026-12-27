import json
import time

import pytest

from argus.core.redact import HIDDEN, redact, redact_text

# Made-up values, built here so that no scanner takes this file for a leak.
RANDOM = "aB3" + "xY7" * 6
HASH = "$2b$12$" + "aB3./" * 10 + "xyz"
JWT = "eyJ" + "hbGciOiJI" * 2 + "." + "eyJzdWIi" * 2 + ".c2ln"


@pytest.mark.parametrize(
    "text, secret",
    [
        ("  password: hunter2", "hunter2"),
        ("rootPassword: \"two words\"", "two words"),
        ("password: '*starts-odd'", "starts-odd"),
        ('password: "it\'s"', "it's"),
        ('password: "a\\"b"', 'b"'),
        ("password: epics", "epics"),
        (f"-  token: {RANDOM}\n+  token: other{RANDOM}", RANDOM),
        (f"passwordHash: {HASH}", HASH),
        (f"hash is {HASH} there", HASH),
        ('{\\"msg\\":\\"x\\",\\"password\\":\\"hunter2\\"}', "hunter2"),
        ("values: a\\npassword: hunter2\\nuser: b", "hunter2"),
        (f"Authorization: Bearer {RANDOM}", RANDOM),
        (f"client_secret={RANDOM}", RANDOM),
        (f"secret: {RANDOM}", RANDOM),
        ("mongodb://argus:hunter2@db:27017/x", "hunter2"),
        (f"https://{RANDOM}@github.com/x.git", RANDOM),
        (f"GET /api?private_token={RANDOM}", RANDOM),
        (f"url: https://h/x?token={RANDOM}", RANDOM),
        ("run --db-password hunter2 --verbose", "hunter2"),
        (f"cookie {JWT}", JWT),
        ("glpat-" + "a1B2" * 5, "a1B2a1B2"),
        ("-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----", "MIIabc"),
        ("DB_PWD=hunter2", "hunter2"),
    ],
)
def test_credentials_are_hidden(text, secret):
    out = redact_text(text)
    assert secret not in out and HIDDEN in out
    assert redact_text(out) == out


@pytest.mark.parametrize(
    "text",
    [
        "secretName: olog-tls-2026",
        "git_credentials_secret: lab1-git-credentials",
        "secret: argus-olog-24-12-2026",
        "password: ${DB_PASSWORD}",
        'password: "{{ .Values.auth.password }}"',
        "password: $DB_PASSWORD",
        "password: null",
        "token:\n  enabled: true",
        "tokenEndpoint: https://iam.example.org/token",
        "AUTH_ENDPOINT_TOKEN: https://iam.example.org/realms/x/token",
        "token = current_caller_token()",
        "max_tokens: 4096",
        "PWD=/epics/iocs",
        "allowPasswordReset: false",
        "key: password",
        "SPARC:MAG:QUAD01:CURRENT_SP = 12.5",
        "caput PV:NAME 3 # Password policy is on the wiki",
    ],
)
def test_what_diagnosis_needs_stays_readable(text):
    assert redact_text(text) == text


def test_nested_results_keep_their_shape_and_their_numbers():
    result = {
        "password": 1234, "token": None, "secretName": "olog-tls", "value": 3.5, "ok": True,
        "commits": [{"diff": "- password: old1\n+ password: new1", "author": "x"}], "api_key": "k" * 5,
    }
    out = redact(result)
    assert out["password"] == out["api_key"] == HIDDEN
    assert out["commits"][0] == {"diff": f"- password: {HIDDEN}\n+ password: {HIDDEN}", "author": "x"}
    assert (out["token"], out["secretName"], out["value"], out["ok"]) == (None, "olog-tls", 3.5, True)
    json.dumps(out)
    assert result["password"] == 1234  # the original is not changed


def test_large_results_are_fast():
    started = time.perf_counter()
    redact_text("QUJD" * 500_000 + "\npassword: hunter2")
    redact_text("token " * 100_000)
    assert time.perf_counter() - started < 3
