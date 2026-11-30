"""Agent learning policy and private settings."""

from __future__ import annotations

import base64
import json
import os
import shutil
import uuid
from copy import deepcopy
from datetime import timedelta
from typing import Any

from ..feature_flags import FEATURE_AUTO_SELF_LEARNING
from ..feature_flags import enabled as feature_enabled
from ..integrations.organization_funding import owns_organization_context
from ..repositories.base import StoreError
from ..repositories.learning import LearningRepository, digest
from .base import ServiceError, iso, utc_now
from .learning_commits import LearningCommits
from .learning_history import LearningHistory, parse_time
from .learning_proposals import LearningProposals
from .learning_reviews import LearningReviews
from .portability import PortabilityService

_DEFAULTS = {
    "schema_version": 1,
    "revision": 1,
    "enabled": False,
    "memory": {"enabled": True, "policy": "automatic"},
    "skills": {"enabled": True, "policy": "automatic"},
    "model": {"strategy": "inherit", "model_id": None},
    "cadence": {
        "strategy": "native",
        "memory_user_turn_interval": 10,
        "skills_model_iteration_interval": 10,
    },
    "limits": {
        "max_review_iterations": 16,
        "max_tokens_per_review": 100000,
        "max_tokens_per_day": 200000,
        "max_cost_usd_per_day": None,
    },
    "retention_days": 90,
}


