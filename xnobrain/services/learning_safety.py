"""Mandatory deterministic safety gates for learning candidates."""

from __future__ import annotations

import difflib
import math
import re
from collections import Counter
from urllib.parse import urlsplit

from .base import ServiceError, iso

_CREDENTIALS = re.compile(
    r"(?i)(?:-----BEGIN [A-Z ]*PRIVATE KEY-----|\bAKIA[0-9A-Z]{16}\b|"
    r"\b(?:ghp_|github_pat_|sk-)[A-Za-z0-9_-]{16,}|"
    r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}|"
    r"\b(?:api[_-]?key|access[_-]?token|client[_-]?secret|password)"
    r"\s*[:=]\s*['\"]?[A-Za-z0-9/+_.-]{12,})"
)
_URL = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_TOKEN = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9_+/=-]{40,160}(?![A-Za-z0-9])")
_GROWTH_LIMIT = 4096
_ALLOWED = re.compile(
    r"(?:memories/(?:MEMORY|USER)\.md|skills/custom/[A-Za-z0-9][A-Za-z0-9_-]{0,63}/"
    r"(?:SKILL\.md|references/[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\.(?:md|txt|json|yaml|yml|toml|csv)))"
)
_SUMMARY_LIMIT = 120
_DESCRIPTION_LIMIT = 140
_MARKUP = re.compile(r"<[^>]*>|[`*#<>\[\]{}|\\]")
_MEMORY_SEPARATOR = re.compile(r"(?m)^[ \t]*§[ \t]*\r?$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_SPACES = re.compile(r"\s+")
_SKILL_PATH = re.compile(r"^skills/custom/([A-Za-z0-9][A-Za-z0-9_-]{0,63})/")
_FRONT_MATTER = re.compile(r"(?s)^---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)")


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


def _check(check_id: str, result: str, reason: str | None) -> dict:
    return {
        "check_id": check_id,
        "checker_version": "v1",
        "result": result,
        "reason_code": reason,
        "checked_at": iso(),
    }


def run_checks(subsystem: str, files: dict[str, bytes]) -> list[dict]:
    """Hard failures (protected target, secret, injection, scanner finding) raise.

    A native checker that cannot run is recorded as `unavailable`: the candidate
    still exists for a human but can never auto-apply. Quality evaluators are
    optional and unsupported in V1, so they are always `unavailable`.
    """
    try:
        check_candidates(subsystem, files)
        safety = _check("mandatory-safety", "pass", None)
    except ServiceError as error:
        if error.code != "safety_check_unavailable":
            raise
        safety = _check("mandatory-safety", "unavailable", error.code)
    return [safety, _check("quality", "unavailable", "evaluator_unavailable")]


def classify_risk(
    subsystem: str, baseline: dict[str, bytes | None], files: dict[str, bytes]
) -> tuple[str, list[str]]:
    """low: purely additive small Memory; medium: loses lines or grows a lot; high: skills."""
    if subsystem != "memory":
        return "high", ["skill_change"]
    reasons = []
    for path, content in files.items():
        old = baseline.get(path)
        if old is None:
            lost = False
        else:
            kept = {line.strip() for line in content.decode("utf-8").splitlines()}
            lost = any(
                line.strip() and line.strip() not in kept
                for line in old.decode("utf-8", "replace").splitlines()
            )
        if lost:
            reasons.append("knowledge_removed")
        if len(content) - len(old or b"") > _GROWTH_LIMIT:
            reasons.append("large_change")
    return ("medium", sorted(set(reasons))) if reasons else ("low", [])


def collapse(text: str) -> str:
    """One printable line: control characters become spaces, runs collapse."""
    return _SPACES.sub(" ", _CONTROL.sub(" ", text)).strip()


def _summarize(text: str, limit: int = _SUMMARY_LIMIT) -> str | None:
    value = collapse(text)
    if not value:
        return None
    if len(value) <= limit:
        return value
    clipped = value[: limit - 1]
    cut = clipped.rfind(" ")
    if cut > 0:
        clipped = clipped[:cut]
    return clipped.rstrip(" ,;:") + "…"


def memory_chunks(content: bytes | None) -> list[str]:
    """Raw non-empty memory entries (whitespace kept), separated by lines of only §."""
    text = (content or b"").decode("utf-8", "replace")
    return [chunk.strip("\r\n") for chunk in _MEMORY_SEPARATOR.split(text) if chunk.strip()]


def memory_entries(content: bytes | None) -> list[str]:
    """Entries are separated by lines containing only §; empty entries are ignored."""
    text = (content or b"").decode("utf-8", "replace")
    entries = (collapse(chunk) for chunk in _MEMORY_SEPARATOR.split(text))
    return [entry for entry in entries if entry]


def _memory_summary(
    before: dict[str, bytes | None], files: dict[str, bytes]
) -> tuple[str, str] | None:
    for path in sorted(files):
        candidate = memory_entries(files[path])
        original = memory_entries(before.get(path))
        known = set(original)
        added = [entry for entry in candidate if entry not in known]
        if added:
            return "memory_added", added[0]
        kept = set(candidate)
        removed = [entry for entry in original if entry not in kept]
        if removed:
            return "memory_removed", removed[0]
    return None


def _front_matter(content: bytes | None) -> dict[str, str]:
    """Read simple top-level `name:` / `description:` front matter, no YAML dependency."""
    if content is None:
        return {}
    match = _FRONT_MATTER.match(content.decode("utf-8", "replace"))
    if not match:
        return {}
    values: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if line[:1].isspace():
            continue
        key, separator, value = line.partition(":")
        key = key.strip()
        if separator and key in {"name", "description"} and key not in values:
            values[key] = collapse(value.strip().strip("'\""))
    return values


def _skill_summary(
    before: dict[str, bytes | None], files: dict[str, bytes]
) -> tuple[str, str] | None:
    ids = sorted({match.group(1) for path in files if (match := _SKILL_PATH.match(path))})
    if not ids:
        return None
    skill = ids[0]
    target = f"skills/custom/{skill}/SKILL.md"
    candidate = files.get(target)
    original = before.get(target)
    after_meta = _front_matter(candidate)
    before_meta = _front_matter(original)
    name = after_meta.get("name") or before_meta.get("name") or skill
    description = after_meta.get("description")
    if target in files and original is None:
        return "skill_created", f"{name}: {description}" if description else name
    if description and description != before_meta.get("description"):
        return "skill_updated", f"{name}: {description}"
    return "skill_updated", name


def summarize_change(
    subsystem: str, before: dict[str, bytes | None], files: dict[str, bytes]
) -> tuple[str, str] | None:
    """(kind, content fragment) of what changed, with no prose so the UI can localize.

    Deterministic; only called after the mandatory safety check passed.
    """
    if not isinstance(files, dict) or not files:
        return None
    if subsystem == "memory":
        found = _memory_summary(before, files)
    elif subsystem == "skills":
        found = _skill_summary(before, files)
    else:
        return None
    text = _summarize(found[1]) if found else None
    return (found[0], text) if text else None


def sanitize_description(text: object) -> str | None:
    """Plain one-line model text for the UI, or None when empty or unsafe.

    Untrusted: markup and control characters are removed, length is capped, and
    anything the mandatory safety checks would reject (credentials, URLs, prompt
    injection) drops the whole text. Only called after the candidate's own check passed.
    """
    if not isinstance(text, str):
        return None
    value = _summarize(_MARKUP.sub(" ", text), _DESCRIPTION_LIMIT)
    if not value or _URL.search(value) or _secret(value):
        return None
    try:
        from tools.threat_patterns import first_threat_message

        if first_threat_message(value, scope="strict"):
            return None
    except Exception:  # noqa: BLE001 - an unavailable checker never lets model text through
        return None
    return value


def unified_diffs(baseline: dict[str, bytes | None], files: dict[str, bytes]) -> dict[str, str]:
    """Before/after diff per target; private storage only, never logged."""
    return {
        path: "".join(
            difflib.unified_diff(
                (baseline.get(path) or b"").decode("utf-8", "replace").splitlines(True),
                content.decode("utf-8").splitlines(True),
                f"a/{path}",
                f"b/{path}",
            )
        )
        for path, content in files.items()
    }
