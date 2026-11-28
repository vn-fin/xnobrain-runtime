"""Learning policy persistence and authorization tests with synthetic profiles."""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from xnobrain.repositories.base import RepositoryBase
from xnobrain.services.base import ServiceError
from xnobrain.services.learning import LearningService
from xnobrain.trusted_context import (
    TRUSTED_ORGANIZATION_HEADER,
    TRUSTED_ORGANIZATION_ROLE_HEADER,
    TRUSTED_ORGANIZATION_ROLE_SIGNATURE_HEADER,
    TRUSTED_SIGNATURE_HEADER,
    TRUSTED_SUBJECT_HEADER,
    TRUSTED_TENANT_HEADER,
    from_request,
    organization_role_signature,
    principal_signature,
)


class Repository(RepositoryBase):
    def profile_path(self, agent_id):
        return self.profiles_root / self._id(agent_id)


class LearningFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.repository = Repository(root, root / "profiles")
        (root / "profiles" / "agent").mkdir()
        agents = SimpleNamespace(describe_agent=lambda *args, **kwargs: {})
        self.service = LearningService(SimpleNamespace(repository=self.repository, agents=agents))
        (root / "profiles" / "agent" / ".community-profile-owner.json").write_text(
            json.dumps({"subject": "owner", "tenant_id": "tenant", "organization_id": ""})
        )
        self.trusted = SimpleNamespace(
            subject="owner",
            tenant_id="tenant",
            organization_id="",
            ownership_context={"id": "cctx-1", "owner_kind": "personal"},
        )


