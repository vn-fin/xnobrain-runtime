"""Model routing, token reservation and usage receipts for one learning review.

A review reuses the foreground transport exactly: the Agent's configured model, the
workspace Router key and the same `X-GoRouter-*` attribution headers (the review id is
the run, the source run is its parent). Tokens are reserved against the daily and
per-review caps before any call; a durable receipt under the learning namespace (never
the parent conversation DB) is settled on success, failure and cancel.
"""

from __future__ import annotations

import json
import math
import threading
import uuid
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from ..feature_flags import FEATURE_AUTO_SELF_LEARNING
from ..feature_flags import enabled as feature_enabled
from .base import ServiceError, iso
from .learning_reviews import LEASE_SECONDS

MAX_OUTPUT_TOKENS = 4096  # our own per-call output cap, passed to the engine as max_tokens
CACHE_READ_WEIGHT = 0.1  # cache reads bill at about a tenth of input; never free
PROMPT_OVERHEAD_TOKENS = 4000  # system prompt, tool schemas and the review instruction
_USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
    "api_calls",
)


@dataclass
class ReviewRequest:
    """Everything the engine call needs; `usage` is filled in place so a partial run counts."""

    review_id: str
    agent_id: str
    model: str
    messages: list
    max_iterations: int
    max_tokens: int
    usage: dict = field(default_factory=dict)
    trigger: str = "memory"
    notes: dict = field(default_factory=dict)  # untrusted per-subsystem plain-language lines
    reviewed: dict = field(default_factory=dict)
    grounded: set = field(default_factory=set)


def _unavailable(message="budget enforcement unavailable"):
    return ServiceError(message, status=503, code="budget_enforcement_unavailable")


