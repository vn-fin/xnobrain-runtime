"""Review registry: one writer per namespace, leases, fences, cancel and recovery."""

import asyncio
import json
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from xnobrain.repositories.base import StoreError
from xnobrain.repositories.custom_page_locks import lifecycle_gate
from xnobrain.repositories.runtime_update_gate import activity_present
from xnobrain.repositories.runtime_updates import RuntimeUpdateRepository
from xnobrain.services.base import ServiceError
from xnobrain.services.learning_reviews import LEASE_SECONDS
from xnobrain.tests.test_learning import LearningFixture


def source(high_water, kind="memory", run="run-1"):
    return {
        "trigger": kind,
        "session_id": "session-1",
        "run_id": run,
        "high_water": high_water,
        "snapshot_digest": "sha256:x",
    }


class ReviewRegistryTests(LearningFixture):
    def setUp(self):
        super().setUp()
        patcher = patch.dict("os.environ", {"FT_ENABLE_AUTO_SELF_LEARNING": "true"})
        patcher.start()
        self.addCleanup(patcher.stop)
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
        self.reviews = self.service.reviews
        self.addCleanup(lambda: [self.reviews._release(key) for key in list(self.reviews.active)])
        self.root = self.service.store.scope_root("agent", self.scope)

    def record(self, review_id):
        return self.service.store.read(self.root / "reviews" / review_id / "record.json")

    def test_admits_and_finishes_a_review_and_holds_the_activity_lease(self):
        review = self.reviews.trigger("agent", self.scope, source(5))
        self.assertEqual(review["status"], "running")
        self.assertTrue(activity_present(self.repository.data_dir))
        done, deferred = self.reviews.finish("agent", self.scope, review, "completed")
        self.assertEqual(done["status"], "completed")
        self.assertIsNone(deferred)
        self.assertFalse(activity_present(self.repository.data_dir))
        self.assertNotIn(
            "fence",
            self.service.list_records("agent", "personal", "reviews", {}, self.trusted)["items"][0],
        )

    def test_history_filters_no_op_and_settings_report_usage(self):
        first = self.reviews.trigger("agent", self.scope, source(5))
        self.reviews.finish("agent", self.scope, first, "completed")
        self.reviews.trigger("agent", self.scope, source(5))
        for outcome, count in (("no_op", 1), ("applied", 0)):
            items = self.service.list_records(
                "agent", "personal", "history", {"outcome": outcome}, self.trusted
            )["items"]
            self.assertEqual(len(items), count)
        root = self.service.store.scope_root("agent", self.scope)
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.service.store.write(
            self.service.store.usage_path(root, day, "r1"), {"id": "r1", "counted_tokens": 42}
        )
        usage = self.service.get_settings("agent", "personal", self.trusted)["usage"]
        self.assertEqual(usage["tokens_used_today"], 42)
        reset = datetime.fromisoformat(usage["resets_at"].replace("Z", "+00:00"))
        self.assertEqual((reset.hour, reset.minute), (0, 0))
        self.assertGreater(reset, datetime.now(timezone.utc))

    def test_nothing_new_records_no_op_without_a_lease(self):
        first = self.reviews.trigger("agent", self.scope, source(5))
        self.reviews.finish("agent", self.scope, first, "completed")
        again = self.reviews.trigger("agent", self.scope, source(5))
        self.assertEqual((again["status"], again["reason_code"]), ("no_op", "nothing_eligible"))
        self.assertFalse(self.reviews.active)
        self.assertFalse(activity_present(self.repository.data_dir))

    def test_disabled_trigger_creates_no_record(self):
        result = self.reviews.trigger("agent", self.scope, source(5, kind="bogus"))
        self.assertEqual(result["status"], "skipped")
        with patch.dict("os.environ", {"FT_ENABLE_AUTO_SELF_LEARNING": "false"}):
            result = self.reviews.trigger("agent", self.scope, source(5))
        self.assertEqual(result["status"], "skipped")
        self.assertFalse(list((self.root / "reviews").glob("*")))

    def test_triggers_coalesce_into_one_bounded_deferred_slot(self):
        review = self.reviews.trigger("agent", self.scope, source(5))
        for high_water in (6, 9, 7, 9):
            result = self.reviews.trigger("agent", self.scope, source(high_water, run="r"))
            self.assertEqual(result["status"], "deferred")
        self.assertEqual(len(list((self.root / "reviews").glob("*"))), 1)
        _, deferred = self.reviews.finish("agent", self.scope, review, "completed")
        self.assertEqual(deferred["high_water"], 9)
        self.assertNotIn("input", json.dumps(deferred))
        # Re-submitting the promoted trigger starts exactly one new review.
        self.assertEqual(self.reviews.trigger("agent", self.scope, deferred)["status"], "running")

    def test_fence_rejects_stale_and_expired_reviews_before_staging(self):
        review = self.reviews.trigger("agent", self.scope, source(5))
        self.reviews.require_fence("agent", self.scope, review)
        self.reviews.heartbeat("agent", self.scope, review)
        with patch.object(self.reviews, "clock", lambda: time.time() + LEASE_SECONDS + 1):
            with self.assertRaises(ServiceError) as expired:
                self.service.stage("agent", self.scope, review, {"subsystem": "memory"}, {})
            self.assertEqual(expired.exception.code, "review_fenced")
        self.reviews.cancel("agent", self.scope, review["id"], "new_turn")
        for call in (
            lambda: self.reviews.heartbeat("agent", self.scope, review),
            lambda: self.service.stage("agent", self.scope, review, {"subsystem": "memory"}, {}),
        ):
            with self.assertRaises(ServiceError) as fenced:
                call()
            self.assertEqual(fenced.exception.code, "review_fenced")

    def test_expired_lease_is_reclaimed_by_the_next_trigger(self):
        old = self.reviews.trigger("agent", self.scope, source(5))
        with patch.object(self.reviews, "clock", lambda: time.time() + LEASE_SECONDS + 1):
            new = self.reviews.trigger("agent", self.scope, source(6))
        self.assertEqual(new["status"], "running")
        self.assertEqual(self.record(old["id"])["reason_code"], "lease_expired")
        with self.assertRaises(ServiceError):
            self.reviews.require_fence("agent", self.scope, old)

    def test_user_stop_new_turn_and_disable_cancel_and_release_the_lease(self):
        for reason, cancel in (
            (
                "user_stop",
                lambda r: self.reviews.cancel_agent("agent", "user_stop", run_id="run-1"),
            ),
            ("new_turn", lambda r: self.reviews.cancel_agent("agent", "new_turn")),
            (
                "learning_disabled",
                lambda r: self.service.update_settings(
                    "agent",
                    "personal",
                    {
                        "expected_revision": self.service.get_settings(
                            "agent", "personal", self.trusted
                        )["settings"]["revision"],
                        "idempotency_key": "off-" + r["id"],
                        "enabled": False,
                    },
                    self.trusted,
                ),
            ),
        ):
            with self.subTest(reason=reason):
                review = self.reviews.trigger("agent", self.scope, source(100 + len(reason)))
                self.assertEqual(review["status"], "running", review)
                (self.root / ".proposal-partial").mkdir()
                cancel(review)
                self.assertEqual(self.record(review["id"])["status"], "cancelled")
                self.assertEqual(self.record(review["id"])["reason_code"], reason)
                self.assertFalse(self.reviews.active)
                self.assertFalse((self.root / ".proposal-partial").exists())
                self.assertFalse(activity_present(self.repository.data_dir))
                if reason == "learning_disabled":
                    with self.assertRaises(ServiceError):
                        self.reviews.require_fence("agent", self.scope, review)

    def test_stop_of_another_run_does_not_cancel(self):
        review = self.reviews.trigger("agent", self.scope, source(5))
        self.reviews.cancel_agent("agent", "user_stop", run_id="other-run")
        self.assertEqual(self.record(review["id"])["status"], "running")

    def test_delete_is_blocked_until_the_worker_ends_then_leaves_no_writer(self):
        async def scenario():
            review = self.reviews.trigger("agent", self.scope, source(5))
            started = asyncio.Event()

            async def worker():
                started.set()
                await asyncio.sleep(30)

            task = asyncio.ensure_future(worker())
            self.reviews.attach(review["id"], task)
            await started.wait()
            self.reviews.cancel_agent("agent", "agent_deleted")
            self.assertEqual(self.record(review["id"])["status"], "cancelling")
            with (
                self.assertRaises(StoreError) as busy,
                lifecycle_gate(self.repository.data_dir, "agent"),
            ):
                pass
            self.assertEqual(busy.exception.code, "custom_page_jobs_active")
            with self.assertRaises(ServiceError):
                self.reviews.require_fence("agent", self.scope, review)
            await asyncio.gather(task, return_exceptions=True)
            await asyncio.sleep(0)
            self.reviews.finish("agent", self.scope, review, "completed")
            self.assertEqual(self.record(review["id"])["status"], "cancelled")
            with lifecycle_gate(self.repository.data_dir, "agent"):
                pass

        asyncio.run(scenario())

    def test_restart_reclaims_live_records_discards_staging_and_never_replays(self):
        review = self.reviews.trigger("agent", self.scope, source(5))
        self.reviews.trigger("agent", self.scope, source(6))
        (self.root / ".proposal-partial").mkdir()
        self.reviews._release(review["id"])
        self.reviews.active.clear()  # a fresh process owns nothing
        self.assertEqual(self.reviews.recover(), 1)
        self.assertEqual(self.record(review["id"])["status"], "failed")
        self.assertEqual(self.record(review["id"])["reason_code"], "runtime_restarted")
        self.assertFalse((self.root / ".proposal-partial").exists())
        registry = self.reviews._registry(self.root)
        self.assertIsNone(registry["active"])
        self.assertIsNone(registry["deferred"])
        with self.assertRaises(ServiceError):
            self.reviews.require_fence("agent", self.scope, review)
        self.assertEqual(self.reviews.recover(), 0)

    def test_maintenance_refuses_admission_without_a_record(self):
        RuntimeUpdateRepository(self.repository).save_maintenance(
            {
                "operation_id": "upd_1",
                "generation": 1,
                "target": {},
                "dispatch_paused": True,
                "kind": "runtime_update",
            }
        )
        with self.assertRaises(StoreError) as refused:
            self.reviews.trigger("agent", self.scope, source(5))
        self.assertEqual(refused.exception.code, "runtime_update_maintenance")
        self.assertFalse(self.reviews._registry(self.root)["active"])
        self.assertFalse(self.reviews.active)

    def test_admitted_review_blocks_the_update_checkpoint_like_other_runs(self):
        review = self.reviews.trigger("agent", self.scope, source(5))
        self.assertTrue(activity_present(self.repository.data_dir))
        self.reviews.finish("agent", self.scope, review, "failed", "worker_error")
        self.assertFalse(activity_present(self.repository.data_dir))


