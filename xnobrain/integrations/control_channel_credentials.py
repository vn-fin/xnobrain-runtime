"""Control's encrypted channel credentials, held in memory only.

Control owns the ciphertext. This module authenticates every call with the
workspace workload identity, keeps fetched values in a process-local map, and
never writes a secret to a profile ``.env``, ``os.environ``, or a log line.
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from opentelemetry import propagate

from .workload_identity import (
    WorkloadIdentity,
    WorkloadIdentityError,
    resolve_service_identity,
)

_LOGGER = logging.getLogger(__name__)
_PATH = "/xnobrain/api/control/internal/v1/workspace-channel-credentials"
_TIMEOUT_SECONDS = 5.0
_STATUS_TTL_SECONDS = 30.0
_MAX_VALUE_BYTES = 4096
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{2,63}$")
_STORABLE_SUFFIXES = ("_BOT_TOKEN", "_APP_TOKEN", "_SECRET")
_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
_MASK_PREFIX = "\u2026"

_LOCK = threading.RLock()
# profile id -> platform -> env name -> value
_VALUES: dict[str, dict[str, dict[str, str]]] = {}
_STATUS_CACHE: tuple[float, str] | None = None


class ChannelCredentialError(Exception):
    """Stable store failure; the message is a code, never a body or secret."""

    def __init__(self, reason: str, status: int = 0):
        super().__init__(reason)
        self.reason = reason
        self.status = status


@dataclass(frozen=True)
class CredentialRecord:
    """One profile/platform credential record; values never appear in repr."""

    profile_id: str
    platform: str
    values: dict[str, str] = field(default_factory=dict, repr=False)
    masked: dict[str, str] = field(default_factory=dict)
    revision: int = 0
    updated_at: str = ""


def storable_env(name: object) -> bool:
    """True only for env names Control's channel credential allowlist accepts."""
    text = str(name or "").strip()
    return bool(_ENV_NAME.fullmatch(text)) and text.endswith(_STORABLE_SUFFIXES)


def mask_secret(value: object) -> str | None:
    """Return the last four characters behind an ellipsis, never the value."""
    text = str(value or "")
    if not text:
        return None
    return _MASK_PREFIX + text[-4:]


def _failure(reason: str) -> None:
    # Stable reason and event only; never a body, URL, or credential.
    _LOGGER.warning(
        "channel credential store unavailable",
        extra={"event": "channel_credential_store_unavailable", "reason": reason},
    )


def _data(payload: object) -> dict:
    """Accept either the bare contract object or Control's data envelope."""
    if not isinstance(payload, dict):
        raise ValueError("invalid credential response")
    wrapped = payload.get("data")
    return wrapped if isinstance(wrapped, dict) else payload


def _record(payload: object) -> CredentialRecord:
    body = _data(payload)
    profile_id = str(body.get("profile_id") or "")
    platform = str(body.get("platform") or "")
    if not profile_id or not platform:
        raise ValueError("invalid credential response")
    raw_values = body.get("values")
    values: dict[str, str] = {}
    if isinstance(raw_values, dict):
        for key, value in raw_values.items():
            name = str(key or "")
            text = str(value or "")
            if name and text and len(text.encode("utf-8")) <= _MAX_VALUE_BYTES:
                values[name] = text
    raw_masked = body.get("masked")
    masked = (
        {str(key): str(value) for key, value in raw_masked.items() if str(key) and value}
        if isinstance(raw_masked, dict)
        else {}
    )
    revision = body.get("revision")
    return CredentialRecord(
        profile_id=profile_id,
        platform=platform,
        values=values,
        masked=masked,
        revision=revision if isinstance(revision, int) and not isinstance(revision, bool) else 0,
        updated_at=str(body.get("updated_at") or ""),
    )


