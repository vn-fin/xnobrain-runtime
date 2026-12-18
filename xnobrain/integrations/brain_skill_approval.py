"""Profile-scoped guard for native Brain skill mutations."""

import copy
import hashlib
import json
import re
import threading
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

import yaml

from ..defaults import is_brain_skill

_LOCK = threading.Lock()
# Keyed by conversation ID, the identity every tool call carries as session_id.
_APPROVERS: dict[str, Callable[[str, str, str], bool]] = {}
_ACTIONS = {"create", "patch", "edit", "delete", "write_file", "remove_file"}
_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}", re.IGNORECASE)
PLACEHOLDER_NAME = re.compile(r"placeholder|noop|dummy|probe", re.IGNORECASE)


@contextmanager
def bind_approval(conversation_id, approve):
    with _LOCK:
        _APPROVERS[conversation_id] = approve
    try:
        yield
    finally:
        with _LOCK:
            if _APPROVERS.get(conversation_id) is approve:
                del _APPROVERS[conversation_id]


def invalid_skill_request(payload) -> str:
    """Return why a skill_manage call cannot be a real change, or an empty string.

    A probe such as {"action": "create", "name": "placeholder"} must never become
    an approval card: the user would be asked to approve nothing meaningful.
    """
    action = payload.get("action")
    name = payload.get("name")
    if action not in _ACTIONS:
        return "Unknown skill action"
    if not isinstance(name, str) or not _NAME.fullmatch(name) or PLACEHOLDER_NAME.search(name):
        return "A real skill name is required"
    if action in {"create", "edit"}:
        content = payload.get("content")
        if not isinstance(content, str) or not content.strip().startswith("---"):
            return "Complete SKILL.md content is required"
    elif action == "patch":
        if not payload.get("old_string") or payload.get("new_string") is None:
            return "old_string and new_string are required"
    elif action in {"write_file", "remove_file"}:
        if not payload.get("file_path") or (
            action == "write_file" and payload.get("file_content") is None
        ):
            return "file_path (and file_content) are required"
    return ""


def _frontmatter_and_body(text: str) -> tuple[dict, str]:
    clean = text.lstrip("\ufeff").replace("\r\n", "\n").strip()
    if not clean.startswith("---"):
        return {}, clean
    header, separator, body = clean.removeprefix("---\n").partition("\n---")
    if not separator:
        return {}, clean
    try:
        parsed = yaml.safe_load(header) if header else {}
    except yaml.YAMLError:
        parsed = {}
    return (parsed if isinstance(parsed, dict) else {}), body.lstrip("\n")


