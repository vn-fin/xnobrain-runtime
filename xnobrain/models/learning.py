"""Request contracts for agent learning."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class LearningSubsystem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool | None = None
    policy: Literal["automatic", "require_approval"] | None = None


class LearningModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    strategy: Literal["inherit", "explicit"] | None = None
    model_id: str | None = Field(default=None, max_length=256)


class LearningCadence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    strategy: Literal["native", "custom"] | None = None
    memory_user_turn_interval: int | None = Field(default=None, ge=1, le=10000)
    skills_model_iteration_interval: int | None = Field(default=None, ge=1, le=10000)


class LearningLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_review_iterations: int | None = Field(default=None, ge=1, le=16)
    max_tokens_per_review: int | None = Field(default=None, ge=1, le=100000)
    max_tokens_per_day: int | None = Field(default=None, ge=1, le=200000)
    max_cost_usd_per_day: float | None = Field(default=None, gt=0)


class LearningSettingsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)
    idempotency_key: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    enabled: bool | None = None
    memory: LearningSubsystem | None = None
    skills: LearningSubsystem | None = None
    model: LearningModel | None = None
    cadence: LearningCadence | None = None
    limits: LearningLimits | None = None
    retention_days: int | None = Field(default=None, ge=1, le=365)


_KEY = {"min_length": 1, "max_length": 128, "pattern": r"^[A-Za-z0-9._:-]+$"}
_DIGEST = {"pattern": r"^sha256:[0-9a-f]{64}$"}


class LearningApprove(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)
    candidate_digest: str = Field(**_DIGEST)
    checks_digest: str = Field(**_DIGEST)
    baseline_manifest_digest: str = Field(**_DIGEST)
    idempotency_key: str = Field(**_KEY)


class LearningReject(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)
    candidate_digest: str = Field(**_DIGEST)
    idempotency_key: str = Field(**_KEY)
    reason: str | None = Field(default=None, max_length=2000)


class LearningUndo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)
    expected_applied_manifest_digest: str = Field(**_DIGEST)
    idempotency_key: str = Field(**_KEY)
