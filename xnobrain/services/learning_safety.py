"""Mandatory deterministic safety gates for learning candidates."""

from __future__ import annotations

import math
import re
from collections import Counter
from urllib.parse import urlsplit

from .base import ServiceError

_CREDENTIALS = re.compile(
    r"(?i)(?:-----BEGIN [A-Z ]*PRIVATE KEY-----|\bAKIA[0-9A-Z]{16}\b|"
    r"\b(?:ghp_|github_pat_|sk-)[A-Za-z0-9_-]{16,}|"
    r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}|"
    r"\b(?:api[_-]?key|access[_-]?token|client[_-]?secret|password)"
    r"\s*[:=]\s*['\"]?[A-Za-z0-9/+_.-]{12,})"
)
_URL = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_TOKEN = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9_+/=-]{40,160}(?![A-Za-z0-9])")
_ALLOWED = re.compile(
    r"(?:memories/(?:MEMORY|USER)\.md|skills/custom/[A-Za-z0-9][A-Za-z0-9_-]{0,63}/"
    r"(?:SKILL\.md|references/[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\.(?:md|txt|json|yaml|yml|toml|csv)))"
)


def _secret(text: str) -> bool:
    if _CREDENTIALS.search(text):
        return True
    for match in _URL.finditer(text):
        try:
            parsed = urlsplit(match.group())
            if (
                parsed.username
                or parsed.password
                or re.search(r"(?i)(?:token|key|secret|password)=", parsed.query)
            ):
                return True
        except ValueError:
            return True
    for match in _TOKEN.finditer(text):
        value = match.group()
        counts = Counter(value)
        entropy = -sum(
            (count / len(value)) * math.log2(count / len(value)) for count in counts.values()
        )
        if entropy >= 4.4:
            return True
    return False


def check_candidates(subsystem: str, files: dict[str, bytes]) -> None:
    """Reject unsafe input; unavailable native checkers never count as a pass."""
    if not files or len(files) > 20 or sum(map(len, files.values())) > 1024 * 1024:
        raise ServiceError("invalid candidate size", status=413, code="learning_payload_too_large")
    texts = {}
    for path, content in files.items():
        if not isinstance(path, str) or not _ALLOWED.fullmatch(path):
            raise ServiceError("protected target", status=403, code="protected_target")
        if (subsystem == "memory") != path.startswith("memories/"):
            raise ServiceError("protected target", status=403, code="protected_target")
        if not isinstance(content, bytes) or len(content) > 200 * 1024:
            raise ServiceError(
                "invalid candidate size", status=413, code="learning_payload_too_large"
            )
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError as error:
            raise ServiceError(
                "invalid candidate text", status=422, code="invalid_learning_candidate"
            ) from error
        if len(text) > 65_536:
            raise ServiceError(
                "candidate exceeds checker limit", status=413, code="learning_payload_too_large"
            )
        if _secret(text):
            raise ServiceError("candidate blocked", status=403, code="safety_blocked")
        texts[path] = text
    try:
        from tools import skills_guard
        from tools.threat_patterns import MAX_SCAN_CHARS, first_threat_message

        if MAX_SCAN_CHARS < 65_536:
            raise ServiceError(
                "safety checker unavailable", status=503, code="safety_check_unavailable"
            )

        for path, text in texts.items():
            if first_threat_message(text, scope="strict"):
                raise ServiceError("candidate blocked", status=403, code="safety_blocked")
            if subsystem == "skills":

                class ImmutableText:
                    suffix = ".txt"
                    name = "candidate.txt"

                    def read_text(self, *args, **kwargs):
                        return text

                if skills_guard.scan_file(ImmutableText(), path):
                    raise ServiceError("candidate blocked", status=403, code="safety_blocked")
    except ServiceError:
        raise
    except Exception as error:
        raise ServiceError(
            "safety checker unavailable", status=503, code="safety_check_unavailable"
        ) from error