def _frontmatter(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return {}
    fields, _ = _frontmatter_and_body(text)
    return fields


def _bounded(text: object, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]


def _preview_fields(payload: dict) -> dict[str, str]:
    action = payload.get("action")
    if action in {"create", "edit"} and isinstance(payload.get("content"), str):
        fields, body = _frontmatter_and_body(payload["content"])
        out: dict[str, str] = {}
        if desc := _bounded(fields.get("description"), 200):
            out["description"] = desc
        if snippet := _bounded(body, 600):
            out["preview"] = snippet
        return out
    if action == "patch":
        out = {}
        if old := _bounded(payload.get("old_string"), 250):
            out["old_preview"] = old
        if new := _bounded(payload.get("new_string"), 250):
            out["new_preview"] = new
        return out
    if action == "write_file" and isinstance(payload.get("file_content"), str):
        if snippet := _bounded(payload["file_content"], 600):
            return {"preview": snippet}
    return {}


def _prevalidate_native(payload: dict, module) -> str:
    """Run Hermes's own skill validators before asking the user to approve.

    Without this check, an invalid request (e.g., a description over the 60-char
    budget) gets approved by the user and then immediately rejected by Hermes,
    forcing a confusing second approval card for the retry.
    """
    action = payload["action"]
    name = payload["name"]
    validate_name = getattr(module, "_validate_name", None)
    if callable(validate_name) and (err := validate_name(name)):
        return str(err)
    if action == "create":
        validate_category = getattr(module, "_validate_category", None)
        if callable(validate_category) and (err := validate_category(payload.get("category"))):
            return str(err)
    if action in {"create", "edit"}:
        content = payload["content"]
        validate_frontmatter = getattr(module, "_validate_frontmatter", None)
        if callable(validate_frontmatter) and (
            err := validate_frontmatter(content, new_skill=(action == "create"))
        ):
            return str(err)
        validate_size = getattr(module, "_validate_content_size", None)
        if callable(validate_size) and (err := validate_size(content)):
            return str(err)
    find_skill = getattr(module, "_find_skill", None)
    if callable(find_skill):
        existing = find_skill(name)
        if action == "create" and existing:
            return f"A skill named '{name}' already exists."
        if action != "create" and not existing:
            return f"Skill '{name}' not found."
    return ""


def _clear_disabled_entry(profile_dir: Path, name: str) -> None:
    """Keep skills.disabled in sync after an approved create or delete."""
    from .extension_policy import update_config as locked_update_config

    if not (profile_dir / "config.yaml").is_file():
        return

    def _mutate(current: dict) -> None:
        skills_cfg = current.get("skills")
        if not isinstance(skills_cfg, dict):
            return
        disabled = skills_cfg.get("disabled")
        if not isinstance(disabled, list):
            return
        next_disabled = [item for item in disabled if str(item).strip() != name]
        if len(next_disabled) != len(disabled):
            skills_cfg["disabled"] = next_disabled

    try:
        locked_update_config(
            profile_dir, _mutate, preserve_mcp=True, normalize_router=False, mode=0o640
        )
    except OSError:
        pass


def _clear_prompt_cache() -> None:
    try:
        from agent.prompt_builder import clear_skills_system_prompt_cache

        clear_skills_system_prompt_cache(clear_snapshot=True)
    except Exception:
        pass


def is_system_skill(name: object, profile_dir: Path | str, category: object = "") -> bool:
    """True for Brain, Runtime and bundled skills, which Brain may never remove or disable."""
    from .default_skills import bundled_skill_ids

    if is_brain_skill(name, category) or name == "runtime-skill":
        return True
    try:
        return str(name) in bundled_skill_ids(Path(profile_dir) / "skills", _frontmatter)
    except OSError:
        return True


def _manage_skill(args, **kwargs):
    from hermes_constants import get_hermes_home
    from tools import skill_manager_tool as skill_manager
    from tools.registry import registry, tool_error

    # Background skill-review threads share session_id with the foreground chat
    # and must never hijack the user's interactive approval prompt.
    try:
        from tools.skill_provenance import is_background_review
    except ImportError:
        is_background_review = None
    if callable(is_background_review) and is_background_review():
        return tool_error(
            "Background skill writes are disabled; user approval is required.", success=False
        )

    session = str(kwargs.get("session_id") or kwargs.get("task_id") or "")
    with _LOCK:
        approve = _APPROVERS.get(session)
    native = registry.snapshot_registration("skill_manage")
    if not approve or not native:
        return tool_error("Skill write approval unavailable", success=False)

    # Freeze the exact inputs before waiting for the decision. Show only bounded
    # previews of the proposed change in the approval event.
    payload = copy.deepcopy(args)
    if reason := invalid_skill_request(payload):
        return tool_error(reason, success=False)
    if is_brain_skill(payload.get("name"), payload.get("category")) or payload.get("name") == (
        "runtime-skill"
    ):
        return tool_error("Protected skill", success=False)
    profile_dir = Path(get_hermes_home())
    if payload["action"] == "delete" and is_system_skill(payload["name"], profile_dir):
        return tool_error("Protected skill", success=False)
    if reason := _prevalidate_native(payload, skill_manager):
        return tool_error(reason, success=False)

    target = {
        key: payload[key]
        for key in ("action", "name", "category", "file_path", "absorbed_into")
        if key in payload
    }
    target.update(_preview_fields(payload))
    material = json.dumps(payload, sort_keys=True).encode()
    target["revision"] = hashlib.sha256(material).hexdigest()[:16]
    if not approve(
        json.dumps(target, ensure_ascii=False), "Skill write requires approval", "skills"
    ):
        return tool_error("Skill write was not approved", success=False)

    # The engine normally stages writes when the profile setting is enabled.
    # Use its context-local replay flag only for this already approved call.
    token = skill_manager._skill_gate_bypass.set(True)
    try:
        raw_result = native.handler(payload, **kwargs)
    finally:
        skill_manager._skill_gate_bypass.reset(token)

    try:
        parsed = json.loads(raw_result) if isinstance(raw_result, str) else {}
    except ValueError:
        parsed = {}
    if isinstance(parsed, dict) and parsed.get("success") is True:
        if payload["action"] in {"create", "delete"}:
            _clear_disabled_entry(profile_dir, payload["name"])
        _clear_prompt_cache()
    return raw_result


def install_guard(profile_dir):
    from hermes_constants import hermes_home_key
    from tools.registry import registry
    from tools.skill_manager_tool import SKILL_MANAGE_SCHEMA

    from .brain_tool_guard import install as install_tool_guard

    scope = hermes_home_key(profile_dir)
    with _LOCK:
        current = registry.snapshot_registration("skill_manage", scope=scope)
        if not (current and current.handler is _manage_skill):
            registry.register(
                name="skill_manage",
                toolset="skills",
                schema=SKILL_MANAGE_SCHEMA,
                handler=_manage_skill,
                scope=scope,
                override=True,
            )
            if registry.get_entry("skill_manage", scope=scope).handler is not _manage_skill:
                raise RuntimeError("Cannot enforce Brain skill approval")
        install_tool_guard(profile_dir)
