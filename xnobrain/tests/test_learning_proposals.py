"""HTTP and service tests for proposal history, decisions, Undo, retention and exclusions.

Every path is a temp dir bound by LearningFixture; nothing touches /opt/data and no
model or network call exists.
"""

import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from starlette.requests import Request

from xnobrain.handlers.api import APIHandlers
from xnobrain.models.learning import LearningApprove
from xnobrain.repositories.base import StoreError
from xnobrain.repositories.files import FileRepository
from xnobrain.services.base import iso, utc_now
from xnobrain.services.portability import PortabilityService
from xnobrain.tests import test_learning_commits as commits
from xnobrain.trusted_context import principal_signature

MEMORY, USER = commits.MEMORY, commits.USER
TOKEN = "unit-test-token"


class Base(commits.CommitTests):
    def setUp(self):
        patcher = patch.dict(
            "os.environ",
            {"RUNTIME_INTERNAL_SERVICE_TOKEN": TOKEN, "RUNTIME_CUSTOM_PAGE_STORAGE_MOUNT": ""},
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()
        self.assertTrue(str(self.root).startswith(self.tmp.name))
        self.handlers = APIHandlers(MagicMock(learning=self.service))
        self.runs = {
            "run-1": {
                "agent_id": "agent",
                "ownership_context": {"owner_kind": "personal"},
                "actor_user_id": "owner",
            }
        }
        self.repository.get_conversation_run = self._run

    def _run(self, agent_id, session_id, run_id):
        if run_id not in self.runs:
            raise StoreError("conversation run not found", status=404, code="run_not_found")
        value = self.runs[run_id]
        if isinstance(value, Exception):
            raise value
        return value

    # -- helpers -----------------------------------------------------------
    def make(self, files=None, age_days=0, subsystem="memory", checks=None):
        pid = self.propose(subsystem, files or {MEMORY: b"likes tea\nlikes jazz\n"}, checks)
        record = self.record(pid)
        record.update(
            review_id="lr_none",
            source_session_id="session-1",
            source_run_id="run-1",
            created_at=iso(utc_now() - timedelta(days=age_days)),
        )
        self.service.store.write(self.root / "proposals" / pid / "record.json", record)
        return pid

    def call(self, operation, record_id=None, body=None, query="", subject="owner", signed=True):
        headers = [(b"x-xnobrain-verified-tenant", b"tenant")]
        if signed:
            sig = principal_signature(TOKEN, subject, "tenant", "")
            headers += [
                (b"x-xnobrain-verified-subject", subject.encode()),
                (b"x-xnobrain-principal-signature", sig.encode()),
            ]
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/",
                "query_string": query.encode(),
                "headers": headers,
                "route": SimpleNamespace(name=operation),
                "path_params": {"agent_id": "agent", "record_id": record_id},
            }
        )
        import asyncio

        response = asyncio.run(self.handlers.dispatch(request, body or {}))
        return response.status_code, json.loads(response.body)

    def detail(self, pid):
        return self.call("learning_proposals_get", pid)[1]["data"]

    def approve_body(self, pid, key="k1", **override):
        d = self.detail(pid)
        body = {
            "expected_revision": d["revision"],
            "candidate_digest": d["candidate_digest"],
            "checks_digest": d["checks_digest"],
            "baseline_manifest_digest": d["baseline_manifest_digest"],
            "idempotency_key": key,
        }
        return {**body, **override}

    def reject_body(self, pid, key="r1", **extra):
        d = self.detail(pid)
        return {
            "expected_revision": d["revision"],
            "candidate_digest": d["candidate_digest"],
            "idempotency_key": key,
            **extra,
        }

    def history(self, query=""):
        return self.call("learning_history_list", query=query)[1]["data"]["items"]

    def code(self, response):
        return response[1].get("error", {}).get("code")


for _name in [n for n in dir(Base) if n.startswith("test_")]:
    setattr(Base, _name, None)  # the commit tests already run in their own module


