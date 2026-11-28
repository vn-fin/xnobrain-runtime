"""Crash-safe commit and Undo of learning candidates (FT0004 discipline, manifest based).

Reuses FT0004's writer lock stack, snapshot-before-write, status journal and
recover-to-checkpoint pattern, extended from one SKILL.md to a manifest of Memory,
skill and reference files. Callers are trusted Runtime code: the HTTP layer (T08)
authenticates humans, the Automatic policy (T10) supplies its own grant.
"""

from __future__ import annotations

import base64
import json
from collections import Counter
from contextlib import suppress
from datetime import timedelta
from typing import Any

from ..defaults import BIG_BROTHER_AGENT_ID, BIG_BROTHER_SKILL_ID
from ..repositories.base import StoreError
from ..repositories.learning import digest
from .base import ServiceError, iso, utc_now
from .learning_history import ACTIONS
from .learning_safety import collapse, memory_chunks, memory_entries, run_checks

_MEMORY_FILES = ("memories/MEMORY.md", "memories/USER.md")
_MARKER = ".learning-managed"


def _b64(value: bytes | None) -> str | None:
    return None if value is None else base64.b64encode(value).decode("ascii")


def _unb64(value: str | None) -> bytes | None:
    return None if value is None else base64.b64decode(value)


class LearningCommits:
    def __init__(self, learning):
        self.learning = learning
        self.store = learning.store

    # -- helpers -----------------------------------------------------------
    @property
    def _platform(self):
        return self.learning.platform

    def _dir(self, root, proposal_id):
        return root / "proposals" / proposal_id

    def _put(self, root, record, status, reason=None, **extra):
        record.update(status=status, reason_code=reason, updated_at=iso(), **extra)
        record["revision"] += 1
        self.store.write(self._dir(root, record["id"]) / "record.json", record)
        action = ACTIONS.get(status)
        if action and not (status == "applied" and reason):  # a restored Undo is no new apply
            self.learning.history.emit(root, record, action)

    def _locked(self, agent_id, root, subsystem):
        from contextlib import ExitStack

        stack = ExitStack()
        stack.enter_context(self._platform.skill_optimizations.writer_lock(agent_id))
        if subsystem == "memory":
            knowledge = root / "knowledge"
            stack.enter_context(self.store.file_locks([knowledge / ref for ref in _MEMORY_FILES]))
        return stack

    def _read_live(self, knowledge, refs):
        return {ref: self.store.read_live(knowledge, ref) for ref in refs}

    def _restore(self, knowledge, files):
        """Put every file back to `files` (None removes); idempotent."""
        for ref, data in files.items():
            self.store.write_live(knowledge, ref, data)

    @staticmethod
    def _manifest(before, after):
        entries = [
            {
                "ref": ref,
                "existed_before": before[ref] is not None,
                "exists_after": after[ref] is not None,
                "before_digest": digest(_b64(before[ref])),
                "after_digest": digest(_b64(after[ref])),
                "bytes_before": len(before[ref] or b""),
                "bytes_after": len(after[ref] or b""),
            }
            for ref in sorted(after)
        ]
        return {"entries": entries, "digest": digest(entries)}

    # -- gates -------------------------------------------------------------
    def _authorize(self, agent_id, scope, record, decision):
        kind = decision.get("kind") if isinstance(decision, dict) else None
        if kind == "human" and str(decision.get("actor") or "").strip():
            return {"kind": "human", "actor": decision["actor"]}
        if kind == "automatic_policy" and decision.get("grant_id") and decision.get("review"):
            if not record.get("auto_apply_eligible"):
                raise ServiceError("human review required", status=403, code="learning_forbidden")
            self.learning.reviews.require_fence(agent_id, scope, decision["review"])
            return {"kind": kind, "grant_id": decision["grant_id"]}
        raise ServiceError(
            "verified decision required", status=401, code="trusted_subject_required"
        )

    @staticmethod
    def _require_safe(record, subsystem, files):
        """Every mandatory check must pass, stored and re-run; unavailable blocks too."""
        stored = [c for c in record.get("checks", []) if c.get("check_id") != "quality"]
        for check in stored + [
            c for c in run_checks(subsystem, files) if c["check_id"] != "quality"
        ]:
            if check["result"] == "unavailable":
                raise ServiceError(
                    "safety check unavailable", status=503, code="safety_check_unavailable"
                )
            if check["result"] != "pass":
                raise ServiceError("candidate blocked", status=403, code="safety_blocked")
        if not stored:
            raise ServiceError(
                "safety check unavailable", status=503, code="safety_check_unavailable"
            )

    def validate_skills(self, agent_id, knowledge, files):
        """Only learning-created skills may change; returns the marker files for new ones."""
        from tools import skill_usage

        agents = self._platform.agents
        profile = self._platform.repository.profile_path(agent_id)
        shared = getattr(agents, "root_profile", None)
        markers = {}
        for skill_id in sorted({ref.split("/")[2] for ref in files}):
            directory = f"skills/custom/{skill_id}"
            exists = (knowledge / directory).exists() or (knowledge / directory).is_symlink()
            marker_ref = f"{directory}/{_MARKER}"
            marker = json.dumps({"managed_by": "learning", "skill": skill_id}).encode()
            if (
                skill_id == BIG_BROTHER_SKILL_ID
                or skill_usage.is_protected_builtin(skill_id)
                or agents._find_agent_skill(profile, skill_id) is not None
                or (shared is not None and agents._find_agent_skill(shared, skill_id) is not None)
                or (exists and self.store.read_live(knowledge, marker_ref) != marker)
            ):
                raise ServiceError("protected skill", status=403, code="protected_target")
            entry = f"{directory}/SKILL.md"
            content = files.get(entry)
            if content is None:
                content = self.store.read_live(knowledge, entry)
            if content is None:
                raise ServiceError("SKILL.md required", status=422, code="invalid_skill_candidate")
            self._platform.skill_optimizations._validate_candidate(skill_id, content)
            if not exists:
                markers[marker_ref] = marker
        return markers

    @staticmethod
    def _automatic_grant(proposal, review):
        return digest(
            {
                "proposal": proposal["id"],
                "review": review["id"],
                "fence": review["fence"],
                "settings_revision": proposal["settings_revision"],
                "candidate_digest": proposal["candidate_digest"],
                "checks_digest": proposal["checks_digest"],
                "baseline_manifest_digest": proposal["baseline_manifest_digest"],
            }
        )

    def apply_automatic(self, agent_id, scope, proposal, review):
        return self.apply(
            agent_id,
            scope,
            proposal["id"],
            {
                "kind": "automatic_policy",
                "review": review,
                "grant_id": self._automatic_grant(proposal, review),
            },
        )

    # -- apply -------------------------------------------------------------
    def apply(self, agent_id: str, scope: dict, proposal_id: str, decision: dict) -> dict:
        if agent_id == BIG_BROTHER_AGENT_ID:
            raise ServiceError("protected agent", status=403, code="protected_target")
        root = self.store.scope_root(agent_id, scope, create=False)
        subsystem = self.learning._record(root, "proposals", proposal_id)["subsystem"]
        knowledge = root / "knowledge"
        with self._locked(agent_id, root, subsystem):
            self._recover_root(root)
            record = self.learning._record(root, "proposals", proposal_id)
            actor = self._authorize(agent_id, scope, record, decision)
            if record["status"] not in {"pending_review", "ready"}:
                raise ServiceError("proposal cannot apply", status=409, code="not_applicable")
            settings = self.store.read(root / "settings.json", {})
            if not settings.get("enabled") or not settings.get(subsystem, {}).get("enabled"):
                raise ServiceError("learning disabled", status=409, code="policy_changed")
            if actor["kind"] == "automatic_policy" and (
                not self.learning._capabilities()["automatic_available"]
                or settings[subsystem].get("policy") != "automatic"
                or settings["revision"] != record["settings_revision"]
                or decision["review"]["id"] != record["review_id"]
                or actor["grant_id"] != self._automatic_grant(record, decision["review"])
            ):
                raise ServiceError("automatic policy changed", status=409, code="policy_changed")
            if record.get("snapshot_digest"):
                self.learning.check_source(agent_id, scope, record)
            candidate = self.store.read(self._dir(root, proposal_id) / "candidate.json")
            if (
                not isinstance(candidate, dict)
                or digest(candidate["files"]) != record["candidate_digest"]
                or digest(candidate["baseline"]) != record["baseline_manifest_digest"]
                or digest(record["checks"]) != record["checks_digest"]
            ):
                raise ServiceError("candidate changed", status=409, code="digest_mismatch")
            after = {ref: _unb64(value) for ref, value in candidate["files"].items()}
            try:
                self._require_safe(record, subsystem, after)
            except ServiceError as error:
                if error.code == "safety_blocked":  # a failed check is final; unavailable is not
                    self._put(root, record, "blocked", "safety_blocked")
                raise
            markers = (
                self.validate_skills(agent_id, knowledge, after) if subsystem == "skills" else {}
            )
            live = self._read_live(knowledge, after)
            if digest({ref: _b64(value) for ref, value in live.items()}) != digest(
                candidate["baseline"]
            ):
                self._put(root, record, "conflict", "baseline_changed")
                raise ServiceError("live knowledge changed", status=409, code="baseline_conflict")
            if any(self.store.read_live(knowledge, ref) is not None for ref in markers):
                raise ServiceError("live knowledge changed", status=409, code="baseline_conflict")
            before = {**live, **{ref: None for ref in markers}}
            target = {**after, **markers}
            directory = self._dir(root, proposal_id)
            self.store.write(
                directory / "checkpoint.json", {"files": {r: _b64(v) for r, v in before.items()}}
            )
            self.store.write(directory / "journal.json", {"state": "applying"})
            try:
                self._restore(knowledge, target)
                if self._read_live(knowledge, target) != target:
                    raise StoreError("manifest verification failed")
                manifest = self._manifest(before, target)
                self.store.write(directory / "manifest.json", manifest)
                expires = utc_now() + timedelta(days=int(settings.get("retention_days", 90)))
                self._put(
                    root,
                    record,
                    "applied",
                    None,
                    decision={
                        "kind": actor["kind"],
                        "actor": actor.get("actor"),
                        "grant_id": actor.get("grant_id"),
                    },
                    applied_at=iso(),
                    applied_manifest_digest=manifest["digest"],
                    undo_available=True,
                    undo_expires_at=iso(expires),
                )
            except Exception as error:
                self._rollback(root, record, directory, knowledge, "applying", "apply_failed")
                raise ServiceError("apply failed", status=500, code="apply_failed") from error
            (directory / "journal.json").unlink()
            self._platform.repository._sync_dir(directory)
            return self.learning._public_record(record)

    def _rollback(self, root, record, directory, knowledge, state, reason):
        """Restore the snapshot; if that fails, leave the journal and flag recovery_required."""
        name = "checkpoint.json" if state == "applying" else "undo-checkpoint.json"
        back = "failed" if state == "applying" else "applied"
        try:
            snapshot = self.store.read(directory / name)
            self._restore(knowledge, {r: _unb64(v) for r, v in snapshot["files"].items()})
            self._put(root, record, back, reason)
            (directory / "journal.json").unlink(missing_ok=True)
        except Exception:
            with suppress(Exception):
                self._put(root, record, "recovery_required", reason)

    # -- undo --------------------------------------------------------------
    @staticmethod
    def _revert_memory(live, entries, baseline, applied):
        """Entry-level inverse of the proposal on the current live Memory files.

        Entries the proposal added are removed (exact match required), entries it removed
        are re-added unless present, everything else is kept in order. None means the
        proposal's own change cannot be reversed cleanly (or there is nothing to reverse).
        """
        result, changed = {}, False
        for entry in entries:
            ref, now = entry["ref"], live[entry["ref"]]
            if digest(_b64(now)) == entry["after_digest"]:  # untouched since apply
                result[ref] = baseline.get(ref)
                changed = changed or now != baseline.get(ref)
                continue
            before, after = memory_entries(baseline.get(ref)), memory_entries(applied.get(ref))
            added, removed = Counter(after) - Counter(before), Counter(before) - Counter(after)
            chunks = memory_chunks(now)
            for text, count in added.items():
                for _ in range(count):
                    found = next((i for i, c in enumerate(chunks) if collapse(c) == text), None)
                    if found is None:
                        return None
                    del chunks[found]
                    changed = True
            raw = {collapse(c): c for c in memory_chunks(baseline.get(ref))}
            present = Counter(collapse(c) for c in chunks)
            for text, count in removed.items():
                for _ in range(max(0, count - present[text])):
                    chunks.append(raw[text])
                    changed = True
            if not chunks and baseline.get(ref) is None:
                result[ref] = None
                continue
            ends = (now or baseline.get(ref) or b"").endswith(b"\n")
            result[ref] = ("\n§\n".join(chunks) + ("\n" if ends else "")).encode("utf-8")
        return result if changed else None

    def undo(self, agent_id, scope, proposal_id, decision, expected_applied_manifest_digest):
        if not (decision.get("kind") == "human" and str(decision.get("actor") or "").strip()):
            raise ServiceError(
                "verified human required", status=401, code="trusted_subject_required"
            )
        root = self.store.scope_root(agent_id, scope, create=False)
        subsystem = self.learning._record(root, "proposals", proposal_id)["subsystem"]
        knowledge = root / "knowledge"
        with self._locked(agent_id, root, subsystem):
            self._recover_root(root)
            record = self.learning._record(root, "proposals", proposal_id)
            directory = self._dir(root, proposal_id)
            manifest = self.store.read(directory / "manifest.json")
            retry = record["status"] == "conflict" and record.get("reason_code") == "undo_conflict"
            if record["status"] != "applied" and not retry or not isinstance(manifest, dict):
                raise ServiceError("nothing to undo", status=409, code="not_applicable")
            if record.get("undo_expires_at", "") < iso():
                raise ServiceError("undo expired", status=410, code="undo_expired")
            if (
                expected_applied_manifest_digest != record.get("applied_manifest_digest")
                or digest(manifest["entries"]) != manifest["digest"]
            ):
                raise ServiceError("manifest changed", status=409, code="digest_mismatch")
            entries = manifest["entries"]
            live = self._read_live(knowledge, [e["ref"] for e in entries])
            checkpoint = self.store.read(directory / "checkpoint.json")["files"]
            original = {r: _unb64(v) for r, v in checkpoint.items()}
            if subsystem == "memory":
                # Later foreground edits are legitimate: reverse only this proposal's entries.
                candidate = self.store.read(directory / "candidate.json")
                applied = {r: _unb64(v) for r, v in (candidate or {}).get("files", {}).items()}
                target = self._revert_memory(live, entries, original, applied)
            else:
                matches = all(digest(_b64(live[e["ref"]])) == e["after_digest"] for e in entries)
                target = original if matches else None
            if target is None:
                self._put(
                    root, record, "conflict", "undo_conflict"
                )  # retry after the user restores
                raise ServiceError("live knowledge changed", status=409, code="undo_conflict")
            self.store.write(
                directory / "undo-checkpoint.json", {"files": {r: _b64(v) for r, v in live.items()}}
            )
            self.store.write(directory / "journal.json", {"state": "undoing"})
            try:
                self._restore(knowledge, target)
                if self._read_live(knowledge, target) != target:
                    raise StoreError("undo verification failed")
                self._put(
                    root,
                    record,
                    "undone",
                    None,
                    undo_available=False,
                    undone_at=iso(),
                    undone_by=decision["actor"],
                )
            except Exception as error:
                self._rollback(root, record, directory, knowledge, "undoing", "undo_failed")
                raise ServiceError("undo failed", status=500, code="undo_failed") from error
            (directory / "journal.json").unlink()
            self._platform.repository._sync_dir(directory)
            return self.learning._public_record(record)

    # -- recovery ----------------------------------------------------------
    def _recover_root(self, root) -> int:
        """Finish or roll back every interrupted commit; never leaves mixed state."""
        proposals = root / "proposals"
        if proposals.is_symlink() or not proposals.is_dir():
            return 0
        count = 0
        for directory in proposals.iterdir():
            journal = self.store.read(directory / "journal.json") if directory.is_dir() else None
            if not journal:
                continue
            record = self.store.read(directory / "record.json")
            knowledge = root / "knowledge"
            if journal["state"] == "applying":
                manifest = self.store.read(directory / "manifest.json")
                done = record["status"] == "applied" and isinstance(manifest, dict)
                if done:
                    live = self._read_live(knowledge, [e["ref"] for e in manifest["entries"]])
                    done = all(
                        digest(_b64(live[e["ref"]])) == e["after_digest"]
                        for e in manifest["entries"]
                    )
                if done:
                    (directory / "journal.json").unlink()
                else:
                    self._rollback(
                        root, record, directory, knowledge, "applying", "apply_interrupted"
                    )
            else:
                self._rollback(root, record, directory, knowledge, "undoing", "undo_interrupted")
            count += 1
        return count

    def recover(self) -> int:
        """Startup: reconcile every namespace; unrecoverable ones stay recovery_required."""
        count = 0
        profiles = self._platform.repository.profiles_root
        if profiles.is_symlink() or not profiles.is_dir():
            return 0
        for profile in profiles.iterdir():
            contexts = profile / ".xnobrain" / "learning" / "v1" / "contexts"
            if profile.is_symlink() or contexts.is_symlink() or not contexts.is_dir():
                continue
            for root in contexts.iterdir():
                if root.is_symlink() or not root.is_dir():
                    continue
                with suppress(StoreError, ServiceError, OSError, ValueError, KeyError):
                    with self._platform.skill_optimizations.writer_lock(profile.name):
                        count += self._recover_root(root)
        return count