class ReviewHookTests(unittest.TestCase):
    def test_conversation_stop_and_new_turn_call_the_registry(self):
        calls = []
        learning = SimpleNamespace(
            reviews=SimpleNamespace(cancel_agent=lambda *args, **kw: calls.append((args, kw)))
        )
        from xnobrain.services.conversation_runs import ConversationRunService

        service = ConversationRunService.__new__(ConversationRunService)
        service.learning = learning
        service.get_run = lambda *_: {"status": "completed"}
        with self.assertRaises(ServiceError):
            asyncio.run(service.cancel_run("agent", "session", "run-1"))
        self.assertEqual(calls, [(("agent", "user_stop"), {"run_id": "run-1"})])


class RunCompletionTriggerTests(ReviewRegistryTests):
    def completed(self):
        return {
            "id": "run-1",
            "agent_id": "agent",
            "conversation_id": "session-1",
            "actor_user_id": "owner",
            "actor_tenant_id": "tenant",
            "ownership_context": {"id": "cctx-1", "owner_kind": "personal"},
            "learning_source": {
                "chain_complete": True,
                "snapshot_count": 12,
                "snapshot_digest": "sha256:x",
            },
        }

    def fire(self, turns=10):
        self.service.platform.repository.live_profile_path = lambda agent: self.root
        with (
            patch("xnobrain.integrations.learning.user_turns_after", return_value=turns),
            patch.object(self.service, "run_review") as run,
        ):
            self.service.review_after_run(self.completed())
        return run

    def test_review_runs_only_when_opted_in_and_due(self):
        self.assertEqual(self.fire().call_count, 1)
        self.assertEqual(self.fire(turns=3).call_count, 0)
        self.service.update_settings(
            "agent",
            "personal",
            {"expected_revision": 2, "idempotency_key": "off", "enabled": False},
            self.trusted,
        )
        self.assertEqual(self.fire().call_count, 0)

    def test_review_is_skipped_when_the_feature_flag_is_off(self):
        with patch.dict("os.environ", {"FT_ENABLE_AUTO_SELF_LEARNING": "false"}):
            self.assertEqual(self.fire().call_count, 0)