class ReadTests(Base):
    def test_list_get_diff_sources_carry_no_secrets_or_raw_content(self):
        pid = self.make()
        status, body = self.call("learning_proposals_list", query="status=pending_review")
        self.assertEqual(status, 200)
        self.assertEqual([i["id"] for i in body["data"]["items"]], [pid])
        self.assertNotIn("likes jazz", json.dumps(body))
        detail = self.detail(pid)
        self.assertEqual(detail["status"], "pending_review")
        self.assertNotIn("files", detail)
        diff = self.call("learning_proposals_diff", pid)[1]["data"]
        self.assertEqual(diff["files"][0]["target"], MEMORY)
        self.assertEqual(diff["files"][0]["before"], "likes tea\n")
        self.assertFalse(diff["truncated"])
        items = self.call("learning_proposals_sources", pid)[1]["data"]["items"]
        self.assertEqual({i["kind"] for i in items}, {"session", "run"})
        self.assertTrue(all(i["availability"] == "available" for i in items))

    def test_sources_report_deleted_forbidden_unavailable_without_links(self):
        pid = self.make()
        cases = {
            "deleted": None,
            "forbidden": {
                "agent_id": "agent",
                "ownership_context": {"owner_kind": "organization", "organization_id": "o"},
            },
            "unavailable": OSError("boom"),
        }
        for state, value in cases.items():
            with self.subTest(state=state):
                self.runs = {} if value is None else {"run-1": value}
                items = self.call("learning_proposals_sources", pid)[1]["data"]["items"]
                self.assertEqual({i["availability"] for i in items}, {state})
                self.assertFalse(any("url" in i for i in items))

    def test_diff_over_limit_is_truncated_and_cannot_be_approved(self):
        big = b"x" * 150000
        checks = [{"check_id": "mandatory-safety", "result": "pass"}]
        pid = self.make({MEMORY: big, USER: big}, checks=checks)
        diff = self.call("learning_proposals_diff", pid)[1]["data"]
        self.assertTrue(diff["truncated"])
        self.assertLessEqual(sum(len(f["after"] or "") for f in diff["files"]), 256 * 1024)
        status = self.call("learning_proposals_approve", pid, self.approve_body(pid))
        self.assertEqual((status[0], self.code(status)), (413, "learning_payload_too_large"))

    def test_unauthorized_and_other_context_are_denied(self):
        pid = self.make()
        self.assertEqual(self.call("learning_proposals_get", pid, subject="stranger")[0], 403)
        self.assertEqual(self.call("learning_proposals_get", pid, signed=False)[0], 401)
        denied = self.call("learning_proposals_get", pid, query="context_id=organization:x")
        self.assertEqual(denied[0], 403)
        body = self.approve_body(pid)
        self.assertEqual(
            self.call("learning_proposals_approve", pid, body, subject="stranger")[0], 403
        )
        self.assertEqual(self.live(MEMORY), b"likes tea\n")
        with self.assertRaises(ValueError):  # browsers cannot name a tenant or context
            LearningApprove(**{**body, "tenant_id": "other"})

    def test_cursor_pagination_is_stable_opaque_and_context_bound(self):
        ids = {self.make() for _ in range(3)}
        first = self.call("learning_proposals_list", query="limit=2")[1]["data"]
        self.assertEqual(len(first["items"]), 2)
        second = self.call(
            "learning_proposals_list", query=f"limit=2&cursor={first['next_cursor']}"
        )[1]["data"]
        self.assertIsNone(second["next_cursor"])
        seen = [i["id"] for i in first["items"] + second["items"]]
        self.assertEqual((len(seen), set(seen)), (3, ids))
        wrong = self.call("learning_history_list", query=f"cursor={first['next_cursor']}")
        self.assertEqual(wrong[0], 422)
        self.assertEqual(self.call("learning_proposals_list", query="cursor=@@")[0], 422)
        self.assertEqual(self.call("learning_proposals_list", query="limit=101")[0], 422)
        wide = "from=2025-01-01T00:00:00Z&to=2026-12-01T00:00:00Z"
        self.assertEqual(self.call("learning_history_list", query=wide)[0], 422)

    def test_history_is_cursor_paginated_and_filterable(self):
        for index in range(3):
            pid = self.make()
            self.call("learning_proposals_reject", pid, {**self.reject_body(pid, f"r{index}")})
        events = self.history()
        self.assertEqual({e["action"] for e in events}, {"rejected"})
        page = self.call("learning_history_list", query="limit=2")[1]["data"]
        rest = self.call("learning_history_list", query=f"limit=2&cursor={page['next_cursor']}")[1]
        self.assertEqual(len(page["items"]) + len(rest["data"]["items"]), 3)
        self.assertEqual(self.history("outcome=applied"), [])
        self.assertNotIn("likes jazz", json.dumps(events))


