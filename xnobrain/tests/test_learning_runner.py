"""Learning review runner: routing, token reservation and independent usage receipts.

Every path is a temp dir and every model/transport call is stubbed.
"""

import asyncio
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from xnobrain.services.learning_runner import LearningReviewRunner
from xnobrain.tests.test_learning_reviews import source
from xnobrain.tests.test_learning_staging import StagingTests

ENV = {
    "RUNTIME_LLM_API_KEY_FILE": "",
    "FT_ENABLE_AUTO_SELF_LEARNING": "true",
    "RUNTIME_ACCOUNTING_MODE": "router",
    "RUNTIME_LLM_API_KEY": "test-router-key",
}
USAGE = {"input_tokens": 1000, "output_tokens": 200, "cache_read_tokens": 300, "api_calls": 2}


class RunnerTests(StagingTests):
    def setUp(self):
        super().setUp()  # temp profile tree, flag on, learning enabled
        env = patch.dict("os.environ", ENV)
        env.start()
        self.addCleanup(env.stop)
        # Nothing may ever touch real agent data.
        self.assertTrue(str(self.root).startswith(tempfile.gettempdir()))
        self.assertNotIn("/opt/data", str(self.root))
        self.service.platform.agents.describe_agent = lambda *a, **k: {
            "config": {"model": "cx/model-a"}
        }
        self.calls = []
        self.context_tokens = 200000
        self.service.review_runner = LearningReviewRunner(
            self.service,
            executor=self.execute,
            bounds=lambda model: {"context_tokens": self.context_tokens},
            messages_of=lambda review: [{"role": "user", "content": "I like short answers"}],
            heartbeat_seconds=0.01,
        )
        self.behavior = self.learn

    # -- stub transport ---------------------------------------------------
    def execute(self, request):
        from xnobrain.integrations.accounting_context import current_accounting

        accounting = current_accounting()
        self.calls.append((request, accounting))
        self.behavior(request)

    def learn(self, request):
        from tools import memory_tool

        directory = memory_tool.get_memory_dir()
        if not str(directory).startswith(str(self.root / ".proposal-review-")):
            raise AssertionError("knowledge scope is not bound to staging")
        (directory / "MEMORY.md").write_text("likes tea\nprefers short answers\n")
        request.usage.update(USAGE)
        request.grounded = {"memory"}

    def receipts(self):
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return sorted((self.root / "usage" / day).glob("*.json"))

    def receipt(self):
        (path,) = self.receipts()
        return self.service.store.read(path)

    def run_one(self, number=5):
        review = self.reviews.trigger("agent", self.scope, source(number))
        return self.service.run_review("agent", self.scope, review)

    def set_limits(self, **limits):
        settings = self.service.store.read(self.root / "settings.json")
        settings["limits"].update(limits)
        self.service.store.write(self.root / "settings.json", settings)

    # -- routing ----------------------------------------------------------
    def test_model_headers_and_payer_match_a_foreground_run(self):
        done, _ = self.run_one()
        self.assertEqual(done["status"], "completed")
        ((request, accounting),) = self.calls
        self.assertEqual(request.model, "cx/model-a")
        self.assertEqual(accounting["binding"]["user_key"], "test-router-key")
        self.assertEqual(accounting["binding"]["context_id"], "personal")
        self.assertEqual(
            accounting["headers"],
            {
                "X-GoRouter-Agent-Id": "agent",
                "X-GoRouter-Conversation-Id": "session-1",
                "X-GoRouter-Run-Id": done["id"],
                "X-GoRouter-Parent-Run-Id": "run-1",
            },
        )
        self.assertGreaterEqual(request.max_iterations, 1)
        self.assertLessEqual(request.max_iterations, 16)

    def test_unavailable_payer_fails_closed_without_a_call(self):
        with patch.dict("os.environ", {"RUNTIME_LLM_API_KEY": ""}):
            done, _ = self.run_one()
        self.assertEqual(done["reason_code"], "budget_enforcement_unavailable")
        self.assertEqual((self.calls, self.receipts()), ([], []))

    def test_disabled_flag_or_unknown_model_never_calls(self):
        review = self.reviews.trigger("agent", self.scope, source(5))
        with patch.dict("os.environ", {"FT_ENABLE_AUTO_SELF_LEARNING": "false"}):
            done, _ = self.service.run_review("agent", self.scope, review)
        self.assertEqual(done["reason_code"], "review_runner_unavailable")
        self.service.platform.agents.describe_agent = lambda *a, **k: {
            "config": {"model": "my-blend"}
        }
        done, _ = self.run_one(6)
        self.assertEqual(done["reason_code"], "learning_capability_unavailable")
        self.assertEqual((self.calls, self.receipts()), ([], []))

    # -- reservation ------------------------------------------------------
    def test_reservation_refused_over_the_cap(self):
        self.set_limits(max_tokens_per_review=1000, max_tokens_per_day=1000)
        done, _ = self.run_one()
        self.assertEqual(done["status"], "budget_exhausted")
        self.assertEqual(done["reason_code"], "learning_budget_exhausted")
        self.assertEqual((self.calls, self.receipts()), ([], []))

    def test_daily_cap_counts_settled_usage_without_double_counting(self):
        self.set_limits(max_tokens_per_review=10000, max_tokens_per_day=12000)
        first, _ = self.run_one()
        self.assertEqual(first["status"], "completed")
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        # Actual usage (1230 observed: cache reads weigh 0.1) replaced the reservation; it is counted once.
        self.assertEqual(self.service.store.day_tokens(self.root, day), 1230)
        self.assertEqual(self.receipt()["counted_tokens"], 1230)
        self.behavior = lambda request: request.usage.update(input_tokens=11000)
        second, _ = self.run_one(6)
        self.assertEqual(second["status"], "no_op")
        self.assertEqual(self.service.store.day_tokens(self.root, day), 12230)
        third, _ = self.run_one(7)
        self.assertEqual(third["reason_code"], "learning_budget_exhausted")
        self.assertEqual(len(self.calls), 2)

    def test_cache_reads_count_at_a_tenth_rounded_up(self):
        self.behavior = lambda request: request.usage.update(
            input_tokens=19045,
            output_tokens=2282,
            cache_read_tokens=96128,
            api_calls=7,
        )
        done, _ = self.run_one()
        receipt = self.receipt()
        self.assertEqual(done["status"], "no_op")
        self.assertEqual(receipt["counted_tokens"], 19045 + 2282 + 9613)  # 30,940
        self.assertEqual(receipt["usage"]["cache_read_tokens"], 96128)  # raw counter kept
        self.assertEqual(receipt["weights"], {"cache_read_tokens": 0.1})

    def test_unknown_bounds_or_price_fail_closed(self):
        self.context_tokens = 0
        done, _ = self.run_one()
        self.assertEqual(done["reason_code"], "budget_enforcement_unavailable")
        self.context_tokens = 200000
        self.set_limits(max_cost_usd_per_day=1.0)
        done, _ = self.run_one(6)
        self.assertEqual(done["reason_code"], "budget_enforcement_unavailable")
        self.assertEqual((self.calls, self.receipts()), ([], []))

    # -- receipts ---------------------------------------------------------
    def test_receipt_is_written_once_and_independent_of_the_conversation_db(self):
        done, _ = self.run_one()
        receipt = self.receipt()
        self.assertEqual(receipt["state"], "settled")
        self.assertEqual(receipt["review_id"], done["id"])
        self.assertEqual(receipt["measurement"], "observed")
        self.assertIsNone(receipt["cost_usd"])  # unknown price is not zero
        self.assertEqual(receipt["usage"]["reasoning_tokens"], 0)
        self.assertNotIn("test-router-key", repr(receipt))
        self.assertFalse((self.repository.profile_path("agent") / "state.db").exists())

    def test_failure_settles_observed_usage(self):
        def fail(request):
            request.usage.update(USAGE)
            raise RuntimeError("provider down")

        self.behavior = fail
        done, _ = self.run_one()
        self.assertEqual((done["status"], done["reason_code"]), ("failed", "review_failed"))
        receipt = self.receipt()
        self.assertEqual((receipt["state"], receipt["counted_tokens"]), ("failed", 1230))
        self.assertFalse((self.root / "proposals").exists())

    def test_unreported_usage_keeps_the_reservation_estimated(self):
        self.behavior = lambda request: None
        self.run_one()
        receipt = self.receipt()
        self.assertEqual(receipt["measurement"], "estimated")
        self.assertEqual(receipt["counted_tokens"], receipt["reserved_tokens"])

    def test_cancel_during_the_call_settles_and_stages_nothing(self):
        review = self.reviews.trigger("agent", self.scope, source(5))

        def cancel(request):
            request.usage.update(USAGE)
            self.reviews.cancel("agent", self.scope, review["id"])

        self.behavior = cancel
        done, _ = self.service.run_review("agent", self.scope, review)
        self.assertNotEqual(done["status"], "completed")
        self.assertFalse((self.root / "proposals").exists())
        self.assertEqual(len(self.receipts()), 1)
        self.assertEqual(self.receipt()["counted_tokens"], 1230)

    def test_task_cancellation_releases_the_receipt(self):
        def interrupted(request):
            raise asyncio.CancelledError

        self.behavior = interrupted
        review = self.reviews.trigger("agent", self.scope, source(5))
        with self.assertRaises(asyncio.CancelledError):
            self.service.run_review("agent", self.scope, review)
        receipt = self.receipt()
        self.assertEqual(receipt["state"], "cancelled")  # started, nothing reported
        self.assertEqual(receipt["measurement"], "estimated")
        self.assertEqual(list(self.root.glob(".proposal-review-*")), [])

    def test_heartbeat_extends_the_lease_during_a_long_call(self):
        review = self.reviews.trigger("agent", self.scope, source(5))
        before = review["lease_expires_at"]
        times = iter(range(1, 1000))
        self.reviews.clock = lambda: before - 100 + next(times)

        def slow(request):
            import time

            time.sleep(0.1)

        self.behavior = slow
        self.service.run_review("agent", self.scope, review)
        record = self.reviews._read(self.root, review["id"])
        self.assertGreater(record["lease_expires_at"], before + 1)
        self.assertEqual(self.receipt()["state"], "settled")

    def test_runner_passes_watermarks_and_grounded_through(self):
        registry = self.reviews._registry(self.root)
        registry["source_watermarks"]["session-1"] = {"memory": 2, "skills": 4}
        self.reviews._save_registry(self.root, registry)
        seen = {}

        def capture(request):
            seen["reviewed"] = dict(request.reviewed)
            self.learn(request)
            request.grounded = set()

        self.behavior = capture
        done, _ = self.run_one()
        self.assertEqual(seen["reviewed"], {"memory": 2, "skills": 4})
        self.assertEqual(done["status"], "no_op")
        self.assertEqual(done["reason_code"], "nothing_learned")
        self.assertFalse((self.root / "proposals").exists())


