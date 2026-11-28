"""Human decisions on learning proposals: approve, reject, undo, diff, sources, cancel.

Authority comes only from the trusted principal (via `LearningService._scope`); the
commit core re-checks safety and CAS, so a stale or forged approval changes nothing.
"""

from __future__ import annotations

import base64
import threading
from collections import defaultdict
from typing import Any

from ..repositories.base import StoreError
from ..repositories.learning import digest
from .base import ServiceError, iso
from .learning_safety import _ALLOWED, _secret

DIFF_LIMIT = 256 * 1024


def _text(value: str | None) -> str | None:
    return None if value is None else base64.b64decode(value).decode("utf-8", "replace")


class LearningProposals:
    def __init__(self, learning):
        self.learning = learning
        self.store = learning.store
        self._guards: dict[str, threading.Lock] = defaultdict(threading.Lock)

    # -- helpers -----------------------------------------------------------
    def _open(self, agent_id, context_id, trusted, *, force=False):
        scope = self.learning._scope(agent_id, context_id, trusted)
        root = self.store.scope_root(agent_id, scope, create=False)
        self.learning.history.sweep(agent_id, root, force=force)
        return scope, root

    def _once(self, root, action, proposal_id, body, run):
        """Replay a finished decision byte-for-byte; a different body under the key conflicts."""
        key = digest(body["idempotency_key"]).split(":", 1)[1]
        fingerprint = digest({"action": action, "proposal": proposal_id, "body": body})
        path = root / "receipts" / f"{key}.json"
        with self._guards[str(root)]:
            receipt = self.store.read(path)
            if receipt:
                if receipt["fingerprint"] != fingerprint:
                    raise ServiceError(
                        "idempotency conflict", status=409, code="idempotency_conflict"
                    )
                return receipt["result"]
            result = run()
            self.store.write(
                path, {"fingerprint": fingerprint, "created_at": iso(), "result": result}
            )
            return result

    def _pending(self, root, proposal_id, body):
        record = self.learning._record(root, "proposals", proposal_id)
        if record["status"] == "expired":
            raise ServiceError("proposal expired", status=410, code="operation_expired")
        if record["status"] == "blocked":
            raise ServiceError("candidate blocked", status=403, code="safety_blocked")
        if record["status"] != "pending_review":
            raise ServiceError("proposal cannot change", status=409, code="not_applicable")
        self._revision(record, body)
        if body["candidate_digest"] != record.get("candidate_digest"):
            raise ServiceError("candidate changed", status=409, code="digest_mismatch")
        return record

    @staticmethod
    def _revision(record, body):
        if record["revision"] != body["expected_revision"]:
            raise ServiceError("revision conflict", status=409, code="revision_conflict")

    def _guarded(self, agent_id):
        return self.learning.platform.skill_optimizations.writer_lock(agent_id)

    # -- decisions ---------------------------------------------------------
    def approve(self, agent_id, context_id, proposal_id, body, trusted):
        if context_id != "personal":  # no role check exists for organization contexts yet
            raise ServiceError(
                "organization learning is unsupported",
                status=409,
                code="learning_context_unsupported",
            )
        scope, root = self._open(agent_id, context_id, trusted, force=True)

        def run():
            record = self._pending(root, proposal_id, body)
            if body["checks_digest"] != record.get("checks_digest") or body[
                "baseline_manifest_digest"
            ] != record.get("baseline_manifest_digest"):
                raise ServiceError("candidate changed", status=409, code="digest_mismatch")
            if self._sizes(root, proposal_id)[1] > DIFF_LIMIT:
                raise ServiceError(
                    "diff too large to review", status=413, code="learning_payload_too_large"
                )
            decision = {"kind": "human", "actor": trusted.subject}
            result = self.learning.commits.apply(agent_id, scope, proposal_id, decision)
            self.learning.history.emit(root, result, "approved")
            return result

        return self._once(root, "approve", proposal_id, body, run)

    def reject(self, agent_id, context_id, proposal_id, body, trusted):
        scope, root = self._open(agent_id, context_id, trusted, force=True)
        reason = body.get("reason")
        if reason and _secret(reason):
            raise ServiceError("reason contains a secret", status=403, code="safety_blocked")

        def run():
            with self._guarded(agent_id):
                record = self._pending(root, proposal_id, body)
                self.learning.commits._put(
                    root,
                    record,
                    "rejected",
                    None,
                    decision={"kind": "human", "actor": trusted.subject, "reason": reason},
                )
                return self.learning._public_record(record)

        return self._once(root, "reject", proposal_id, body, run)

    def undo(self, agent_id, context_id, proposal_id, body, trusted):
        scope, root = self._open(agent_id, context_id, trusted, force=True)

        def run():
            self._revision(self.learning._record(root, "proposals", proposal_id), body)
            return self.learning.commits.undo(
                agent_id,
                scope,
                proposal_id,
                {"kind": "human", "actor": trusted.subject},
                body["expected_applied_manifest_digest"],
            )

        return self._once(root, "undo", proposal_id, body, run)

    def cancel_review(self, agent_id, context_id, review_id, trusted):
        scope, root = self._open(agent_id, context_id, trusted)
        self.learning._record(root, "reviews", review_id)
        return self.learning._public_record(
            self.learning.reviews.cancel(agent_id, scope, review_id)
        )

    # -- reads -------------------------------------------------------------
    def _candidate(self, root, proposal_id):
        candidate = self.store.read(root / "proposals" / proposal_id / "candidate.json")
        return candidate if isinstance(candidate, dict) else None

    def _sizes(self, root, proposal_id):
        """(files, total bytes of before+after) for the allowlisted targets."""
        candidate = self._candidate(root, proposal_id)
        if candidate is None:
            return {}, 0
        files = {
            ref: (_text(candidate["baseline"].get(ref)), _text(value))
            for ref, value in sorted(candidate["files"].items())
            if _ALLOWED.fullmatch(ref)
        }
        total = sum(len((part or "").encode()) for pair in files.values() for part in pair)
        return files, total

    def diff(self, agent_id, context_id, proposal_id, trusted):
        _, root = self._open(agent_id, context_id, trusted)
        self.learning._record(root, "proposals", proposal_id)
        files, total = self._sizes(root, proposal_id)
        budget, out = DIFF_LIMIT, []
        for ref, pair in files.items():
            cut = []
            for part in pair:
                piece = None if part is None else part.encode()[: max(budget, 0)]
                budget -= len(piece or b"")
                cut.append(None if piece is None else piece.decode("utf-8", "ignore"))
            out.append({"target": ref, "before": cut[0], "after": cut[1]})
        return {"files": out, "truncated": total > DIFF_LIMIT, "total_bytes": total}

    def sources(self, agent_id, context_id, proposal_id, trusted):
        scope, root = self._open(agent_id, context_id, trusted)
        record = self.learning._record(root, "proposals", proposal_id)
        try:
            review = self.learning.reviews._read(root, record.get("review_id", "lr_missing"))
        except ServiceError:
            review = {}
        session_id = record.get("source_session_id") or review.get("source_session_id")
        run_id = record.get("source_run_id") or review.get("source_run_id")
        state = self._availability(agent_id, scope, session_id, run_id)
        link = f"/agents/{agent_id}/sessions/{session_id}" if state == "available" else None
        refs = [("session", session_id), ("run", run_id)] + [
            ("message", message) for message in review.get("source_message_ids") or []
        ]
        return {
            "items": [
                {
                    "id": str(ref),
                    "kind": kind,
                    "availability": state if ref else "unavailable",
                    **({"url": link} if link else {}),
                }
                for kind, ref in refs
            ]
        }

    def _availability(self, agent_id, scope, session_id, run_id):
        """Never exposes content or another context's run: only a coarse state."""
        try:
            run = self.learning.platform.repository.get_conversation_run(
                agent_id, session_id, run_id
            )
        except StoreError as error:
            return "deleted" if error.code == "run_not_found" else "unavailable"
        except Exception:  # noqa: BLE001 - unreadable source is reported, never raised
            return "unavailable"
        context = run.get("ownership_context") or {}
        if (
            run.get("agent_id") != agent_id
            or self.learning.context_id_of(context) != scope["context_id"]
            or (scope["context_id"] == "personal" and run.get("actor_user_id") != scope["subject"])
        ):
            return "forbidden"
        return "available"