class DecisionTests(Base):
    def test_approve_applies_once_and_replays_the_same_receipt(self):
        pid = self.make()
        body = self.approve_body(pid)
        status, first = self.call("learning_proposals_approve", pid, body)
        self.assertEqual(status, 200)
        data = first["data"]
        self.assertEqual((data["status"], data["undo_available"]), ("applied", True))
        self.assertEqual(self.live(MEMORY), b"likes tea\nlikes jazz\n")
        (self.knowledge / MEMORY).write_bytes(b"later user edit\n")
        status, again = self.call("learning_proposals_approve", pid, body)
        self.assertEqual((status, again["data"]), (200, data))
        self.assertEqual(self.live(MEMORY), b"later user edit\n")  # no second apply
        changed = self.call(
            "learning_proposals_approve", pid, {**body, "checks_digest": "sha256:" + "1" * 64}
        )
        self.assertEqual(self.code(changed), "idempotency_conflict")
        actions = {e["action"] for e in self.history()}
        self.assertTrue({"approved", "applied"} <= actions)

    def test_stale_revision_or_digest_requires_reload(self):
        pid = self.make()
        stale = self.call(
            "learning_proposals_approve", pid, self.approve_body(pid, "a", expected_revision=9)
        )
        self.assertEqual((stale[0], self.code(stale)), (409, "revision_conflict"))
        wrong = self.call(
            "learning_proposals_approve",
            pid,
            self.approve_body(pid, "b", candidate_digest="sha256:" + "2" * 64),
        )
        self.assertEqual((wrong[0], self.code(wrong)), (409, "digest_mismatch"))
        self.assertEqual(self.live(MEMORY), b"likes tea\n")

    def test_unavailable_and_failed_checks_block_approval(self):
        for result, status_code, code in (
            ("unavailable", 503, "safety_check_unavailable"),
            ("fail", 403, "safety_blocked"),
        ):
            with self.subTest(result=result):
                checks = [{"check_id": "mandatory-safety", "result": result}]
                pid = self.make(checks=checks)
                response = self.call(
                    "learning_proposals_approve", pid, self.approve_body(pid, result)
                )
                self.assertEqual((response[0], self.code(response)), (status_code, code))
                self.assertEqual(self.live(MEMORY), b"likes tea\n")
        self.assertEqual(self.detail(pid)["status"], "blocked")
        again = self.call("learning_proposals_approve", pid, self.approve_body(pid, "again"))
        self.assertEqual(self.code(again), "safety_blocked")
        self.assertIn("safety_blocked", {e["action"] for e in self.history()})

    def test_cas_conflict_is_persisted(self):
        pid = self.make()
        body = self.approve_body(pid)
        (self.knowledge / MEMORY).write_text("likes coffee\n")
        response = self.call("learning_proposals_approve", pid, body)
        self.assertEqual((response[0], self.code(response)), (409, "baseline_conflict"))
        self.assertEqual(self.detail(pid)["status"], "conflict")
        self.assertEqual(self.live(MEMORY), b"likes coffee\n")
        self.assertIn("conflict", {e["action"] for e in self.history()})
        retry = self.call("learning_proposals_approve", pid, {**body, "idempotency_key": "n"})
        self.assertEqual(self.code(retry), "not_applicable")

    def test_reject_records_decision_and_blocks_later_approval(self):
        pid = self.make()
        body = {**self.reject_body(pid), "reason": "not useful"}
        status, rejected = self.call("learning_proposals_reject", pid, body)
        self.assertEqual((status, rejected["data"]["status"]), (200, "rejected"))
        self.assertEqual(rejected["data"]["decision"]["actor"], "owner")
        self.assertEqual(
            self.call("learning_proposals_reject", pid, body)[1]["data"], rejected["data"]
        )
        later = self.call("learning_proposals_approve", pid, self.approve_body(pid, "late"))
        self.assertEqual(self.code(later), "not_applicable")
        self.assertEqual(self.live(MEMORY), b"likes tea\n")
        secret = self.make()
        leaked = self.call(
            "learning_proposals_reject",
            secret,
            {**self.reject_body(secret, "s"), "reason": "password=abcdefghijklmnop1234"},
        )
        self.assertEqual((leaked[0], self.code(leaked)), (403, "safety_blocked"))
        self.assertEqual(self.detail(secret)["status"], "pending_review")

    def test_undo_restores_and_conflict_is_persisted_then_retryable(self):
        pid = self.make()
        applied = self.call("learning_proposals_approve", pid, self.approve_body(pid))[1]["data"]
        body = {
            "expected_revision": applied["revision"],
            "expected_applied_manifest_digest": applied["applied_manifest_digest"],
            "idempotency_key": "u1",
        }
        (self.knowledge / MEMORY).write_text("likes tea\nlikes jazz\nuser edit\n")
        response = self.call("learning_proposals_undo", pid, body)
        self.assertEqual((response[0], self.code(response)), (409, "undo_conflict"))
        conflicted = self.detail(pid)
        self.assertEqual(
            (conflicted["status"], conflicted["reason_code"]), ("conflict", "undo_conflict")
        )
        (self.knowledge / MEMORY).write_bytes(b"likes tea\nlikes jazz\n")
        retry = {**body, "expected_revision": conflicted["revision"], "idempotency_key": "u2"}
        status, undone = self.call("learning_proposals_undo", pid, retry)
        self.assertEqual((status, undone["data"]["status"]), (200, "undone"))
        self.assertFalse(undone["data"]["undo_available"])
        self.assertEqual(self.live(MEMORY), b"likes tea\n")
        self.assertEqual(
            self.call("learning_proposals_undo", pid, retry)[1]["data"], undone["data"]
        )
        self.assertTrue({"conflict", "undone"} <= {e["action"] for e in self.history()})

    def test_expired_undo_window_is_reported(self):
        pid = self.make()
        applied = self.call("learning_proposals_approve", pid, self.approve_body(pid))[1]["data"]
        record = self.record(pid)
        record["undo_expires_at"] = iso(utc_now() - timedelta(seconds=1))
        self.service.store.write(self.root / "proposals" / pid / "record.json", record)
        self.assertFalse(self.detail(pid)["undo_available"])
        body = {
            "expected_revision": applied["revision"],
            "expected_applied_manifest_digest": applied["applied_manifest_digest"],
            "idempotency_key": "late",
        }
        response = self.call("learning_proposals_undo", pid, body)
        self.assertEqual((response[0], self.code(response)), (410, "undo_expired"))

    def test_cancel_running_review_through_the_route(self):
        with patch.dict("os.environ", {"FT_ENABLE_AUTO_SELF_LEARNING": "true"}):
            review = self.service.reviews.trigger(
                "agent",
                self.scope,
                {
                    "trigger": "memory",
                    "session_id": "session-1",
                    "run_id": "run-1",
                    "high_water": 5,
                },
            )
        self.addCleanup(self.service.reviews._release, review["id"])
        listed = self.call("learning_reviews_list", query="status=running")[1]["data"]["items"]
        self.assertEqual([i["id"] for i in listed], [review["id"]])
        status, body = self.call("learning_reviews_cancel", review["id"])
        self.assertEqual((status, body["data"]["status"]), (200, "cancelled"))
        self.assertEqual(
            self.call("learning_reviews_cancel", review["id"])[1]["data"]["status"], "cancelled"
        )
        self.assertEqual(self.call("learning_reviews_cancel", "lr_missing")[0], 404)