for _name in dir(StagingTests):  # reuse only the fixture, not the staging tests
    if _name.startswith("test_"):
        setattr(RunnerTests, _name, None)


class NativeExecutorTests(unittest.TestCase):
    def test_usage_is_collected_and_the_iteration_bound_is_restored(self):
        from agent import background_review

        from xnobrain.integrations.learning import knowledge_scope, native_review_executor
        from xnobrain.services.learning_runner import ReviewRequest

        seen = {}

        class Agent:
            def __init__(self, **kwargs):
                seen["kwargs"] = kwargs

        def spawn(parent, messages, **kwargs):
            def target():
                seen["iterations"] = background_review._REVIEW_MAX_ITERATIONS
                parent._session_db.record_auxiliary_usage(
                    "s", input_tokens=10, output_tokens=5, api_call_count=1
                )

            return target, "prompt"

        before = background_review._REVIEW_MAX_ITERATIONS
        request = ReviewRequest("lr_1", "agent", "cx/m", [], 3, 4096)
        with (
            patch("run_agent.AIAgent", Agent),
            patch.object(background_review, "spawn_background_review_thread", spawn),
            patch.dict("os.environ", {"RUNTIME_LLM_API_KEY": "k"}),
            knowledge_scope("/fixture", review=True),
        ):
            native_review_executor(request)
        self.assertEqual(seen["iterations"], 3)
        self.assertEqual(background_review._REVIEW_MAX_ITERATIONS, before)
        self.assertEqual(seen["kwargs"]["model"], "cx/m")
        self.assertEqual(request.usage["input_tokens"], 10)
        self.assertEqual(request.usage["api_calls"], 1)

    def test_notes_are_read_from_the_forks_final_reply(self):
        from agent import background_review

        from xnobrain.integrations.learning import knowledge_scope, native_review_executor
        from xnobrain.services.learning_runner import ReviewRequest

        class Agent:
            def __init__(self, **kwargs):
                pass

        def spawn(parent, messages, **kwargs):
            def target():
                fork = [
                    {"role": "user", "content": "old"},
                    {"role": "user", "content": "prompt"},
                    {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
                    {"role": "assistant", "content": "ok\nMEMORY_NOTE: Dùng độ C."},
                ]
                background_review.summarize_background_review_actions(fork, messages[:1])

            return target, "prompt"

        before = background_review.summarize_background_review_actions
        request = ReviewRequest(
            "lr_1",
            "agent",
            "cx/m",
            [
                {"role": "user", "content": "old preference"},
                {"role": "user", "content": "Please always use Celsius"},
            ],
            3,
            4096,
            trigger="memory",
            reviewed={"memory": 1, "skills": 0},
        )
        seen = {}

        class CapturingAgent(Agent):
            def __init__(self, **kwargs):
                seen["agent"] = self

        def spawn_with_evidence(parent, messages, **kwargs):
            seen["prompt_suffix"] = parent._MEMORY_REVIEW_PROMPT

            def target():
                fork = [
                    {"role": "user", "content": "old"},
                    {"role": "user", "content": "prompt"},
                    {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
                    {
                        "role": "assistant",
                        "content": (
                            "ok\nMEMORY_NOTE: Dùng độ C.\n"
                            'MEMORY_EVIDENCE: "Please always use Celsius"'
                        ),
                    },
                ]
                background_review.summarize_background_review_actions(fork, messages[:1])

            return target, "prompt"

        with (
            patch("run_agent.AIAgent", CapturingAgent),
            patch.object(background_review, "spawn_background_review_thread", spawn_with_evidence),
            patch.dict("os.environ", {"RUNTIME_LLM_API_KEY": "k"}),
            knowledge_scope("/fixture", review=True),
        ):
            native_review_executor(request)
        self.assertEqual(request.notes, {"memory": "Dùng độ C."})
        self.assertEqual(request.grounded, {"memory"})
        self.assertIn('"Please always use Celsius"', seen["prompt_suffix"])
        self.assertNotIn("old preference", seen["prompt_suffix"])
        self.assertIs(background_review.summarize_background_review_actions, before)


if __name__ == "__main__":
    unittest.main()
