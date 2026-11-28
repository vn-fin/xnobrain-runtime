"""Commit core: CAS, snapshots, shared locks, crash recovery, protected skills, Undo.

Every path is a temp dir bound by LearningFixture; nothing touches /opt/data.
"""

import base64
import threading
import time
import unittest
import uuid
from pathlib import Path
from threading import RLock
from unittest.mock import patch

from xnobrain.repositories.learning import digest
from xnobrain.services.base import ServiceError
from xnobrain.services.learning_safety import run_checks
from xnobrain.services.skill_optimizations import SkillOptimizationService
from xnobrain.tests.test_learning import LearningFixture

MEMORY = "memories/MEMORY.md"
USER = "memories/USER.md"
HUMAN = {"kind": "human", "actor": "owner"}
SKILL = "skills/custom/tea/SKILL.md"
SKILL_TEXT = b"---\nname: tea\ndescription: brew tea\n---\nBoil water first.\n"


class Crash(BaseException):
    """Simulated process death: bypasses every `except Exception` rollback."""


def b64(value):
    return None if value is None else base64.b64encode(value).decode("ascii")


class CommitTests(LearningFixture):
    def setUp(self):
        super().setUp()
        platform = self.service.platform
        self.global_skills = {}
        platform.agents._skill_sync_lock = RLock()
        platform.agents._find_agent_skill = lambda profile, skill_id: self.global_skills.get(
            skill_id
        )
        platform.skill_optimizations = SkillOptimizationService(platform)
        self.service.update_settings(
            "agent",
            "personal",
            {
                "expected_revision": 1,
                "idempotency_key": "enable",
                "enabled": True,
                "memory": {"policy": "require_approval"},
                "skills": {"policy": "require_approval"},
            },
            self.trusted,
        )
        self.scope = self.service._scope("agent", "personal", self.trusted)
        self.root = self.service.store.scope_root("agent", self.scope)
        self.knowledge = self.root / "knowledge"
        self.assertTrue(str(self.root).startswith(self.tmp.name))  # never /opt/data
        self.assertNotIn("/opt/data", str(self.root))
        (self.knowledge / "memories").mkdir(parents=True)
        (self.knowledge / MEMORY).write_text("likes tea\n")
        self.commits = self.service.commits

    def propose(self, subsystem, files, checks=None):
        content = {ref: b64(data) for ref, data in files.items()}
        baseline = {ref: b64(self.service.store.read_live(self.knowledge, ref)) for ref in files}
        checks = checks if checks is not None else run_checks(subsystem, files)
        proposal_id = "lp_" + uuid.uuid4().hex
        record = {
            "id": proposal_id,
            "revision": 1,
            "subsystem": subsystem,
            "status": "pending_review",
            "candidate_digest": digest(content),
            "baseline_manifest_digest": digest(baseline),
            "checks": checks,
            "checks_digest": digest(checks),
            "auto_apply_eligible": True,
        }
        directory = self.root / "proposals" / proposal_id
        self.service.store.write(directory / "record.json", record)
        self.service.store.write(
            directory / "candidate.json", {"files": content, "baseline": baseline, "diff": {}}
        )
        return proposal_id

    def apply(self, proposal_id, decision=HUMAN):
        return self.commits.apply("agent", self.scope, proposal_id, decision)

    def record(self, proposal_id):
        return self.service.store.read(self.root / "proposals" / proposal_id / "record.json")

    def live(self, ref):
        return self.service.store.read_live(self.knowledge, ref)

    def test_apply_writes_manifest_snapshot_and_receipt(self):
        pid = self.propose("memory", {MEMORY: b"likes tea\nlikes jazz\n", USER: b"name: Duy\n"})
        done = self.apply(pid)
        self.assertEqual(done["status"], "applied")
        self.assertEqual(self.live(MEMORY), b"likes tea\nlikes jazz\n")
        self.assertEqual(self.live(USER), b"name: Duy\n")
        directory = self.root / "proposals" / pid
        manifest = self.service.store.read(directory / "manifest.json")
        self.assertEqual(manifest["digest"], digest(manifest["entries"]))
        self.assertEqual(done["applied_manifest_digest"], manifest["digest"])
        snapshot = self.service.store.read(directory / "checkpoint.json")["files"]
        self.assertEqual(snapshot, {MEMORY: b64(b"likes tea\n"), USER: None})
        self.assertFalse((directory / "journal.json").exists())
        self.assertEqual((self.knowledge / MEMORY).stat().st_mode & 0o777, 0o600)

    def test_cas_conflict_when_live_changed_writes_nothing(self):
        pid = self.propose("memory", {MEMORY: b"likes tea\nlikes jazz\n"})
        (self.knowledge / MEMORY).write_text("likes coffee\n")
        with self.assertRaises(ServiceError) as conflict:
            self.apply(pid)
        self.assertEqual(conflict.exception.code, "baseline_conflict")
        self.assertEqual(self.live(MEMORY), b"likes coffee\n")
        self.assertEqual(self.record(pid)["status"], "conflict")
        self.assertFalse((self.root / "proposals" / pid / "manifest.json").exists())

    def test_foreground_memory_lock_prevents_interleaving(self):
        from tools.memory_tool import MemoryStore

        pid = self.propose("memory", {MEMORY: b"likes tea\nlikes jazz\n"})
        outcome = []

        def worker():
            try:
                outcome.append(self.apply(pid))
            except ServiceError as error:
                outcome.append(error.code)

        with MemoryStore._file_lock(self.knowledge / MEMORY):
            thread = threading.Thread(target=worker)
            thread.start()
            time.sleep(0.3)
            self.assertEqual(outcome, [])  # blocked behind the foreground writer
            (self.knowledge / MEMORY).write_text("likes tea\nforeground\n")
        thread.join(5)
        self.assertEqual(outcome, ["baseline_conflict"])
        self.assertEqual(self.live(MEMORY), b"likes tea\nforeground\n")

    def test_crash_mid_publication_recovers_to_snapshot(self):
        pid = self.propose("memory", {MEMORY: b"likes tea\nlikes jazz\n", USER: b"name: Duy\n"})
        real = self.service.store.write_live
        calls = []

        def crash_second(knowledge, ref, data):
            calls.append(ref)
            if len(calls) == 2:
                raise Crash
            real(knowledge, ref, data)

        with patch.object(self.service.store, "write_live", crash_second):
            with self.assertRaises(Crash):
                self.apply(pid)
        self.assertEqual(self.live(MEMORY), b"likes tea\nlikes jazz\n")  # half applied
        self.assertTrue((self.root / "proposals" / pid / "journal.json").exists())
        self.assertEqual(self.commits.recover(), 1)
        self.assertEqual(self.live(MEMORY), b"likes tea\n")
        self.assertIsNone(self.live(USER))
        self.assertEqual(self.record(pid)["status"], "failed")
        self.assertEqual(self.record(pid)["reason_code"], "apply_interrupted")
        self.assertFalse((self.root / "proposals" / pid / "journal.json").exists())

    def test_crash_after_full_publication_completes(self):
        pid = self.propose("memory", {MEMORY: b"likes tea\nlikes jazz\n"})
        with patch.object(self.commits, "_recover_root", wraps=self.commits._recover_root):
            self.apply(pid)
        journal = self.root / "proposals" / pid / "journal.json"
        self.service.store.write(journal, {"state": "applying"})  # crash before unlink
        self.assertEqual(self.commits.recover(), 1)
        self.assertEqual(self.record(pid)["status"], "applied")
        self.assertEqual(self.live(MEMORY), b"likes tea\nlikes jazz\n")
        self.assertFalse(journal.exists())

    def test_failed_publication_is_restored_in_process(self):
        pid = self.propose("memory", {MEMORY: b"likes tea\nlikes jazz\n", USER: b"x: y\n"})
        real = self.service.store.write_live
        calls = []

        def fail_second(knowledge, ref, data):
            calls.append(ref)
            if len(calls) == 2:
                raise OSError("disk full")
            real(knowledge, ref, data)

        with patch.object(self.service.store, "write_live", fail_second):
            with self.assertRaises(ServiceError) as failed:
                self.apply(pid)
        self.assertEqual(failed.exception.code, "apply_failed")
        self.assertEqual(self.live(MEMORY), b"likes tea\n")
        self.assertIsNone(self.live(USER))

    def test_skill_ownership_is_enforced_at_commit(self):
        user_skill = self.knowledge / "skills/custom/tea"
        user_skill.mkdir(parents=True)
        (user_skill / "SKILL.md").write_bytes(b"user wrote this\n")
        pid = self.propose("skills", {SKILL: SKILL_TEXT})
        with self.assertRaises(ServiceError) as protected:
            self.apply(pid)  # user-owned: no learning provenance
        self.assertEqual(protected.exception.code, "protected_target")
        self.assertEqual(self.live(SKILL), b"user wrote this\n")
        other = "skills/custom/coffee/SKILL.md"
        self.global_skills["coffee"] = Path(self.tmp.name) / "global"
        pid = self.propose("skills", {other: SKILL_TEXT})
        with self.assertRaises(ServiceError) as protected:
            self.apply(pid)  # shadows a global/packaged skill
        self.assertEqual(protected.exception.code, "protected_target")
        self.assertIsNone(self.live(other))

    def test_new_skill_becomes_managed_and_can_be_updated_then_undone(self):
        pid = self.propose("skills", {SKILL: SKILL_TEXT})
        self.apply(pid)
        self.assertEqual(self.live(SKILL), SKILL_TEXT)
        self.assertIsNotNone(self.live("skills/custom/tea/.learning-managed"))
        newer = SKILL_TEXT + b"Then steep.\n"
        second = self.propose("skills", {SKILL: newer})
        self.apply(second)
        self.assertEqual(self.live(SKILL), newer)
        digest_ = self.record(pid)["applied_manifest_digest"]
        with self.assertRaises(ServiceError) as conflict:
            self.commits.undo("agent", self.scope, pid, HUMAN, digest_)
        self.assertEqual(conflict.exception.code, "undo_conflict")  # later change wins
        self.commits.undo(
            "agent", self.scope, second, HUMAN, self.record(second)["applied_manifest_digest"]
        )
        self.commits.undo("agent", self.scope, pid, HUMAN, digest_)
        self.assertIsNone(self.live(SKILL))
        self.assertFalse((self.knowledge / "skills").exists())

    def test_failed_or_unavailable_safety_blocks_even_a_human(self):
        files = {MEMORY: b"likes tea\nlikes jazz\n"}
        for result, code in (
            ("unavailable", "safety_check_unavailable"),
            ("fail", "safety_blocked"),
        ):
            with self.subTest(result=result):
                checks = [
                    {"check_id": "mandatory-safety", "result": result},
                    {"check_id": "quality", "result": "unavailable"},
                ]
                pid = self.propose("memory", files, checks)
                with self.assertRaises(ServiceError) as blocked:
                    self.apply(pid)
                self.assertEqual(blocked.exception.code, code)
                self.assertEqual(self.live(MEMORY), b"likes tea\n")
        pid = self.propose("memory", files)
        with patch("tools.threat_patterns.first_threat_message", side_effect=RuntimeError):
            with self.assertRaises(ServiceError) as blocked:
                self.apply(pid)  # stored pass, scanner now down
        self.assertEqual(blocked.exception.code, "safety_check_unavailable")
        self.assertEqual(self.live(MEMORY), b"likes tea\n")

    def test_decision_authority(self):
        pid = self.propose("memory", {MEMORY: b"likes tea\nlikes jazz\n"})
        for decision in ({}, {"kind": "human"}, {"kind": "automatic_policy", "grant_id": "g"}):
            with self.assertRaises(ServiceError) as denied:
                self.apply(pid, decision)
            self.assertEqual(denied.exception.code, "trusted_subject_required")
        stale = {"id": "lr_x", "fence": 99}
        with self.assertRaises(ServiceError) as fenced:
            self.apply(pid, {"kind": "automatic_policy", "grant_id": "g", "review": stale})
        self.assertEqual(fenced.exception.code, "learning_not_found")  # no live review fence
        self.assertEqual(self.live(MEMORY), b"likes tea\n")

    def test_undo_restores_snapshot_and_conflicts_on_later_change(self):
        pid = self.propose("memory", {MEMORY: b"likes tea\nlikes jazz\n"})
        applied = self.apply(pid)
        applied_digest = applied["applied_manifest_digest"]
        with self.assertRaises(ServiceError) as mismatch:
            self.commits.undo("agent", self.scope, pid, HUMAN, "sha256:" + "0" * 64)
        self.assertEqual(mismatch.exception.code, "digest_mismatch")
        (self.knowledge / MEMORY).write_text("likes tea\nlikes jazz\nuser edit\n")
        with self.assertRaises(ServiceError) as conflict:
            self.commits.undo("agent", self.scope, pid, HUMAN, applied_digest)
        self.assertEqual(conflict.exception.code, "undo_conflict")
        self.assertEqual(self.live(MEMORY), b"likes tea\nlikes jazz\nuser edit\n")
        (self.knowledge / MEMORY).write_bytes(b"likes tea\nlikes jazz\n")
        undone = self.commits.undo("agent", self.scope, pid, HUMAN, applied_digest)
        self.assertEqual(undone["status"], "undone")
        self.assertEqual(self.live(MEMORY), b"likes tea\n")
        self.assertTrue((self.root / "proposals" / pid / "undo-checkpoint.json").exists())

    def test_memory_undo_keeps_a_later_unrelated_entry(self):
        pid = self.propose("memory", {MEMORY: "likes tea\n§\nlikes jazz\n".encode()})
        digest_ = self.apply(pid)["applied_manifest_digest"]
        # The in-chat memory tool appends an unrelated entry afterwards.
        (self.knowledge / MEMORY).write_text("likes tea\n§\nlikes jazz\n§\nlives in Hanoi\n")
        self.assertEqual(
            self.commits.undo("agent", self.scope, pid, HUMAN, digest_)["status"], "undone"
        )
        self.assertEqual(self.live(MEMORY), "likes tea\n§\nlives in Hanoi\n".encode())

    def test_memory_undo_restores_a_removed_entry_without_duplicating(self):
        (self.knowledge / MEMORY).write_text("likes tea\n§\nlikes jazz\n")
        pid = self.propose("memory", {MEMORY: b"likes tea\n"})
        digest_ = self.apply(pid)["applied_manifest_digest"]
        (self.knowledge / MEMORY).write_text("likes tea\n§\nnew fact\n")
        self.commits.undo("agent", self.scope, pid, HUMAN, digest_)
        self.assertEqual(self.live(MEMORY), "likes tea\n§\nnew fact\n§\nlikes jazz\n".encode())

    def test_memory_undo_conflicts_when_the_added_entry_was_edited(self):
        pid = self.propose("memory", {MEMORY: "likes tea\n§\nlikes jazz\n".encode()})
        digest_ = self.apply(pid)["applied_manifest_digest"]
        edited = "likes tea\n§\nlikes loud jazz\n"
        (self.knowledge / MEMORY).write_text(edited)
        with self.assertRaises(ServiceError) as conflict:
            self.commits.undo("agent", self.scope, pid, HUMAN, digest_)
        self.assertEqual(conflict.exception.code, "undo_conflict")
        self.assertEqual(self.live(MEMORY), edited.encode())
        self.assertEqual(self.record(pid)["reason_code"], "undo_conflict")

    def test_memory_undo_crash_never_leaves_a_mixed_state(self):
        pid = self.propose("memory", {MEMORY: "likes tea\n§\nlikes jazz\n".encode()})
        digest_ = self.apply(pid)["applied_manifest_digest"]
        later = "likes tea\n§\nlikes jazz\n§\nlives in Hanoi\n"
        (self.knowledge / MEMORY).write_text(later)
        with patch.object(self.service.store, "write_live", side_effect=Crash):
            with self.assertRaises(Crash):
                self.commits.undo("agent", self.scope, pid, HUMAN, digest_)
        self.assertEqual(self.commits.recover(), 1)
        self.assertEqual(self.record(pid)["status"], "applied")
        self.assertEqual(self.live(MEMORY), later.encode())

    def test_crash_during_undo_returns_to_applied_post_image(self):
        pid = self.propose("memory", {MEMORY: b"likes tea\nlikes jazz\n"})
        applied_digest = self.apply(pid)["applied_manifest_digest"]
        with patch.object(self.service.store, "write_live", side_effect=Crash):
            with self.assertRaises(Crash):
                self.commits.undo("agent", self.scope, pid, HUMAN, applied_digest)
        self.assertEqual(self.commits.recover(), 1)
        self.assertEqual(self.record(pid)["status"], "applied")
        self.assertEqual(self.live(MEMORY), b"likes tea\nlikes jazz\n")


if __name__ == "__main__":
    unittest.main()
