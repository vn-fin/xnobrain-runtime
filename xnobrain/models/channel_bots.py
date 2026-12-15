"""Channel bot dashboard contracts (v2 shape; one organization channel per agent)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..repositories.channels import MAX_GROUP_DAILY_LIMIT

ChannelBotStatus = Literal["draft", "active", "paused"]
_MAX_CONTEXT_ITEMS = 50


def _model_value(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("model must be a string")
    cleaned = value.strip()
    if not cleaned:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("model contains invalid control characters")
    return cleaned


def _bounded_list(value: Any, *, limit: int = 100, item_length: int = 200) -> list[str]:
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


class ChannelBotFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: list[str] = Field(default_factory=list)
    block: list[str] = Field(default_factory=list)
    action: str = Field(default="", max_length=200)
    forward_to: str = Field(default="", max_length=200)
    refuse: str = Field(default="", max_length=1000)

    @field_validator("scope", "block")
    @classmethod
    def _lists(cls, value: list[str]) -> list[str]:
        return _bounded_list(value, limit=100)

    @field_validator("action", "forward_to", "refuse")
    @classmethod
    def _text(cls, value: str) -> str:
        return str(value or "").strip()


class ChannelBotContextItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="", max_length=200)
    note: str = Field(default="", max_length=1000)

    @field_validator("name", "note")
    @classmethod
    def _text(cls, value: str) -> str:
        return " ".join(str(value or "").split())


class ChannelBotContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    members: list[ChannelBotContextItem] = Field(default_factory=list)
    products: list[ChannelBotContextItem] = Field(default_factory=list)
    files: list[ChannelBotContextItem] = Field(default_factory=list)

    @field_validator("members", "products", "files")
    @classmethod
    def _items(cls, value: list[ChannelBotContextItem]):
        if len(value) > _MAX_CONTEXT_ITEMS:
            raise ValueError("too many context items")
        return value


class ChannelBotCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    channel: str = Field(min_length=1, max_length=32)
    team_id: str = Field(default="", max_length=200)
    prompt: str = Field(default="", max_length=8000)
    tone: str = Field(default="Thân thiện, chuyên nghiệp", max_length=200)
    language: str = Field(default="Tiếng Việt", max_length=40)
    rules: list[str] = Field(default_factory=list)
    filters: ChannelBotFilters = Field(default_factory=ChannelBotFilters)
    workflow_ids: list[str] = Field(default_factory=list)
    approval_workflow_ids: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)
    context: ChannelBotContext = Field(default_factory=ChannelBotContext)
    daily_limit: int | None = Field(default=None, ge=1, le=MAX_GROUP_DAILY_LIMIT)
    model: str | None = Field(default=None, max_length=256)

    @field_validator("model", mode="before")
    @classmethod
    def _model(cls, value: Any) -> str | None:
        return _model_value(value)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        text = " ".join(str(value or "").split())
        if not text:
            raise ValueError("name is required")
        return text

    @field_validator("rules", "workflow_ids", "approval_workflow_ids", "skills", "tools")
    @classmethod
    def _lists(cls, value: list[str]) -> list[str]:
        return _bounded_list(value, limit=100)

    @field_validator("prompt", "tone", "language", "team_id")
    @classmethod
    def _text(cls, value: str) -> str:
        return str(value or "").strip()


class ChannelBotPatch(BaseModel):
    """Any subset of the create body plus a lifecycle status."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=120)
    channel: str | None = Field(default=None, max_length=32)
    team_id: str | None = Field(default=None, max_length=200)
    status: ChannelBotStatus | None = None
    prompt: str | None = Field(default=None, max_length=8000)
    tone: str | None = Field(default=None, max_length=200)
    language: str | None = Field(default=None, max_length=40)
    rules: list[str] | None = None
    filters: ChannelBotFilters | None = None
    workflow_ids: list[str] | None = None
    approval_workflow_ids: list[str] | None = None
    skills: list[str] | None = None
    tools: list[str] | None = None
    context: ChannelBotContext | None = None
    daily_limit: int | None = Field(default=None, ge=1, le=MAX_GROUP_DAILY_LIMIT)
    model: str | None = Field(default=None, max_length=256)

    @field_validator("model", mode="before")
    @classmethod
    def _model(cls, value: Any) -> str | None:
        return _model_value(value)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = " ".join(str(value).split())
        if not text:
            raise ValueError("name is required")
        return text

    @field_validator("rules", "workflow_ids", "approval_workflow_ids", "skills", "tools")
    @classmethod
    def _lists(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return _bounded_list(value, limit=100)

    @field_validator("prompt", "tone", "language", "team_id")
    @classmethod
    def _text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return str(value).strip()


class ChannelBotCredentialPut(BaseModel):
    """One token for most channels; Slack needs both a bot and an app token."""

    model_config = ConfigDict(extra="forbid")

    # ``key`` is the original dashboard field for a single bot token.
    key: str | None = Field(default=None, max_length=4096)
    bot_token: str | None = Field(default=None, max_length=4096)
    app_token: str | None = Field(default=None, max_length=4096)

    @field_validator("key", "bot_token", "app_token")
    @classmethod
    def _text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = str(value or "").strip()
        return text or None

    @model_validator(mode="after")
    def _present(self):
        if not (self.key or self.bot_token or self.app_token):
            raise ValueError("a credential is required")
        return self


class ChannelBotChat(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=4000)

    @field_validator("content")
    @classmethod
    def _content(cls, value: str) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("content is required")
        return text
