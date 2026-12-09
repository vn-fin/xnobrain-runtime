"""Channel bot dashboard contracts (one organization channel per agent)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

ChannelBotChannel = Literal["telegram", "zalo_bot"]
ChannelBotStatus = Literal["draft", "active", "paused"]
ChannelBotLanguage = Literal["auto", "vi", "en"]
ChannelBotRefusal = Literal["refuse", "forward", "silent"]


def _bounded_list(value: Any, *, limit: int, item_length: int = 200) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise ValueError("must be a list of strings")
    result: list[str] = []
    for entry in value:
        text = " ".join(str(entry or "").split())
        if not text:
            continue
        if len(text) > item_length:
            raise ValueError("list entry is too long")
        if text not in result:
            result.append(text)
    if len(result) > limit:
        raise ValueError("too many entries")
    return result


class ChannelBotCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    channel: ChannelBotChannel

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        text = " ".join(str(value or "").split())
        if not text:
            raise ValueError("name is required")
        return text


class ChannelBotConfigPatch(BaseModel):
    """Partial channel bot config; omitted fields keep their stored value."""

    model_config = ConfigDict(extra="forbid")

    prompt: str | None = Field(default=None, max_length=8000)
    tone: str | None = Field(default=None, max_length=200)
    language: ChannelBotLanguage | None = None
    rules: list[str] | None = None
    scope: list[str] | None = None
    block: list[str] | None = None
    refusal_action: ChannelBotRefusal | None = None
    forward_to: str | None = Field(default=None, max_length=200)
    refusal_text: str | None = Field(default=None, max_length=1000)
    skills: list[str] | None = None
    tools: list[str] | None = None
    workflow_ids: list[str] | None = None
    approval_workflow_ids: list[str] | None = None
    daily_limit: int | None = Field(default=None, ge=0, le=1000)

    @field_validator(
        "rules",
        "scope",
        "block",
        "skills",
        "tools",
        "workflow_ids",
        "approval_workflow_ids",
    )
    @classmethod
    def _lists(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return _bounded_list(value, limit=100)

    @field_validator("prompt", "tone", "forward_to", "refusal_text")
    @classmethod
    def _text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return str(value).strip()


class ChannelBotPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=120)
    status: ChannelBotStatus | None = None
    config: ChannelBotConfigPatch | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = " ".join(str(value).split())
        if not text:
            raise ValueError("name is required")
        return text


class ChannelBotCredentialPut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fields: dict[str, str] = Field(min_length=1, max_length=8)

    @field_validator("fields")
    @classmethod
    def _fields(cls, value: dict[str, str]) -> dict[str, str]:
        cleaned: dict[str, str] = {}
        for key, entry in value.items():
            name = str(key or "").strip()
            text = str(entry or "")
            if not name or not text or len(text.encode("utf-8")) > 4096:
                raise ValueError("credential field is invalid")
            cleaned[name] = text
        return cleaned


class ChannelBotGroupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    group_id: str = Field(min_length=1, max_length=64)