class OrganizationLearningTests(LearningFixture):
    BODY = {
        "expected_revision": 1,
        "idempotency_key": "enable-org",
        "enabled": True,
        "memory": {"policy": "require_approval"},
        "skills": {"policy": "require_approval"},
    }
    ORG_ENV = {
        "RUNTIME_WORKSPACE_ID": "ws-org-a",
        "RUNTIME_WORKSPACE_OWNER_KIND": "organization",
        "RUNTIME_WORKSPACE_ORGANIZATION_ID": "org-a",
    }

    def organization(self, role="owner", *, with_ownership=False):
        self.trusted.organization_id = "org-a"
        self.trusted.organization_role = role
        marker = self.repository.profile_path("agent") / ".community-profile-owner.json"
        marker.write_text(
            json.dumps({"subject": "owner", "tenant_id": "tenant", "organization_id": "org-a"})
        )
        self.trusted.ownership_context = (
            {"id": "cctx-a", "owner_kind": "organization", "organization_id": "org-a"}
            if with_ownership
            else None
        )

    def test_organization_capabilities_require_owning_runtime(self):
        capabilities = self.service._capabilities("organization:org-a")
        self.assertFalse(capabilities["available"])
        self.assertIn("organization_workspace_required", capabilities["reasons"])
        self.assertNotIn("organization_context_unsupported", capabilities["reasons"])
        personal = self.service.get_settings("agent", "personal", self.trusted)["capabilities"]
        self.assertNotIn("organization_workspace_required", personal["reasons"])

        seams = "xnobrain.integrations.learning.native_seams_installed"
        with (
            patch(seams, return_value=(True, True)),
            patch.dict(
                "os.environ",
                {**self.ORG_ENV, "FT_ENABLE_AUTO_SELF_LEARNING": "true"},
            ),
        ):
            self.service.review_runner = object()
            self.organization("owner")
            shown = self.service.get_settings("agent", "organization:org-a", self.trusted)
            self.assertTrue(shown["capabilities"]["available"])
            self.assertNotIn("organization_workspace_required", shown["capabilities"]["reasons"])

    def test_organization_role_claim_verification(self):
        token = "role-test-token"

        def request_for(role, sig=None, *, sign_org="org-a", duplicate=False):
            headers = [
                (TRUSTED_SUBJECT_HEADER.encode(), b"owner"),
                (TRUSTED_TENANT_HEADER.encode(), b"tenant"),
                (TRUSTED_ORGANIZATION_HEADER.encode(), b"org-a"),
                (
                    TRUSTED_SIGNATURE_HEADER.encode(),
                    principal_signature(token, "owner", "tenant", "org-a").encode(),
                ),
            ]
            if role is not None:
                headers.append((TRUSTED_ORGANIZATION_ROLE_HEADER.encode(), role.encode()))
                if duplicate:
                    headers.append((TRUSTED_ORGANIZATION_ROLE_HEADER.encode(), role.encode()))
                actual_sig = (
                    sig
                    if sig is not None
                    else organization_role_signature(token, "owner", "tenant", sign_org, role)
                )
                headers.append(
                    (TRUSTED_ORGANIZATION_ROLE_SIGNATURE_HEADER.encode(), actual_sig.encode())
                )
            from starlette.requests import Request

            return Request({"type": "http", "method": "GET", "path": "/", "headers": headers})

        with patch.dict("os.environ", {"RUNTIME_INTERNAL_SERVICE_TOKEN": token}):
            self.assertEqual(from_request(request_for("owner")).organization_role, "owner")
            self.assertEqual(from_request(request_for("admin")).organization_role, "admin")
            self.assertEqual(from_request(request_for("member")).organization_role, "member")
            self.assertEqual(from_request(request_for("owner", sig="bad")).organization_role, "")
            self.assertEqual(
                from_request(request_for("owner", sign_org="org-b")).organization_role, ""
            )
            self.assertEqual(from_request(request_for("superadmin")).organization_role, "")
            self.assertEqual(
                from_request(request_for("owner", duplicate=True)).organization_role, ""
            )

    def test_organization_scope_allow_and_deny(self):
        self.organization("owner")
        with self.assertRaises(ServiceError) as non_owning:
            self.service._scope("agent", "organization:org-a", self.trusted)
        self.assertEqual(
            (non_owning.exception.status, non_owning.exception.code), (403, "learning_forbidden")
        )

        with patch.dict("os.environ", self.ORG_ENV):
            for role in ("owner", "admin"):
                self.organization(role)
                scope = self.service._scope("agent", "organization:org-a", self.trusted)
                self.assertEqual(scope["context_id"], "organization:org-a")
                self.assertEqual(scope["subject"], "")

            for bad_role in ("member", ""):
                self.organization(bad_role)
                with self.assertRaises(ServiceError) as denied:
                    self.service._scope("agent", "organization:org-a", self.trusted)
                self.assertEqual(
                    (denied.exception.status, denied.exception.code), (403, "learning_forbidden")
                )

            self.organization("owner")
            with self.assertRaises(ServiceError) as foreign:
                self.service._scope("agent", "organization:org-b", self.trusted)
            self.assertEqual(
                (foreign.exception.status, foreign.exception.code), (403, "learning_forbidden")
            )

            with self.assertRaises(ServiceError) as personal_denied:
                self.service._scope("agent", "personal", self.trusted)
            self.assertEqual(
                (personal_denied.exception.status, personal_denied.exception.code),
                (403, "learning_forbidden"),
            )

    def test_organization_enable_approve_and_undo_happy_path(self):
        from xnobrain.repositories.learning import digest
        from xnobrain.services.learning_commits import LearningCommits

        self.repository.live_profile_path = self.repository.profile_path
        org_ctx = {
            "id": "cctx-a",
            "owner_kind": "organization",
            "organization_id": "org-a",
            "payer_kind": "organization",
            "state": "active",
            "actor_user_id": "owner",
            "actor_tenant_id": "tenant",
        }
        snap = "sha256:" + "0" * 64
        self.repository.get_conversation_context = lambda _profile, _sid: org_ctx
        self.repository.get_conversation_run = lambda _aid, _sid, _rid: {
            "id": "run-1",
            "agent_id": "agent",
            "conversation_id": "sess-1",
            "status": "completed",
            "actor_user_id": "owner",
            "actor_tenant_id": "tenant",
            "ownership_context": org_ctx,
            "learning_source": {
                "origin": "verified_first_party_conversation",
                "audience": "internal",
                "chain_complete": True,
                "snapshot_digest": snap,
            },
        }
        self.platform_skills = SimpleNamespace(
            writer_lock=lambda _agent_id: __import__("contextlib").nullcontext()
        )
        self.service.platform = SimpleNamespace(
            repository=self.repository,
            agents=self.service.platform.agents,
            skill_optimizations=self.platform_skills,
        )
        self.service.commits = LearningCommits(self.service)
        with patch.dict("os.environ", self.ORG_ENV):
            self.organization("owner")
            enabled = self.service.update_settings(
                "agent", "organization:org-a", dict(self.BODY), self.trusted
            )
            self.assertTrue(enabled["settings"]["enabled"])
            scope = self.service._scope("agent", "organization:org-a", self.trusted)
            root = self.service.store.scope_root("agent", scope)
            pid = "lp_" + "1" * 32
            content = {"memories/MEMORY.md": "b3JnIHJ1bGUgb25lCg=="}
            baseline = {"memories/MEMORY.md": None}
            checks = [{"check_id": "mandatory-safety", "result": "pass"}]
            record = {
                "id": pid,
                "review_id": "lr_none",
                "schema_version": 1,
                "revision": 1,
                "agent_id": "agent",
                "context_id": "organization:org-a",
                "subsystem": "memory",
                "status": "pending_review",
                "created_at": "2026-11-28T00:00:00Z",
                "settings_revision": enabled["settings"]["revision"],
                "candidate_digest": digest(content),
                "baseline_manifest_digest": digest(baseline),
                "checks": checks,
                "checks_digest": digest(checks),
                "risk": "low",
                "review_reasons": [],
                "auto_apply_eligible": True,
                "source_session_id": "sess-1",
                "source_run_id": "run-1",
                "snapshot_digest": "sha256:" + "0" * 64,
            }
            self.service.store.write(root / "proposals" / pid / "record.json", record)
            self.service.store.write(
                root / "proposals" / pid / "candidate.json",
                {"files": content, "baseline": baseline, "diff": {}},
            )
            approved = self.service.proposals.approve(
                "agent",
                "organization:org-a",
                pid,
                {
                    "expected_revision": 1,
                    "candidate_digest": record["candidate_digest"],
                    "checks_digest": record["checks_digest"],
                    "baseline_manifest_digest": record["baseline_manifest_digest"],
                    "idempotency_key": "approve-org-1",
                },
                self.trusted,
            )
            self.assertEqual(approved["status"], "applied")
            self.assertEqual(
                (root / "knowledge" / "memories" / "MEMORY.md").read_text(encoding="utf-8"),
                "org rule one\n",
            )
            undone = self.service.proposals.undo(
                "agent",
                "organization:org-a",
                pid,
                {
                    "expected_revision": approved["revision"],
                    "expected_applied_manifest_digest": approved["applied_manifest_digest"],
                    "idempotency_key": "undo-org-1",
                },
                self.trusted,
            )
            self.assertEqual(undone["status"], "undone")
            self.assertFalse((root / "knowledge" / "memories" / "MEMORY.md").exists())

    def test_review_after_run_reaches_organization_review(self):
        self.repository.live_profile_path = self.repository.profile_path
        profile = self.repository.profile_path("agent")
        db = sqlite3.connect(profile / "state.db")
        db.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT)")
        for idx in range(10):
            db.execute("INSERT INTO messages (session_id, role) VALUES (?, 'user')", ("sess-org",))
        db.commit()
        db.close()

        reached = []
        with patch.dict("os.environ", {**self.ORG_ENV, "FT_ENABLE_AUTO_SELF_LEARNING": "true"}):
            self.organization("owner")
            self.service.update_settings(
                "agent", "organization:org-a", dict(self.BODY), self.trusted
            )
            self.service.reviews = SimpleNamespace(
                source_watermark=lambda *_args: 0,
                trigger=lambda agent_id, scope, req: {
                    "id": "lr_org_1",
                    "status": "running",
                    "agent_id": agent_id,
                    "scope": scope,
                    **req,
                },
                _release=lambda _rid: None,
            )

            def fake_run_review(agent_id, scope, review):
                reached.append((agent_id, scope, review))
                return "no_op", None

            self.service.run_review = fake_run_review
            self.service.review_after_run(
                {
                    "id": "run-org-1",
                    "agent_id": "agent",
                    "conversation_id": "sess-org",
                    "actor_user_id": "owner",
                    "actor_tenant_id": "tenant",
                    "ownership_context": {
                        "id": "cctx-a",
                        "owner_kind": "organization",
                        "organization_id": "org-a",
                        "payer_kind": "organization",
                    },
                    "learning_source": {
                        "chain_complete": True,
                        "snapshot_count": 0,
                        "snapshot_digest": "sha256:" + "a" * 64,
                    },
                }
            )
        self.assertEqual(len(reached), 1)
        self.assertEqual(reached[0][1]["context_id"], "organization:org-a")
        self.assertEqual(reached[0][1]["subject"], "")

    def test_organization_knowledge_resolvers_isolate_from_personal_and_native(self):
        from agent import skill_utils
        from tools import memory_tool, skills_tool

        from xnobrain.integrations.learning import install_knowledge_resolvers, knowledge_scope

        install_knowledge_resolvers()
        self.repository.live_profile_path = self.repository.profile_path
        personal_scope = self.service._scope("agent", "personal", self.trusted)
        personal_root = self.service.store.scope_root("agent", personal_scope)
        with patch.dict("os.environ", {**self.ORG_ENV, "FT_ENABLE_AUTO_SELF_LEARNING": "true"}):
            self.organization("owner", with_ownership=True)
            self.service.update_settings(
                "agent", "organization:org-a", dict(self.BODY), self.trusted
            )
            binding = self.service.knowledge_binding(
                "agent", self.trusted.ownership_context, self.trusted
            )
        self.assertIsNotNone(binding)
        self.assertNotEqual(binding.root, personal_root)
        profile = self.repository.profile_path("agent")
        with knowledge_scope(binding.root):
            mem_dir = Path(memory_tool.get_memory_dir())
            skills_dir = Path(skills_tool._skills_dir())
            util_skills_dir = Path(skill_utils.get_skills_dir())
        self.assertEqual(mem_dir, binding.root / "knowledge" / "memories")
        self.assertEqual(skills_dir, binding.root / "knowledge" / "skills" / "custom")
        self.assertEqual(util_skills_dir, binding.root / "knowledge" / "skills" / "custom")
        self.assertFalse(str(mem_dir).startswith(str(personal_root)))
        self.assertNotEqual(mem_dir, profile / "memories")