class ChannelCredentialClient:
    """Fetch, replace, and delete one workspace's encrypted channel values."""

    def __init__(self, client=None):
        self._client = client

    # -- identity ---------------------------------------------------------

    @staticmethod
    def identity() -> WorkloadIdentity | None:
        """Return the workspace service identity, or ``None`` when unconfigured."""
        try:
            return resolve_service_identity()
        except WorkloadIdentityError as error:
            _failure(error.reason)
            return None

    def configured(self) -> bool:
        return self.identity() is not None

    # -- transport --------------------------------------------------------

    def _request(self, method: str, path: str, payload: dict | None = None) -> dict:
        identity = self.identity()
        if identity is None:
            raise ChannelCredentialError("not_configured")
        endpoint = os.getenv("RUNTIME_CONTROL_URL", "").rstrip("/")
        if not endpoint:
            raise ChannelCredentialError("not_configured")
        headers = {
            "Authorization": "Bearer " + identity.token,
            "X-XNOBrain-Workspace-ID": identity.workspace_id,
        }
        propagate.inject(headers)
        try:
            response = self._send(method, endpoint + path, headers, payload)
        except (httpx.HTTPError, ValueError, TypeError, AttributeError) as error:
            raise ChannelCredentialError("network") from error
        if response.status_code == 503:
            raise ChannelCredentialError("unavailable", 503)
        if response.status_code < 200 or response.status_code >= 300:
            raise ChannelCredentialError("http_" + str(response.status_code), response.status_code)
        try:
            return _data(response.json())
        except (ValueError, TypeError, AttributeError) as error:
            raise ChannelCredentialError("invalid_response") from error

    def _send(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        payload: dict | None,
    ):
        if self._client is not None:
            return self._client.request(method, url, headers=headers, json=payload)
        with httpx.Client(
            timeout=_TIMEOUT_SECONDS,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            return client.request(method, url, headers=headers, json=payload)

    # -- contract ---------------------------------------------------------

    def status(self, *, refresh: bool = False) -> str:
        """Return ``available``, ``unavailable``, ``unconfigured``, or ``error``."""
        global _STATUS_CACHE
        if not self.configured():
            return "unconfigured"
        now = time.monotonic()
        if not refresh:
            with _LOCK:
                cached = _STATUS_CACHE
            if cached is not None and now - cached[0] < _STATUS_TTL_SECONDS:
                return cached[1]
        try:
            body = self._request("GET", _PATH + "/status")
            value = "available" if body.get("available") is True else "unavailable"
        except ChannelCredentialError as error:
            if error.reason == "unavailable":
                value = "unavailable"
            elif error.reason == "not_configured":
                value = "unconfigured"
            else:
                value = "error"
            _failure(error.reason)
        with _LOCK:
            _STATUS_CACHE = (now, value)
        return value

    def fetch(self, profile_ids: list[str] | None = None) -> list[CredentialRecord]:
        """Fetch every credential record, optionally limited to profile ids."""
        payload: dict = {}
        if profile_ids is not None:
            payload["profile_ids"] = [str(item) for item in profile_ids]
        body = self._request("POST", _PATH + "/fetch", payload)
        items = body.get("items")
        if not isinstance(items, list):
            raise ChannelCredentialError("invalid_response")
        records: list[CredentialRecord] = []
        for item in items:
            try:
                records.append(_record(item))
            except (ValueError, TypeError, AttributeError) as error:
                raise ChannelCredentialError("invalid_response") from error
        return records

    def platform_values(self, profile_id: str, platform: str) -> dict[str, str]:
        """Return the current values for one profile/platform, or ``{}``."""
        for record in self.fetch([str(profile_id)]):
            if record.profile_id == str(profile_id) and record.platform == str(platform):
                return dict(record.values)
        return {}

    def put(self, profile_id: str, platform: str, values: dict[str, str]) -> CredentialRecord:
        """Replace one profile/platform's stored values."""
        cleaned: dict[str, str] = {}
        for key, value in dict(values).items():
            name = str(key or "")
            text = str(value or "")
            if not name:
                continue
            if not text or len(text.encode("utf-8")) > _MAX_VALUE_BYTES:
                raise ChannelCredentialError("invalid_value")
            cleaned[name] = text
        if not cleaned:
            raise ChannelCredentialError("invalid_value")
        body = self._request(
            "PUT",
            _PATH,
            {"profile_id": str(profile_id), "platform": str(platform), "values": cleaned},
        )
        try:
            return _record({**body, "profile_id": profile_id, "platform": platform})
        except (ValueError, TypeError, AttributeError) as error:
            raise ChannelCredentialError("invalid_response") from error

    def delete(self, profile_id: str, platform: str | None = None) -> int:
        """Delete one profile's platform credentials (or every platform)."""
        payload: dict = {"profile_id": str(profile_id)}
        if platform is not None:
            payload["platform"] = str(platform)
        body = self._request("DELETE", _PATH, payload)
        deleted = body.get("deleted")
        return deleted if isinstance(deleted, int) and not isinstance(deleted, bool) else 0


# -- process-local map ----------------------------------------------------


def profile_name(profile: Path | str | None) -> str:
    """Return the stable profile id for a profile directory."""
    if profile is None:
        return ""
    return Path(profile).name


def remember(
    profile_id: object,
    platform: object,
    values: dict[str, str],
    *,
    merge: bool = True,
) -> None:
    """Keep fetched or just-written values in this process only."""
    profile = str(profile_id or "").strip()
    name = str(platform or "").strip()
    if not profile or not name:
        return
    clean = {str(key): str(value) for key, value in dict(values or {}).items() if value}
    if not clean:
        return
    with _LOCK:
        platforms = _VALUES.setdefault(profile, {})
        current = platforms.get(name) if merge else None
        platforms[name] = {**(current or {}), **clean}
    _invalidate_redaction()


def forget(profile_id: object, platform: object | None = None) -> None:
    """Drop one platform's values, or every value of one profile."""
    profile = str(profile_id or "").strip()
    if not profile:
        return
    with _LOCK:
        if platform is None:
            _VALUES.pop(profile, None)
        else:
            platforms = _VALUES.get(profile)
            if platforms is not None:
                platforms.pop(str(platform), None)
                if not platforms:
                    _VALUES.pop(profile, None)
    _invalidate_redaction()


def replace_all(records: list[CredentialRecord]) -> None:
    """Replace the whole map with one authoritative Control snapshot."""
    fresh: dict[str, dict[str, dict[str, str]]] = {}
    for record in records:
        if not record.values:
            continue
        fresh.setdefault(record.profile_id, {})[record.platform] = dict(record.values)
    with _LOCK:
        _VALUES.clear()
        _VALUES.update(fresh)
    _invalidate_redaction()


def values_for_profile(profile_id: object) -> dict[str, str]:
    """Return one profile's flattened in-memory values."""
    profile = str(profile_id or "").strip()
    if not profile:
        return {}
    with _LOCK:
        platforms = _VALUES.get(profile) or {}
        return {
            str(key): str(value)
            for values in platforms.values()
            for key, value in values.items()
        }


def values_for_path(profile: Path | str | None) -> dict[str, str]:
    return values_for_profile(profile_name(profile))


def value(profile_id: object, env_name: object) -> str:
    profile = str(profile_id or "").strip()
    key = str(env_name or "").strip()
    if not profile or not key:
        return ""
    with _LOCK:
        platforms = _VALUES.get(profile) or {}
        for values in platforms.values():
            found = str(values.get(key) or "")
            if found:
                return found
    return ""


def masked_for_profile(profile_id: object) -> dict[str, str]:
    """Return ``env -> last four`` for one profile without exposing values."""
    return {key: mask_secret(value) or "" for key, value in values_for_profile(profile_id).items()}


def all_values() -> tuple[str, ...]:
    """Every in-memory value, longest first, for log/transcript redaction."""
    with _LOCK:
        values = {
            str(value)
            for platforms in _VALUES.values()
            for platform_values in platforms.values()
            for value in platform_values.values()
            if value
        }
    return tuple(sorted(values, key=len, reverse=True))


def _invalidate_redaction() -> None:
    try:
        from . import credential_guard

        credential_guard.invalidate_value_cache()
    except Exception:
        pass


def reset_for_tests() -> None:
    global _STATUS_CACHE
    with _LOCK:
        _VALUES.clear()
        _STATUS_CACHE = None
    _invalidate_redaction()


# -- startup sync and one-time migration ---------------------------------


def _profile_directories() -> list[Path]:
    from .credential_guard import profile_directories

    return profile_directories()


def _platform_for_env(env_name: str) -> str | None:
    from .channel_platforms import PLATFORMS

    for platform in PLATFORMS.values():
        if any(item.env == env_name for item in platform.credentials):
            return platform.id
    return None


def _atomic_env_write(path: Path, text: str) -> None:
    """Write one profile ``.env`` with temp-file, fsync, and rename semantics."""
    directory = path.parent
    descriptor, temporary = tempfile.mkstemp(dir=directory, prefix=".env.", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        try:
            directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        except OSError:
            return
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def migrate_env_credentials(
    client: ChannelCredentialClient,
    profiles: list[Path] | None = None,
) -> int:
    """Move profile ``.env`` channel credentials to Control once.

    Only lines whose env name Control accepts are removed; every other line is
    preserved. A failed PUT leaves that profile's ``.env`` untouched.
    """
    from .credential_guard import channel_credential_envs

    names = channel_credential_envs()
    migrated = 0
    for profile in profiles if profiles is not None else _profile_directories():
        path = Path(profile) / ".env"
        if path.is_symlink() or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        grouped: dict[str, dict[str, str]] = {}
        keep: list[str] = []
        for line in text.splitlines():
            match = _ENV_LINE.match(line)
            key = match.group(1) if match else ""
            if not key or key not in names or not storable_env(key):
                keep.append(line)
                continue
            platform = _platform_for_env(key)
            value = match.group(2).strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
                value = value[1:-1]
            if platform is None or not value:
                keep.append(line)
                continue
            grouped.setdefault(platform, {})[key] = value
        if not grouped:
            continue
        try:
            for platform, values in grouped.items():
                client.put(profile_name(profile), platform, values)
        except ChannelCredentialError as error:
            _failure(error.reason)
            continue
        payload = "\n".join(keep)
        if payload:
            payload += "\n"
        try:
            _atomic_env_write(path, payload)
        except OSError:
            _failure("env_write_failed")
            continue
        for platform, values in grouped.items():
            remember(profile_name(profile), platform, values)
        migrated += sum(len(values) for values in grouped.values())
    if migrated:
        _LOGGER.info(
            "Migrated channel credentials to Control",
            extra={"event": "channel_credentials_migrated", "credentials": migrated},
        )
    return migrated


def root_profile_id(environ: dict[str, str] | None = None) -> str:
    """Return the root/default profile id Hermes uses for this workspace."""
    env = os.environ if environ is None else environ
    configured = str(env.get("HERMES_ROOT_PROFILE") or env.get("HERMES_HOME") or "").strip()
    if configured:
        return Path(configured).name
    return (Path.home() / ".hermes").name


def apply_root_environment(profile_id: str | None = None) -> int:
    """Expose the root profile's Control values to Hermes' root config loader.

    Only the gateway process does this. Hermes reads root-profile platform
    tokens through ``os.environ`` when no profile secret scope is installed;
    non-root profiles continue to use the per-profile secret-scope overlay.
    """
    from .credential_guard import channel_credential_envs

    names = channel_credential_envs()
    profile = str(profile_id or "").strip() or root_profile_id()
    applied = 0
    for key, value in values_for_profile(profile).items():
        if key not in names or not value:
            continue
        os.environ[key] = value
        applied += 1
    if applied:
        _invalidate_redaction()
    return applied


def sync_channel_credentials(*, migrate: bool = False) -> dict[str, int | bool | str]:
    """Refresh the in-memory map (and optionally migrate the profile ``.env``)."""
    client = ChannelCredentialClient()
    if not client.configured():
        return {
            "configured": False,
            "status": "unconfigured",
            "records": 0,
            "credentials": 0,
        }
    status = client.status(refresh=True)
    if status != "available":
        return {
            "configured": True,
            "available": False,
            "status": status,
            "records": 0,
            "credentials": 0,
        }
    migrated = migrate_env_credentials(client) if migrate else 0
    try:
        records = client.fetch()
    except ChannelCredentialError as error:
        _failure(error.reason)
        return {
            "configured": True,
            "available": True,
            "status": "error",
            "records": 0,
            "credentials": migrated,
        }
    replace_all(records)
    credentials = sum(len(record.values) for record in records)
    _LOGGER.info(
        "Channel credentials synced from Control",
        extra={
            "event": "channel_credentials_synced",
            "profiles": len({record.profile_id for record in records}),
            "credentials": credentials,
        },
    )
    return {
        "configured": True,
        "available": True,
        "status": "available",
        "records": len(records),
        "credentials": credentials + migrated,
    }