class RetentionTests(Base):
    def settings(self, **values):
        path = self.root / "settings.json"
        self.service.store.write(path, {**self.service.store.read(path), **values})

    def test_pending_expires_lazily_with_history_and_no_payload(self):
        pid = self.make(age_days=91)
        self.assertEqual(self.call("learning_proposals_get", pid)[1]["data"]["status"], "expired")
        self.assertFalse((self.root / "proposals" / pid / "candidate.json").exists())
        self.assertIn("expired", {e["action"] for e in self.history()})
        response = self.call("learning_proposals_approve", pid, self.approve_body(pid))
        self.assertEqual((response[0], self.code(response)), (410, "operation_expired"))

    def test_payloads_then_records_are_pruned_and_open_undo_is_kept(self):
        self.settings(retention_days=30)
        rejected = self.make()
        self.call("learning_proposals_reject", rejected, self.reject_body(rejected))
        applied = self.make()
        self.call("learning_proposals_approve", applied, self.approve_body(applied))
        old = iso(utc_now() - timedelta(days=40))
        for pid in (rejected, applied):
            record = self.record(pid)
            record["updated_at"] = old
            self.service.store.write(self.root / "proposals" / pid / "record.json", record)
        self.service.history.sweep("agent", self.root, force=True)
        self.assertFalse((self.root / "proposals" / rejected / "candidate.json").exists())
        self.assertTrue((self.root / "proposals" / rejected / "record.json").exists())
        self.assertTrue((self.root / "proposals" / applied / "checkpoint.json").exists())
        for pid in (rejected, applied):
            record = self.record(pid)
            record["updated_at"] = iso(utc_now() - timedelta(days=100))
            record["undo_expires_at"] = iso(utc_now() - timedelta(days=10))
            self.service.store.write(self.root / "proposals" / pid / "record.json", record)
        old_day = self.root / "history" / (utc_now() - timedelta(days=100)).date().isoformat()
        old_day.mkdir(parents=True)
        (old_day / "le_old.json").write_text("{}")
        self.service.history.sweep("agent", self.root, force=True)
        self.assertFalse((self.root / "proposals" / rejected).exists())
        self.assertFalse((self.root / "proposals" / applied).exists())
        self.assertFalse(old_day.exists())

    def test_startup_sweep_covers_every_namespace(self):
        pid = self.make(age_days=91)
        self.service.history.sweep_all()
        self.assertEqual(self.record(pid)["status"], "expired")


class PrivateStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.assertNotIn("/opt/data", str(root))
        self.repository = FileRepository(root / "data", root / "profiles")
        self.portability = PortabilityService(self.repository, root / "hermes")
        self.profile = root / "profiles" / "agent"
        state = self.profile / ".xnobrain" / "learning" / "v1" / "contexts" / "c"
        state.mkdir(parents=True)
        (state / "settings.json").write_text('{"enabled": true}')
        (self.profile / "config.yaml").write_text("model: {}\n")

    def test_export_filter_excludes_private_learning_state_only(self):
        portable = PortabilityService._portable
        self.assertFalse(portable(Path(".xnobrain/learning/v1/contexts/c/settings.json"), False))
        self.assertFalse(portable(Path(".XNOBrain/Learning/v1/x"), False, root_profile=True))
        self.assertTrue(portable(Path("config.yaml"), False))
        self.assertTrue(PortabilityService._shareable_excluded(Path(".xnobrain/learning/v1/x")))
        self.assertTrue(PortabilityService._organization_excluded(Path(".xnobrain/learning/x")))

    def test_import_and_clone_start_without_learning_state(self):
        for clone in (False, True):
            with self.subTest(clone=clone):
                self.portability._reset_imported_profile(self.profile, {}, clone=clone)
                self.assertFalse((self.profile / ".xnobrain" / "learning").exists())
                state = self.profile / ".xnobrain" / "learning" / "v1"
                state.mkdir(parents=True)
                (state / "settings.json").write_text('{"enabled": true}')

    def test_deleting_an_agent_removes_learning_state(self):
        self.repository.hard_delete_profile("agent")
        self.assertFalse(self.profile.exists())


if __name__ == "__main__":
    unittest.main()