class LearningSettingsTests(LearningFixture):
    def test_settings_are_disabled_and_persist_idempotently(self):
        self.assertFalse(
            self.service.get_settings("agent", "personal", self.trusted)["settings"]["enabled"]
        )
        body = {
            "expected_revision": 1,
            "idempotency_key": "request-1",
            "enabled": True,
            "memory": {"policy": "require_approval"},
            "skills": {"policy": "require_approval"},
        }
        result = self.service.update_settings("agent", "personal", body, self.trusted)
        self.assertEqual(result["settings"]["revision"], 2)
        self.assertEqual(
            result, self.service.update_settings("agent", "personal", body, self.trusted)
        )
        with self.assertRaises(ServiceError) as conflict:
            self.service.update_settings(
                "agent", "personal", {**body, "enabled": False}, self.trusted
            )
        self.assertEqual(conflict.exception.code, "idempotency_conflict")

    def test_manager_and_exact_context_are_required(self):
        self.trusted.subject = "other"
        with self.assertRaises(ServiceError) as forbidden:
            self.service.get_settings("agent", "personal", self.trusted)
        self.assertEqual(forbidden.exception.code, "learning_forbidden")
        self.trusted.subject = "owner"
        self.trusted.ownership_context = {
            "id": "cctx-2",
            "owner_kind": "organization",
            "organization_id": "other",
        }
        with self.assertRaises(ServiceError):
            self.service.get_settings("agent", "personal", self.trusted)

    def test_automatic_cannot_be_enabled_before_release_gates(self):
        with self.assertRaises(ServiceError) as unavailable:
            self.service.update_settings(
                "agent",
                "personal",
                {
                    "expected_revision": 1,
                    "idempotency_key": "automatic",
                    "enabled": True,
                },
                self.trusted,
            )
        self.assertEqual(unavailable.exception.code, "learning_capability_unavailable")

    def test_ordinary_agent_without_marker_is_allowed_in_personal(self):
        (self.repository.profile_path("agent") / ".community-profile-owner.json").unlink()
        self.assertEqual(
            self.service.get_settings("agent", "personal", self.trusted)["settings"]["revision"], 1
        )
        self.trusted.subject = ""
        with self.assertRaises(ServiceError) as anonymous:
            self.service.get_settings("agent", "personal", self.trusted)
        self.assertEqual(anonymous.exception.status, 401)

    def test_organization_context_requires_control_verification(self):
        (self.repository.profile_path("agent") / ".community-profile-owner.json").unlink()
        self.trusted.organization_id = "org-a"
        with self.assertRaises(ServiceError) as unverified:
            self.service._scope("agent", "organization:org-a", self.trusted)
        self.assertEqual(unverified.exception.code, "learning_forbidden")

    def test_capabilities_are_computed_from_the_real_seams(self):
        seams = "xnobrain.integrations.learning.native_seams_installed"
        with (
            patch(seams, return_value=(True, True)),
            patch.dict("os.environ", {"FT_ENABLE_AUTO_SELF_LEARNING": "true"}),
        ):
            self.service.review_runner = object()
            caps = self.service.get_settings("agent", "personal", self.trusted)["capabilities"]
            self.assertTrue(caps["available"])
            self.assertTrue(caps["context_isolation_available"])
            self.assertEqual(caps["reasons"], ["automatic_safety_gates_pending"])
            self.service.review_runner = None
            caps = self.service._capabilities()
            self.assertFalse(caps["available"])
            self.assertIn("review_runner_unavailable", caps["reasons"])
            self.service.review_runner = object()
            with patch.dict("os.environ", {"FT_ENABLE_AUTO_SELF_LEARNING": "false"}):
                self.assertIn("feature_disabled", self.service._capabilities()["reasons"])
        with (
            patch(seams, return_value=(False, False)),
            patch.dict("os.environ", {"FT_ENABLE_AUTO_SELF_LEARNING": "true"}),
        ):
            caps = self.service._capabilities()
            self.assertFalse(caps["context_isolation_available"])
            self.assertIn("native_review_guard_unavailable", caps["reasons"])

    def test_conversations_share_canonical_personal_namespace(self):
        first = self.service._scope("agent", "personal", self.trusted)
        self.trusted.ownership_context = {"id": "cctx-2", "owner_kind": "personal"}
        self.assertEqual(first, self.service._scope("agent", "personal", self.trusted))

    def test_organization_must_match_verified_principal(self):
        self.trusted.organization_id = "org-a"
        self.trusted.organization_role = "owner"
        marker = self.repository.profile_path("agent") / ".community-profile-owner.json"
        marker.write_text(
            json.dumps({"subject": "owner", "tenant_id": "tenant", "organization_id": "org-a"})
        )
        self.trusted.ownership_context = {
            "id": "cctx-a",
            "owner_kind": "organization",
            "organization_id": "org-a",
        }
        with patch.dict(
            "os.environ",
            {
                "RUNTIME_WORKSPACE_ID": "ws-org-a",
                "RUNTIME_WORKSPACE_OWNER_KIND": "organization",
                "RUNTIME_WORKSPACE_ORGANIZATION_ID": "org-a",
            },
        ):
            first = self.service._scope("agent", "organization:org-a", self.trusted)
            self.trusted.ownership_context["id"] = "cctx-b"
            self.assertEqual(
                first, self.service._scope("agent", "organization:org-a", self.trusted)
            )
            with self.assertRaises(ServiceError):
                self.service._scope("agent", "organization:org-b", self.trusted)

    def test_candidate_rejects_credentials_before_native_scanner(self):
        from xnobrain.services.learning_safety import check_candidates

        with self.assertRaises(ServiceError) as blocked:
            check_candidates("memory", {"memories/MEMORY.md": b"Bearer abcdefghijklmnopqrstuvwxyz"})
        self.assertEqual(blocked.exception.code, "safety_blocked")

    def test_candidate_rejects_path_escape_and_executable(self):
        from xnobrain.services.learning_safety import check_candidates

        for target in ("../MEMORY.md", "skills/custom/demo/scripts/run.sh"):
            with self.subTest(target=target), self.assertRaises(ServiceError) as blocked:
                check_candidates("skills", {target: b"safe text"})
            self.assertEqual(blocked.exception.code, "protected_target")

    def test_candidate_does_not_exceed_native_scanner_coverage(self):
        from xnobrain.services.learning_safety import check_candidates

        with self.assertRaises(ServiceError) as blocked:
            check_candidates("memory", {"memories/MEMORY.md": b"x" * 65537})
        self.assertEqual(blocked.exception.code, "learning_payload_too_large")