class LearningReviewRunner:
    """`LearningService.review_runner`: callable(review) executed inside the staging scope."""

    def __init__(
        self,
        learning,
        *,
        executor: Callable[[ReviewRequest], None] | None = None,
        bounds: Callable[[str], Any] | None = None,
        messages_of: Callable[[dict], list] | None = None,
        heartbeat_seconds: float = LEASE_SECONDS / 3,
    ):
        self.learning = learning
        self.executor = executor
        self.bounds = bounds
        self.messages_of = messages_of
        self.heartbeat_seconds = heartbeat_seconds

    # -- model and transport ---------------------------------------------
    def _model(self, agent_id, settings):
        model_settings = settings.get("model") or {}
        if model_settings.get("strategy") != "inherit" or model_settings.get("model_id"):
            raise ServiceError(
                "model authorization unavailable",
                status=503,
                code="learning_capability_unavailable",
            )
        config = self.learning.platform.agents.describe_agent(agent_id, include_memory=False)
        model = str((config.get("config") or {}).get("model") or "").strip()
        from ..integrations.llm_router_support import LLM_ROUTER_DEFAULT_MODEL, route_llm_model

        # A smart-route (blend) name needs per-step routing; V1 reviews need one concrete model.
        if not model or (model != LLM_ROUTER_DEFAULT_MODEL and "/" not in model):
            raise ServiceError(
                "review model unavailable", status=503, code="learning_capability_unavailable"
            )
        return route_llm_model(model)

    def _context_bounds(self, model):
        try:
            found = self.bounds(model) if self.bounds else None
            context = int((found or {}).get("context_tokens") or 0)
        except (TypeError, ValueError):
            context = 0
        if context <= 0:
            raise _unavailable("model token bounds unavailable")
        return context

    def _accounting(self, review, scope):
        """Same payer and headers as a foreground run; no payer fallback when unavailable."""
        from ..integrations.accounting_context import (
            accounting_binding,
            accounting_enabled,
            inference_accounting,
        )
        from ..integrations.router_accounting import AccountingUnavailable

        try:
            if not accounting_enabled():
                return nullcontext()
            conversation = str(review.get("source_session_id") or "")
            context = scope["context_id"]
            organization = context.split(":", 1)[1] if context.startswith("organization:") else ""
            binding = accounting_binding(
                review["agent_id"], organization or "personal", conversation
            )
            return inference_accounting(
                binding, conversation, review["id"], str(review.get("source_run_id") or "")
            )
        except AccountingUnavailable as error:
            raise _unavailable("payer accounting unavailable") from error

    # -- reservation and receipts ----------------------------------------
    def _reserve(self, root, review, scope, model, limits, context, messages):
        if limits.get("max_cost_usd_per_day") is not None:
            raise _unavailable("cost enforcement unavailable")  # unknown price is not zero
        chars = len(json.dumps(messages, ensure_ascii=False, default=str))
        per_call = -(-chars // 3) + PROMPT_OVERHEAD_TOKENS + MAX_OUTPUT_TOKENS
        if per_call > context:
            raise _unavailable("review does not fit the model context")
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        repository = self.learning.platform.repository
        with repository._lock:
            remaining = limits["max_tokens_per_day"] - self.learning.store.day_tokens(root, day)
            reserved = min(limits["max_tokens_per_review"], remaining)
            iterations = min(limits["max_review_iterations"], 16, reserved // per_call)
            if iterations < 1:
                raise ServiceError(
                    "token budget exhausted", status=429, code="learning_budget_exhausted"
                )
            receipt = {
                "id": "ur_" + uuid.uuid4().hex,
                "schema_version": 1,
                "review_id": review["id"],
                "agent_id": review["agent_id"],
                "context_id": scope["context_id"],
                "task": "background_review",
                "day": day,
                "model": model,
                "state": "reserved",
                "reserved_tokens": reserved,
                "counted_tokens": reserved,  # a live reservation counts in full
                "usage": {},
                "cost_usd": None,
                "measurement": "unknown",
                "reconciliation": "pending",
                "created_at": iso(),
            }
            self.learning.store.write(
                self.learning.store.usage_path(root, day, receipt["id"]), receipt
            )
        return receipt, iterations

    def _settle(self, root, receipt, request, state):
        """Replace the reservation with observed usage; idempotent and never raises."""
        usage = {key: int(request.usage.get(key) or 0) for key in _USAGE_KEYS}
        # Hermes counts non-cached input separately; reasoning tokens are part of output.
        observed = (
            usage["input_tokens"]
            + math.ceil(usage["cache_read_tokens"] * CACHE_READ_WEIGHT)
            + usage["cache_write_tokens"]
            + usage["output_tokens"]
        )
        started = bool(request.usage.get("started"))
        if not started:
            state, counted, measurement = "released", 0, "observed"
        elif observed:
            counted, measurement = observed, "observed"
        else:  # a call may have been billed without a report: keep the reservation
            counted, measurement = receipt["reserved_tokens"], "estimated"
        path = self.learning.store.usage_path(root, receipt["day"], receipt["id"])
        try:
            with self.learning.platform.repository._lock:
                current = self.learning.store.read(path) or receipt
                if current["state"] != "reserved":
                    return
                current.update(
                    state=state,
                    usage=usage,
                    counted_tokens=counted,
                    weights={"cache_read_tokens": CACHE_READ_WEIGHT},
                    measurement=measurement,
                    settled_at=iso(),
                )
                self.learning.store.write(path, current)
        except Exception:  # noqa: BLE001 - settling must not mask the review outcome
            pass  # the reservation stays on disk and keeps counting in full

    # -- the call ----------------------------------------------------------
    def _beat(self, agent_id, scope, review, stop, lost):
        while not stop.wait(self.heartbeat_seconds):
            try:
                self.learning.reviews.heartbeat(agent_id, scope, review)
            except Exception:  # noqa: BLE001 - fenced or storage failure: the call is orphaned
                lost.set()
                return

    def __call__(self, review):
        scope = review["scope"]
        agent_id = review["agent_id"]
        learning = self.learning
        if not feature_enabled(FEATURE_AUTO_SELF_LEARNING) or self.executor is None:
            raise ServiceError(
                "review model unavailable", status=503, code="review_runner_unavailable"
            )
        root = learning.store.scope_root(agent_id, scope, create=False)
        settings = learning.store.read(root / "settings.json", {})
        if not settings.get("enabled"):
            raise ServiceError("learning disabled", status=409, code="policy_changed")
        model = self._model(agent_id, settings)
        context = self._context_bounds(model)
        messages = self.messages_of(review) if self.messages_of else []
        accounting = self._accounting(review, scope)
        receipt, iterations = self._reserve(
            root, review, scope, model, settings["limits"], context, messages
        )
        session_id = str(review.get("source_session_id") or "")
        reviewed = {
            subsystem: learning.reviews.source_watermark(root, session_id, subsystem)
            for subsystem in ("memory", "skills")
        }
        request = ReviewRequest(
            review["id"],
            agent_id,
            model,
            messages,
            iterations,
            MAX_OUTPUT_TOKENS,
            trigger=review.get("trigger", "memory"),
            reviewed=reviewed,
        )
        stop, lost = threading.Event(), threading.Event()
        beat = threading.Thread(
            target=self._beat, args=(agent_id, scope, review, stop, lost), daemon=True
        )
        state = "cancelled"  # anything but a clean return, including BaseException
        try:
            learning.reviews.require_fence(agent_id, scope, review)
            beat.start()
            request.usage["started"] = True
            with accounting:
                self.executor(request)
            review["notes"] = request.notes
            review["grounded"] = request.grounded
            state = "settled"
        except Exception:
            state = "failed"
            raise
        finally:
            stop.set()
            self._settle(root, receipt, request, state)
        if lost.is_set():
            raise ServiceError("review was fenced", status=409, code="review_fenced")
        learning.reviews.require_fence(agent_id, scope, review)