class LearningService:
    def __init__(self, platform: Any):
        self.platform = platform
        self.store = LearningRepository(platform.repository)
        self.reviews = LearningReviews(self)
        self.commits = LearningCommits(self)
        self.history = LearningHistory(self)
        self.proposals = LearningProposals(self)
        self.review_runner = self._default_runner()

    def _default_runner(self):
        from ..integrations.learning import native_review_executor, read_source_messages
        from .learning_runner import LearningReviewRunner

        def executor(request):
            native_review_executor(request, self.platform.repository.profile_path(request.agent_id))

        def messages_of(review):
            record = self.reviews._read(
                self.store.scope_root(review["agent_id"], review["scope"], create=False),
                review["id"],
            )
            profile = self.platform.repository.profile_path(review["agent_id"])
            return read_source_messages(
                profile,
                review["source_session_id"],
                record["source_high_water"],
                expected_digest=record["snapshot_digest"],
            )

        def bounds(model):
            import asyncio

            catalog = asyncio.run(self.platform.agents.llm_router.list_models())
            item = next((i for i in catalog["data"] if i["id"] == model), {})
            if item.get("context_length"):
                return {"context_tokens": item["context_length"]}
            # The Router catalog often omits it; resolve like the foreground compressor does.
            from agent.model_metadata import get_model_context_length

            from ..integrations.conversation_credentials import workspace_router_key
            from ..integrations.llm_router_support import (
                LLM_ROUTER_API_BASE_URL,
                LLM_ROUTER_PROVIDER,
            )

            return {
                "context_tokens": get_model_context_length(
                    model,
                    base_url=LLM_ROUTER_API_BASE_URL,
                    api_key=workspace_router_key(),
                    provider=LLM_ROUTER_PROVIDER,
                )
            }

        return LearningReviewRunner(self, executor=executor, bounds=bounds, messages_of=messages_of)

    def _scope(self, agent_id: str, context_id: str, trusted: Any) -> dict[str, str]:
        subject = str(getattr(trusted, "subject", "") or "").strip()
        if not subject:
            raise ServiceError(
                "verified identity required", status=401, code="trusted_subject_required"
            )
        profile = self.platform.repository.profile_path(agent_id)
        marker = profile / ".community-profile-owner.json"
        if profile.is_symlink() or marker.is_symlink():
            raise ServiceError("agent ownership unavailable", status=403, code="learning_forbidden")
        # Only community-imported Agents carry an owner marker; when present it must match.
        if marker.exists():
            try:
                owner = json.loads(marker.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                owner = None
            if owner != PortabilityService.owner_record(trusted):
                raise ServiceError(
                    "agent ownership unavailable", status=403, code="learning_forbidden"
                )
        ownership = getattr(trusted, "ownership_context", None) or {}
        if context_id == "personal":
            if os.environ.get("RUNTIME_WORKSPACE_OWNER_KIND", "").strip() == "organization" or (
                ownership and ownership.get("owner_kind") != "personal"
            ):
                raise ServiceError(
                    "context authority required", status=403, code="learning_forbidden"
                )
        else:
            organization = str(getattr(trusted, "organization_id", "") or "").strip()
            role = str(getattr(trusted, "organization_role", "") or "").strip()
            if (
                not organization
                or context_id != f"organization:{organization}"
                or not owns_organization_context(organization)
                or role not in {"owner", "admin"}
                or (
                    ownership
                    and (
                        ownership.get("owner_kind") != "organization"
                        or ownership.get("organization_id") != organization
                    )
                )
            ):
                raise ServiceError(
                    "context authority required", status=403, code="learning_forbidden"
                )
        self.platform.agents.describe_agent(agent_id, include_memory=False)
        return {
            "tenant_id": str(getattr(trusted, "tenant_id", "") or ""),
            "workspace_id": digest(str(self.platform.repository.data_dir)),
            "context_id": context_id,
            "subject": subject if context_id == "personal" else "",
        }

    def _capabilities(self, context_id: str | None = None) -> dict:
        from ..integrations.learning import native_seams_installed

        guard, resolvers = native_seams_installed()
        ctx = str(context_id or "")
        org_prefix = "organization:"
        org_ok = not ctx.startswith(org_prefix) or owns_organization_context(ctx[len(org_prefix) :])
        reasons = [
            reason
            for ok, reason in (
                (feature_enabled(FEATURE_AUTO_SELF_LEARNING), "feature_disabled"),
                (guard, "native_review_guard_unavailable"),
                (resolvers, "context_isolation_unavailable"),
                (self.review_runner is not None, "review_runner_unavailable"),
                (org_ok, "organization_workspace_required"),
            )
            if not ok
        ]
        return {
            "available": not reasons,
            "automatic_available": False,
            "context_isolation_available": resolvers,
            "reasons": [*reasons, "automatic_safety_gates_pending"],
        }

    def _present(self, settings: dict, root=None, context_id: str | None = None) -> dict:
        # usage is live, so it is added only to GET; PATCH receipts are replayed verbatim
        now = utc_now()
        reset = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        usage = (
            {
                "usage": {
                    "tokens_used_today": self.store.day_tokens(root, now.strftime("%Y-%m-%d")),
                    "resets_at": iso(reset),
                }
            }
            if root
            else {}
        )
        return {
            **usage,
            "settings": settings,
            "capabilities": {
                **self._capabilities(context_id),
                "settings_revision": settings["revision"],
            },
        }

    def namespace_active(self, agent_id, scope):
        """True only while learning is enabled; a disabled Agent keeps native paths."""
        root = self.store.scope_root(agent_id, scope, create=False)
        if not root.is_dir():
            return False
        with self.platform.repository._lock:
            self._recover_settings(root)
            marker = self.store.read(root / "namespace.json")
            settings = self.store.read(root / "settings.json", {})
            return (
                isinstance(marker, dict)
                and marker.get("schema_version") == 1
                and settings.get("enabled") is True
            )

    @staticmethod
    def context_id_of(context):
        """Canonical learning context: one per Personal or Organization, never per conversation."""
        if context.get("owner_kind") == "personal":
            return "personal"
        return "organization:" + str(context.get("organization_id") or "")

    def scope_verified(self, agent_id, context, trusted):
        try:
            self._scope(agent_id, self.context_id_of(context), trusted)
        except ServiceError:
            return False
        return True

    def knowledge_binding(self, agent_id, context, trusted):
        """Return the context's knowledge binding, or None to keep native paths."""
        from ..integrations.learning import KnowledgeBinding

        if not feature_enabled(FEATURE_AUTO_SELF_LEARNING):
            return None
        try:
            scope = self._scope(agent_id, self.context_id_of(context), trusted)
        except ServiceError:
            return None
        if not self.namespace_active(agent_id, scope):
            return None
        root = self.store.scope_root(agent_id, scope)
        settings = self.store.read(root / "settings.json")
        interval = settings["cadence"]["skills_model_iteration_interval"]
        return KnowledgeBinding(root, interval if settings["skills"]["enabled"] else 0)

    def _recover_settings(self, root):
        journal = self.store.read(root / "settings-journal.json")
        if journal is not None:
            name = journal.get("receipt_name", "")
            if (
                len(name) != 69
                or not name.endswith(".json")
                or any(char not in "0123456789abcdef" for char in name[:-5])
            ):
                raise ServiceError("invalid learning journal", status=409, code="recovery_required")
            if journal["settings"].get("enabled"):
                self.store.write(root / "namespace.json", {"schema_version": 1})
            self.store.write(root / "settings.json", journal["settings"])
            self.store.write(
                root / "settings-receipts" / journal["receipt_name"], journal["receipt"]
            )
            (root / "settings-journal.json").unlink()
            self.platform.repository._sync_dir(root)

    def get_settings(self, agent_id: str, context_id: str, trusted: Any) -> dict:
        scope = self._scope(agent_id, context_id, trusted)
        root = self.store.scope_root(agent_id, scope)
        with self.platform.repository._lock:
            self._recover_settings(root)
            return self._present(
                self.store.read(root / "settings.json", deepcopy(_DEFAULTS)), root, context_id
            )

    def update_settings(self, agent_id: str, context_id: str, body: dict, trusted: Any) -> dict:
        scope = self._scope(agent_id, context_id, trusted)
        root = self.store.scope_root(agent_id, scope)
        fingerprint = digest(body)
        key = digest(body["idempotency_key"]).split(":", 1)[1]
        with self.platform.repository._lock:
            self._recover_settings(root)
            receipt_path = root / "settings-receipts" / f"{key}.json"
            if receipt_path.parent.is_symlink():
                raise ServiceError("invalid learning storage", status=409, code="recovery_required")
            receipt = self.store.read(receipt_path)
            if receipt:
                if receipt["fingerprint"] != fingerprint:
                    raise ServiceError(
                        "idempotency conflict", status=409, code="idempotency_conflict"
                    )
                return receipt["result"]
            current = self.store.read(root / "settings.json", deepcopy(_DEFAULTS))
            if current["revision"] != body["expected_revision"]:
                raise ServiceError("revision conflict", status=409, code="revision_conflict")
            updated = deepcopy(current)
            for name, value in body.items():
                if name in {"expected_revision", "idempotency_key"}:
                    continue
                if value is None or (
                    isinstance(value, dict)
                    and any(
                        item is None
                        for key, item in value.items()
                        if key not in {"model_id", "max_cost_usd_per_day"}
                    )
                ):
                    raise ServiceError(
                        "invalid settings", status=422, code="invalid_learning_settings"
                    )
                if isinstance(value, dict):
                    updated[name].update(value)
                else:
                    updated[name] = value
            if updated["enabled"] and not (
                updated["memory"]["enabled"] or updated["skills"]["enabled"]
            ):
                raise ServiceError(
                    "a subsystem must be enabled", status=422, code="invalid_learning_settings"
                )
            if (
                updated["enabled"]
                and not self._capabilities()["automatic_available"]
                and any(
                    updated[name]["enabled"] and updated[name]["policy"] == "automatic"
                    for name in ("memory", "skills")
                )
            ):
                raise ServiceError(
                    "automatic is unavailable", status=503, code="learning_capability_unavailable"
                )
            if (
                updated["model"]["strategy"] != "inherit"
                or updated["model"]["model_id"] is not None
            ):
                raise ServiceError(
                    "model authorization unavailable",
                    status=503,
                    code="learning_capability_unavailable",
                )
            if updated["limits"]["max_cost_usd_per_day"] is not None:
                raise ServiceError(
                    "cost enforcement unavailable",
                    status=503,
                    code="budget_enforcement_unavailable",
                )
            if updated["limits"]["max_tokens_per_day"] < updated["limits"]["max_tokens_per_review"]:
                raise ServiceError(
                    "invalid token limits", status=422, code="invalid_learning_settings"
                )
            if updated["cadence"]["strategy"] == "native" and (
                updated["cadence"]["memory_user_turn_interval"] != 10
                or updated["cadence"]["skills_model_iteration_interval"] != 10
            ):
                raise ServiceError(
                    "invalid native cadence", status=422, code="invalid_learning_settings"
                )
            updated["revision"] += 1
            self.store.write(root / "settings-snapshots" / f"{current['revision']}.json", current)
            result = self._present(updated, None, context_id)
            receipt = {"fingerprint": fingerprint, "result": result}
            self.store.write(
                root / "settings-journal.json",
                {
                    "settings": updated,
                    "receipt_name": receipt_path.name,
                    "receipt": receipt,
                },
            )
            self._recover_settings(root)
            if not updated["enabled"]:
                self.reviews.cancel_root(root, "learning_disabled")
            return result

    def _record(self, root, kind, identifier):
        prefix = {"reviews": "lr_", "proposals": "lp_"}[kind]
        self.platform.repository._id(identifier, "learning id")
        if not identifier.startswith(prefix):
            raise ServiceError("learning record not found", status=404, code="learning_not_found")
        directory = root / kind
        path = directory / identifier
        if directory.is_symlink() or path.is_symlink():
            raise ServiceError("learning record not found", status=404, code="learning_not_found")
        record = self.store.read(path / "record.json")
        if not isinstance(record, dict):
            raise ServiceError("learning record not found", status=404, code="learning_not_found")
        return record

    @staticmethod
    def _public_record(record):
        fields = {
            "id",
            "schema_version",
            "revision",
            "agent_id",
            "context_id",
            "review_id",
            "source_session_id",
            "source_run_id",
            "source_message_ids",
            "trigger",
            "status",
            "created_at",
            "updated_at",
            "completed_at",
            "subsystem",
            "proposal_ids",
            "usage",
            "reason_code",
            "candidate_digest",
            "baseline_manifest_digest",
            "checks_digest",
            "checks",
            "risk",
            "rationale",
            "decision",
            "outcome",
            "action",
            "proposal_id",
            "auto_apply_eligible",
            "applied_manifest_digest",
            "applied_at",
            "undone_at",
            "undo_available",
            "undo_expires_at",
            "manifest_summary",
            "settings_revision",
            "summary",
            "summary_kind",
            "description",
        }
        public = {key: value for key, value in record.items() if key in fields}
        expires = parse_time(public.get("undo_expires_at"))
        if public.get("undo_available") and expires and expires <= utc_now():
            public["undo_available"] = False
        return public

    def list_records(self, agent_id, context_id, kind, query, trusted):
        scope = self._scope(agent_id, context_id, trusted)
        root = self.store.scope_root(agent_id, scope)
        self.history.sweep(agent_id, root)
        try:
            limit = int(query.get("limit", 20))
        except (TypeError, ValueError) as error:
            raise ServiceError(
                "invalid limit", status=422, code="invalid_learning_settings"
            ) from error
        if not 1 <= limit <= 100:
            raise ServiceError("invalid limit", status=422, code="invalid_learning_settings")
        start, end = (
            parse_time(query.get(name)) if query.get(name) else None for name in ("from", "to")
        )
        if any(query.get(n) and not t for n, t in (("from", start), ("to", end))) or (
            start and end and not timedelta(0) <= end - start <= timedelta(days=366)
        ):
            raise ServiceError("invalid time filter", status=422, code="invalid_learning_settings")
        directory = root / kind
        if directory.is_symlink():
            raise ServiceError("invalid learning storage", status=409, code="recovery_required")
        with self.platform.repository._lock:
            if kind == "history":
                records = self.history.events(root)
            else:
                records = []
                for child in directory.iterdir() if directory.is_dir() else ():
                    record = None if child.is_symlink() else self.store.read(child / "record.json")
                    if isinstance(record, dict):
                        records.append(self._public_record(record))
        records = [
            record
            for record in records
            if all(
                not query.get(key)
                or record.get(key) == query.get(key)
                # history events record no_op as the action; outcome is the record status
                or (key == "outcome" and kind == "history" and record.get("action") == query[key])
                for key in ("status", "subsystem", "outcome")
            )
            and (not start or (parse_time(record.get("created_at")) or start) >= start)
            and (not end or (parse_time(record.get("created_at")) or end) <= end)
        ]
        order = lambda value: (value.get("created_at", ""), value.get("id", ""))  # noqa: E731
        records.sort(key=order, reverse=True)
        binding = digest([context_id, kind]).split(":", 1)[1][:16]
        if query.get("cursor"):
            try:
                after = json.loads(base64.urlsafe_b64decode(query["cursor"] + "=="))
                if after[2] != binding:
                    raise ValueError
                after = (after[0], after[1])
            except (ValueError, IndexError, TypeError) as error:
                raise ServiceError(
                    "invalid cursor", status=422, code="invalid_learning_settings"
                ) from error
            records = [record for record in records if order(record) < after]
        items = records[:limit]
        if kind == "history":
            with self.platform.repository._lock:
                for item in items:
                    self._attach_summary(root, item)
        cursor = None
        if len(records) > limit:
            raw = json.dumps([*order(items[-1]), binding]).encode()
            cursor = base64.urlsafe_b64encode(raw).decode().rstrip("=")
        return {"items": items, "next_cursor": cursor}

    def _attach_summary(self, root, event):
        """Read-time only: history files hold no content, the proposal record owns the summary."""
        proposal_id = event.get("proposal_id")
        if not isinstance(proposal_id, str):
            return
        try:
            record = self._record(root, "proposals", proposal_id)
        except (ServiceError, StoreError):
            return
        summary, kind = record.get("summary"), record.get("summary_kind")
        if isinstance(summary, str) and summary and isinstance(kind, str):
            event["summary"], event["summary_kind"] = summary, kind
        description = record.get("description")
        if isinstance(description, str) and description:
            event["description"] = description

    def get_record(self, agent_id, context_id, kind, identifier, trusted):
        scope = self._scope(agent_id, context_id, trusted)
        root = self.store.scope_root(agent_id, scope)
        self.history.sweep(agent_id, root)
        with self.platform.repository._lock:
            return self._public_record(self._record(root, kind, identifier))

    # T06 seam: LearningReviewRunner, a callable(review) running Hermes' native background
    # review inside the bound staging scope. Unset means no model call: reviews fail closed.
    review_runner = None

    def run_review(self, agent_id, scope, review):
        """Run one admitted review on a staging copy; publish only durable candidates.

        Live Memory/Skills are read (under the repository lock) and never written here.
        Every failure ends the review as `failed` with a safe reason code.
        """
        from ..integrations.learning import knowledge_scope, snapshot_knowledge

        root = self.store.scope_root(agent_id, scope)
        staging = root / (".proposal-review-" + uuid.uuid4().hex)
        ids, status, reason = [], "completed", None
        try:
            self.reviews.require_fence(agent_id, scope, review)
            self.check_source(agent_id, scope, review)
            if self.review_runner is None:
                raise ServiceError(
                    "review model unavailable", status=503, code="review_runner_unavailable"
                )
            with self.platform.repository._lock:
                live = snapshot_knowledge(root / "knowledge")
                for relative, data in live.items():
                    copy = staging / "knowledge" / relative
                    copy.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    copy.write_bytes(data)
                (staging / "knowledge").mkdir(mode=0o700, parents=True, exist_ok=True)
            run = {**review, "scope": scope}
            with knowledge_scope(staging, review=True):
                self.review_runner(run)
            notes = run.get("notes") if isinstance(run.get("notes"), dict) else {}
            has_grounded = "grounded" in run
            grounded = run.get("grounded") or set()
            after = snapshot_knowledge(staging / "knowledge")
            if set(live) - set(after):
                raise ServiceError("deletion unsupported", status=422, code="unsupported_change")
            # Hermes' memory tool leaves an empty `<file>.lock` beside the file it edits.
            changed = {
                key: value
                for key, value in after.items()
                if live.get(key) != value and not key.endswith(".lock")
            }
            for subsystem, prefix in (("memory", "memories/"), ("skills", "skills/")):
                files = {k: v for k, v in changed.items() if k.startswith(prefix)}
                if not files:
                    continue
                if review["trigger"] not in {subsystem, "both"}:
                    continue
                if has_grounded and subsystem not in grounded:
                    continue
                proposal = self.stage(
                    agent_id,
                    scope,
                    review,
                    {"subsystem": subsystem},
                    files,
                    expected_baseline={ref: live.get(ref) for ref in files},
                    description=notes.get(subsystem),
                )
                ids.append(proposal["id"])
                if proposal["auto_apply_eligible"] and self._capabilities()["automatic_available"]:
                    try:
                        self.commits.apply_automatic(agent_id, scope, proposal, review)
                    except ServiceError as error:
                        if error.code != "policy_changed":
                            raise
            if not ids:
                status, reason = "no_op", "nothing_learned"
        except ServiceError as error:
            status = "budget_exhausted" if error.code == "learning_budget_exhausted" else "failed"
            reason = error.code
        except Exception:
            status, reason = "failed", "review_failed"
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        with self.platform.repository._lock:
            record = self.reviews._read(root, review["id"])
            if ids and record["status"] == "running":
                record["proposal_ids"] = ids
                self.reviews._put(root, record)
        return self.reviews.finish(agent_id, scope, review, status, reason)

    def check_source(self, agent_id, scope, review):
        """Raise unless the review's source run is completed, chain-verified and internal."""
        session_id = review.get("source_session_id")
        run_id = review.get("source_run_id")
        run = self.platform.repository.get_conversation_run(agent_id, session_id, run_id)
        source = run.get("learning_source") or {}
        context = run.get("ownership_context") or {}
        stored_context = self.platform.repository.get_conversation_context(
            self.platform.repository.live_profile_path(agent_id), session_id
        )
        expected_context = self.context_id_of(context)
        marker = self.store.read(
            self.platform.repository.profile_path(agent_id) / ".community-profile-owner.json"
        )
        if scope.get("context_id") == "personal":
            # Ordinary Agents have no marker: the verified scope subject is the owner.
            owner = marker.get("subject") if isinstance(marker, dict) else scope.get("subject")
            actor_ok = bool(owner) and run.get("actor_user_id") == owner
        else:
            org_id = str(scope.get("context_id") or "").split(":", 1)[-1]
            actor_ok = (
                owns_organization_context(org_id)
                and bool(run.get("actor_user_id"))
                and context.get("owner_kind") == "organization"
                and context.get("organization_id") == org_id
                and (
                    not isinstance(marker, dict)
                    or (
                        marker.get("organization_id") == org_id
                        and marker.get("tenant_id") == scope.get("tenant_id")
                    )
                )
            )
        if (
            not actor_ok
            or run.get("agent_id") != agent_id
            or run.get("conversation_id") != session_id
            or run.get("status") != "completed"
            or run.get("actor_tenant_id") != scope.get("tenant_id")
            or expected_context != scope.get("context_id")
            or not isinstance(stored_context, dict)
            or stored_context.get("state") != "active"
            or stored_context.get("legacy_backfill") is True
            or stored_context.get("actor_user_id") != run.get("actor_user_id")
            or stored_context.get("actor_tenant_id") != run.get("actor_tenant_id")
            or stored_context.get("id") != context.get("id")
            or stored_context.get("owner_kind") != context.get("owner_kind")
            or stored_context.get("organization_id") != context.get("organization_id")
            or review.get("snapshot_digest") != source.get("snapshot_digest")
            or not source.get("snapshot_digest")
            or source.get("origin") != "verified_first_party_conversation"
            or source.get("audience") != "internal"
            or source.get("chain_complete") is not True
        ):
            raise ServiceError("source is ineligible", status=403, code="source_ineligible")
        return session_id, run_id

    def review_after_run(self, record: dict) -> None:
        """Foreground-run completion hook: admit and run a memory review when due.

        Runs on a worker thread; every failure is swallowed so the reply is never affected.
        """
        from ..integrations.learning import user_turns_after

        source = record.get("learning_source") or {}
        if not feature_enabled(FEATURE_AUTO_SELF_LEARNING) or not source.get("chain_complete"):
            return
        review = None
        try:
            agent_id, session = record["agent_id"], str(record["conversation_id"])
            context = record.get("ownership_context") or {}
            context_id = self.context_id_of(context)
            if context_id == "personal":
                if os.environ.get("RUNTIME_WORKSPACE_OWNER_KIND", "").strip() == "organization":
                    return
                subject = str(record.get("actor_user_id") or "")
                if not subject:
                    return
            else:
                org_id = str(context.get("organization_id") or "")
                if (
                    context.get("owner_kind") != "organization"
                    or not org_id
                    or context_id != f"organization:{org_id}"
                    or not owns_organization_context(org_id)
                ):
                    return
                subject = ""
            scope = {
                "tenant_id": str(record.get("actor_tenant_id") or ""),
                "workspace_id": digest(str(self.platform.repository.data_dir)),
                "context_id": context_id,
                "subject": subject,
            }
            root = self.store.scope_root(agent_id, scope, create=False)
            settings = self.store.read(root / "settings.json", {}) if root.is_dir() else {}
            if not settings.get("enabled"):
                return
            count = int(source["snapshot_count"])
            seen = self.reviews.source_watermark(root, session, "memory")
            profile = self.platform.repository.live_profile_path(agent_id)
            interval = settings["cadence"]["memory_user_turn_interval"]
            memory_due = settings["memory"]["enabled"] and (
                user_turns_after(profile, session, seen) >= interval
            )
            skills_due = settings["skills"]["enabled"] and source.get("skills_due") is True
            if not memory_due and not skills_due:
                return
            review = self.reviews.trigger(
                agent_id,
                scope,
                {
                    "trigger": "both"
                    if memory_due and skills_due
                    else "memory"
                    if memory_due
                    else "skills",
                    "session_id": session,
                    "run_id": record["id"],
                    "high_water": count,
                    "snapshot_digest": source["snapshot_digest"],
                },
            )
            while review.get("status") == "running":
                _, deferred = self.run_review(agent_id, scope, review)
                if not deferred:
                    break
                review = self.reviews.trigger(agent_id, scope, deferred)
        except Exception:  # noqa: BLE001 - learning must never affect the foreground run
            return
        finally:
            if review and review.get("id"):
                self.reviews._release(review["id"])

    def stage(
        self, agent_id, scope, review, proposal, files, *, expected_baseline=None, description=None
    ):
        """Stage a source-bound candidate; only trusted Runtime callers may call this."""
        from .learning_safety import (
            classify_risk,
            run_checks,
            sanitize_description,
            summarize_change,
            unified_diffs,
        )

        self.reviews.require_fence(agent_id, scope, review)
        subsystem = proposal.get("subsystem")
        if subsystem not in {"memory", "skills"} or review["trigger"] not in {subsystem, "both"}:
            raise ServiceError("unexpected review target", status=403, code="protected_target")
        if not isinstance(files, dict):
            raise ServiceError("invalid candidate", status=422, code="invalid_learning_candidate")
        checks = run_checks(subsystem, files)
        session_id, run_id = self.check_source(agent_id, scope, review)
        root = self.store.scope_root(agent_id, scope)
        with self.platform.repository._lock:
            self._recover_settings(root)
            settings = self.store.read(root / "settings.json", deepcopy(_DEFAULTS))
            if not settings["enabled"] or not settings[subsystem]["enabled"]:
                raise ServiceError("learning disabled", status=409, code="policy_changed")
            before = {ref: self.store.read_live(root / "knowledge", ref) for ref in files}
            if expected_baseline is not None and before != expected_baseline:
                raise ServiceError("live knowledge changed", status=409, code="baseline_conflict")
            if subsystem == "skills":
                self.commits.validate_skills(agent_id, root / "knowledge", files)
            baseline = {
                ref: None if value is None else base64.b64encode(value).decode("ascii")
                for ref, value in before.items()
            }
            if any(value is not None for value in before.values()):
                run_checks(subsystem, {k: v for k, v in before.items() if v is not None})
            proposal_id = "lp_" + uuid.uuid4().hex
            content = {key: base64.b64encode(value).decode("ascii") for key, value in files.items()}
            risk, reasons = classify_risk(subsystem, before, files)
            # Only a low-risk change with every check passing may later auto-apply (T10).
            # Quality evaluators are optional: unavailable only matters beyond low risk.
            unsafe = [
                c["check_id"] + ":" + c["result"] for c in checks[:1] if c["result"] != "pass"
            ]
            eligible = risk == "low" and not unsafe
            # A human-readable what-changed line is derived only after the mandatory
            # safety check passed; it is private proposal metadata, never history content.
            changed = summarize_change(subsystem, before, files) if not unsafe else None
            record = {
                "id": proposal_id,
                "review_id": review["id"],
                "schema_version": 1,
                "revision": 1,
                "agent_id": agent_id,
                "context_id": scope["context_id"],
                "subsystem": subsystem,
                "status": "pending_review",
                "created_at": iso(),
                "settings_revision": settings["revision"],
                "candidate_digest": digest(content),
                "baseline_manifest_digest": digest(baseline),
                "checks": checks,
                "checks_digest": digest(checks),
                "risk": risk,
                "review_reasons": reasons + unsafe,
                "auto_apply_eligible": eligible,
                "source_session_id": session_id,
                "source_run_id": run_id,
                "snapshot_digest": review["snapshot_digest"],
            }
            if changed:
                record["summary_kind"], record["summary"] = changed
            # Model-written plain-language sentence: same gate as `summary`, plus its own scan.
            if not unsafe and (text := sanitize_description(description)):
                record["description"] = text
            staging = root / (".proposal-" + uuid.uuid4().hex)
            target = root / "proposals" / proposal_id
            try:
                staging.mkdir(mode=0o700)
                self.store.write(staging / "record.json", record)
                self.store.write(
                    staging / "candidate.json",
                    {"files": content, "baseline": baseline, "diff": unified_diffs(before, files)},
                )
                target.parent.mkdir(mode=0o700, exist_ok=True)
                if target.parent.is_symlink():
                    raise ServiceError("unsafe storage", status=409, code="recovery_required")
                os.replace(staging, target)
                self.platform.repository._sync_dir(target.parent)
            finally:
                if staging.exists():
                    shutil.rmtree(staging)
            self.history.emit(root, record, "created")
            return self._public_record(record)
