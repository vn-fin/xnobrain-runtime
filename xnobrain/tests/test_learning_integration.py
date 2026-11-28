"""Native reviews remain closed until isolation and staging are available."""

import unittest
from pathlib import Path

from xnobrain.integrations.learning import (
    _empty_external_dispatch,
    _path_dispatch,
    _prompt_dispatch,
    install_native_review_guard,
    knowledge_scope,
    snapshot_knowledge,
)


class NativeReviewGuardTests(unittest.TestCase):
    def test_blocks_all_spawn_invocations_and_is_idempotent(self):
        calls = []

        class Agent:
            def _spawn_background_review(self, *args, **kwargs):
                calls.append((args, kwargs))

        install_native_review_guard(Agent)
        guarded = Agent._spawn_background_review
        install_native_review_guard(Agent)
        self.assertIs(Agent._spawn_background_review, guarded)
        agent = Agent()
        agent._spawn_background_review([], review_memory=True)
        agent._spawn_background_review([], focus="explicit")
        self.assertEqual(calls, [])

    def test_missing_native_seam_fails_closed(self):
        with self.assertRaisesRegex(RuntimeError, "guard unavailable"):
            install_native_review_guard(type("Agent", (), {}))


class KnowledgeResolverTests(unittest.TestCase):
    def test_scope_routes_paths_and_restores_nested_context(self):
        resolve = _path_dispatch(lambda: Path("/legacy"), ("memories",))
        self.assertEqual(resolve(), Path("/legacy"))
        with knowledge_scope("/contexts/one"):
            self.assertEqual(resolve(), Path("/contexts/one/knowledge/memories"))
            with knowledge_scope("/contexts/two"):
                self.assertEqual(resolve(), Path("/contexts/two/knowledge/memories"))
            self.assertEqual(resolve(), Path("/contexts/one/knowledge/memories"))
        self.assertEqual(resolve(), Path("/legacy"))

    def test_scoped_index_does_not_use_profile_or_external_roots(self):
        index = _prompt_dispatch(lambda **kwargs: kwargs["skills_dir_override"])
        external = _empty_external_dispatch(lambda: [Path("/legacy/external")])
        with knowledge_scope("/contexts/one"):
            self.assertIsNone(index(skills_dir_override=Path("/legacy/skills")))
            self.assertEqual(external(), [])
        self.assertEqual(external(), [Path("/legacy/external")])

    def test_relative_scope_is_rejected(self):
        with self.assertRaises(ValueError), knowledge_scope("relative"):
            pass


class TranscriptFingerprintTests(unittest.TestCase):
    def test_detects_changes_and_missing_database(self):
        import sqlite3
        import tempfile

        from xnobrain.integrations.learning import read_source_messages, transcript_fingerprint

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(ValueError):
                transcript_fingerprint(root, "session")
            with sqlite3.connect(root / "state.db") as connection:
                connection.execute(
                    "CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, content TEXT)"
                )
                connection.execute(
                    "INSERT INTO messages (session_id, content) VALUES (?, ?)",
                    ("session", "synthetic"),
                )
            count, digest = transcript_fingerprint(root, "session")
            self.assertEqual(count, 1)
            self.assertEqual(
                read_source_messages(root, "session", count, expected_digest=digest),
                [{"content": "synthetic"}],
            )
            with sqlite3.connect(root / "state.db") as connection:
                connection.execute("UPDATE messages SET content = ?", ("changed",))
            self.assertNotEqual(transcript_fingerprint(root, "session")[1], digest)
            with self.assertRaisesRegex(ValueError, "source messages changed"):
                read_source_messages(root, "session", count, expected_digest=digest)


class KnowledgeSnapshotTests(unittest.TestCase):
    def test_snapshot_reads_allowlisted_files_and_rejects_symlinks(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "knowledge"
            memory = root / "memories"
            memory.mkdir(parents=True)
            (memory / "MEMORY.md").write_text("synthetic", encoding="utf-8")
            self.assertEqual(snapshot_knowledge(root), {"memories/MEMORY.md": b"synthetic"})
            (memory / "linked").symlink_to(memory / "MEMORY.md")
            with self.assertRaises(ValueError):
                snapshot_knowledge(root)


class ForegroundWriteGateTests(unittest.TestCase):
    def setUp(self):
        from xnobrain.integrations.learning import (
            install_knowledge_resolvers,
            install_native_review_guard,
        )

        install_native_review_guard()
        install_knowledge_resolvers()

    def test_install_is_idempotent_and_reports_seams(self):
        from unittest.mock import patch

        from tools import write_approval

        from xnobrain.integrations.learning import (
            install_knowledge_resolvers,
            native_seams_installed,
        )

        first = write_approval.evaluate_gate
        self.assertTrue(getattr(first, "_xnobrain_knowledge_resolver", False))
        install_knowledge_resolvers()
        self.assertIs(write_approval.evaluate_gate, first)
        self.assertEqual(native_seams_installed(), (True, True))

        with patch.object(write_approval, "evaluate_gate", lambda *args, **kwargs: None):
            self.assertEqual(native_seams_installed(), (True, False))

    def test_foreground_bound_scope_blocks_memory_and_skill_writes(self):
        import json
        import tempfile

        from tools import memory_tool, write_approval

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = memory_tool.MemoryStore()
            with knowledge_scope(root):
                result = json.loads(
                    memory_tool.memory_tool(
                        action="add",
                        target="user",
                        content="x",
                        store=store,
                    )
                )
                skill_decision = write_approval.evaluate_gate("skills")

            self.assertFalse(result["success"])
            self.assertIn("Agent Learning is on for this agent", result["error"])
            self.assertTrue(skill_decision.blocked)
            self.assertIn("Agent Learning is on for this agent", skill_decision.message)
            self.assertEqual(snapshot_knowledge(root / "knowledge"), {})

    def test_review_scope_allows_writes(self):
        import json
        import tempfile

        from tools import memory_tool, write_approval

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = memory_tool.MemoryStore()
            with knowledge_scope(root, review=True):
                memory_decision = write_approval.evaluate_gate("memory")
                skill_decision = write_approval.evaluate_gate("skills")
                result = json.loads(
                    memory_tool.memory_tool(
                        action="add",
                        target="user",
                        content="x",
                        store=store,
                    )
                )

            self.assertTrue(memory_decision.allow)
            self.assertTrue(skill_decision.allow)
            self.assertTrue(result["success"])
            self.assertIn("memories/USER.md", snapshot_knowledge(root / "knowledge"))

    def test_unbound_scope_preserves_original_gate_behavior(self):
        import tempfile
        from unittest.mock import patch

        from tools import write_approval

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict("os.environ", {"HERMES_HOME": directory}),
        ):
            memory_decision = write_approval.evaluate_gate("memory")
            skill_decision = write_approval.evaluate_gate("skills")

        self.assertTrue(memory_decision.allow)
        self.assertTrue(skill_decision.allow)