class LearningContextBindingTests(LearningFixture):
    """One namespace per Agent and context; native paths stay when learning is off."""

    def enable(self, context="personal", revision=1, key="enable"):
        return self.service.update_settings(
            "agent",
            context,
            {
                "expected_revision": revision,
                "idempotency_key": key,
                "enabled": True,
                "memory": {"policy": "require_approval"},
                "skills": {"policy": "require_approval"},
            },
            self.trusted,
        )

    def bind(self, context):
        with patch.dict("os.environ", {"FT_ENABLE_AUTO_SELF_LEARNING": "true"}):
            return self.service.knowledge_binding("agent", context, self.trusted)

    def test_conversations_in_one_context_share_one_root_others_never(self):
        personal = {"id": "cctx-1", "owner_kind": "personal"}
        scope = self.service._scope("agent", "personal", self.trusted)
        root = self.service.store.scope_root("agent", scope)
        self.trusted.ownership_context = {"id": "cctx-2", "owner_kind": "personal"}
        again = self.service._scope("agent", "personal", self.trusted)
        self.assertEqual(root, self.service.store.scope_root("agent", again))
        self.assertNotIn("cctx", json.dumps(scope))
        self.assertEqual(self.service.context_id_of(personal), "personal")
        org_scope = {**scope, "context_id": "organization:org-a", "subject": ""}
        other_org = {**org_scope, "context_id": "organization:org-b"}
        roots = {
            self.service.store.scope_root("agent", item)
            for item in (scope, org_scope, other_org, {**scope, "subject": "someone"})
        }
        self.assertEqual(len(roots), 4)

    def test_never_enabled_or_disabled_agent_keeps_native_paths(self):
        context = {"id": "cctx-1", "owner_kind": "personal"}
        profile = self.repository.profile_path("agent")
        self.assertIsNone(self.bind(context))
        self.assertFalse((profile / ".xnobrain").exists())
        self.enable()
        binding = self.bind(context)
        self.assertTrue(str(binding.root).startswith(str(profile)))
        self.service.update_settings(
            "agent",
            "personal",
            {"expected_revision": 2, "idempotency_key": "disable", "enabled": False},
            self.trusted,
        )
        self.assertIsNone(self.bind(context))

    def test_binding_requires_feature_flag(self):
        self.enable()
        with patch.dict("os.environ", {"FT_ENABLE_AUTO_SELF_LEARNING": "false"}):
            self.assertIsNone(
                self.service.knowledge_binding(
                    "agent", {"id": "cctx-1", "owner_kind": "personal"}, self.trusted
                )
            )
