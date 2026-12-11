"""Secret redaction: the secrets an instance or a workbench knows, and the tokens whose vendor
shape is certain, read [REDACTED] in what leaves it: tool results, transcripts, step results and
logs. Files in the workspace are never rewritten (ADR 0139)."""

from __future__ import annotations

import base64
import json
import logging
import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from urllib.parse import quote, quote_plus

from pydantic import JsonValue

from kinby.instance.code import SECRET_NAME

REDACTED = "[REDACTED]"
#: Shorter values match too much ordinary text to be told apart from a secret.
_SHORTEST = 8
#: The base64 of a shorter value is too short to tell apart from ordinary base64.
_SHORTEST_BASE64 = 12
_VENDOR_TOKENS = (
    r"\bsk-ant-[A-Za-z0-9_-]{20,}",
    r"\bsk-proj-[A-Za-z0-9_-]{20,}",
    r"\bgh[pous]_[A-Za-z0-9]{36,}",
    r"\bgithub_pat_[A-Za-z0-9_]{22,}",
    r"\bxox[baprs]-[A-Za-z0-9-]{10,}",
    r"\bAIza[0-9A-Za-z_-]{35}",
    r"\bAKIA[0-9A-Z]{16}\b",
)


class SecretRegistry:
    """The secrets to redact, each in every form text may hold it in."""

    def __init__(self) -> None:
        self._forms: set[str] = set()
        self._pattern = self._compiled()

    def register(self, secret: str) -> None:
        """Redact *secret* from now on. One shorter than eight characters is ignored."""
        trimmed = secret.strip()
        if len(trimmed) < _SHORTEST:
            return
        forms = _forms(secret) | (_forms(trimmed) if trimmed != secret else set())
        if not forms <= self._forms:
            self._forms |= forms
            self._pattern = self._compiled()

    def scrub(self, text: str) -> str:
        return self._pattern.sub(REDACTED, text)

    def _compiled(self) -> re.Pattern[str]:
        # The longest first, so a secret that holds another is redacted whole.
        known = (re.escape(form) for form in sorted(self._forms, key=len, reverse=True))
        return re.compile("|".join((*known, *_VENDOR_TOKENS)))


class RedactingFormatter(logging.Formatter):
    """A log formatter whose records, with their arguments and tracebacks, read redacted."""

    def __init__(self, secrets: SecretRegistry, fmt: str) -> None:
        super().__init__(fmt)
        self._secrets = secrets

    def format(self, record: logging.LogRecord) -> str:
        return self._secrets.scrub(super().format(record))


def environment_secrets(environment: Mapping[str, str] = os.environ) -> SecretRegistry:
    """The secrets held in *environment*: the values of variables named like secrets, and any
    secret-named fields inside a JSON value such as agy's token."""
    secrets = SecretRegistry()
    for name, value in environment.items():
        if SECRET_NAME.search(name):
            secrets.register(value)
            # A token such as agy's is a JSON document, whose own secrets also show alone.
            for token in _tokens(_parsed(value)):
                secrets.register(token)
    return secrets


def container_secrets(
    state_dir: Path, environment: Mapping[str, str] = os.environ
) -> SecretRegistry:
    """The secrets of the container: the values of its variables named like secrets, and the
    tokens in the credential files of the coding clients whose sessions *state_dir* keeps."""
    # coding_clients imports scrub_json_line from this module.
    from kinby.core.coding_clients import credential_files

    secrets = environment_secrets(environment)
    for path in credential_files(state_dir).values():
        try:
            text = path.read_text(encoding="utf-8")
        except OSError, UnicodeDecodeError:
            continue
        for token in _tokens(_parsed(text)):
            secrets.register(token)
    return secrets


def scrub_json_line(line: str, redact: Callable[[str], str]) -> str:
    """Redact one JSONL line while preserving valid JSON when a secret matches non-string JSON."""
    ending = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
    body = line[: -len(ending)] if ending else line
    scrubbed = redact(body)
    if scrubbed == body:
        return line
    try:
        json.loads(scrubbed)
    except json.JSONDecodeError:
        pass
    else:
        return scrubbed + ending
    try:
        parsed: JsonValue = json.loads(body)
    except json.JSONDecodeError:
        return scrubbed + ending
    scrubbed_value = _scrub_json(parsed, redact)
    if scrubbed_value == parsed:
        return scrubbed + ending
    return json.dumps(scrubbed_value, ensure_ascii=False) + ending


def _forms(secret: str) -> set[str]:
    forms = {
        secret,
        json.dumps(secret)[1:-1],
        json.dumps(secret, ensure_ascii=False)[1:-1],
        quote(secret),
        quote(secret, safe=""),
        quote_plus(secret),
    }
    if len(secret) >= _SHORTEST_BASE64:
        encoded = base64.b64encode(secret.encode()).decode()
        forms |= {encoded, encoded.rstrip("=")}
    return forms


def _scrub_json(value: JsonValue, redact: Callable[[str], str]) -> JsonValue:
    match value:
        case str():
            return redact(value)
        case bool() | None:
            return value
        case int() | float():
            rendered = str(value)
            scrubbed = redact(rendered)
            return scrubbed if scrubbed != rendered else value
        case list():
            if any(redact(form) == REDACTED for form in _json_forms(value)):
                return REDACTED
            scrubbed_list = [_scrub_json(item, redact) for item in value]
            if any(redact(form) != form for form in _json_forms(scrubbed_list)):
                return REDACTED
            return scrubbed_list
        case dict():
            if any(redact(form) == REDACTED for form in _json_forms(value)):
                return REDACTED
            scrubbed_dict = {redact(key): _scrub_json(item, redact) for key, item in value.items()}
            if any(redact(form) != form for form in _json_forms(scrubbed_dict)):
                return REDACTED
            return scrubbed_dict


def _json_forms(value: JsonValue) -> set[str]:
    compact = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    spaced = json.dumps(value, ensure_ascii=False)
    forms = {compact, spaced}
    if not compact.isascii():
        forms.add(json.dumps(value, separators=(",", ":")))
        forms.add(json.dumps(value))
    return forms


def _parsed(text: str) -> JsonValue:
    """*text* as JSON, or None when it is none."""
    try:
        return json.loads(text)
    except ValueError:
        return None


def _tokens(credentials: JsonValue) -> list[str]:
    """The text values of *credentials* under keys named like secrets, at any depth."""
    match credentials:
        case dict():
            return [
                token
                for key, value in credentials.items()
                for token in (
                    [value]
                    if isinstance(value, str) and SECRET_NAME.search(key)
                    else _tokens(value)
                )
            ]
        case list():
            return [token for value in credentials for token in _tokens(value)]
        case _:
            return []
