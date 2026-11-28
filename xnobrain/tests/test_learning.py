"""Learning policy persistence and authorization tests with synthetic profiles."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from xnobrain.repositories.base import RepositoryBase
from xnobrain.services.base import ServiceError
from xnobrain.services.learning import LearningService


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


class OrganizationFailClosedTests(LearningFixture):
    BODY = {
        "expected_revision": 1,
        "idempotency_key": "enable-org",
        "enabled": True,
        "memory": {"policy": "require_approval"},
        "skills": {"policy": "require_approval"},
    }

    def organization(self):
        self.trusted.organization_id = "org-a"
        marker = self.repository.profile_path("agent") / ".community-profile-owner.json"
        marker.write_text(
            json.dumps({"subject": "owner", "tenant_id": "tenant", "organization_id": "org-a"})
        )
        self.trusted.ownership_context = {
            "id": "cctx-a",
            "owner_kind": "organization",
            "organization_id": "org-a",
        }

    def test_organization_capabilities_are_unavailable_and_personal_is_unchanged(self):
        capabilities = self.service._capabilities("organization:org-a")
        self.assertFalse(capabilities["available"])
        self.assertIn("organization_context_unsupported", capabilities["reasons"])
        personal = self.service.get_settings("agent", "personal", self.trusted)["capabilities"]
        self.assertNotIn("organization_context_unsupported", personal["reasons"])
        self.organization()
        shown = self.service.get_settings("agent", "organization:org-a", self.trusted)
        self.assertFalse(shown["capabilities"]["available"])
        self.assertIn("organization_context_unsupported", shown["capabilities"]["reasons"])

    def test_enabling_in_an_organization_context_is_rejected(self):
        self.organization()
        with self.assertRaises(ServiceError) as denied:
            self.service.update_settings(
                "agent", "organization:org-a", dict(self.BODY), self.trusted
            )
        self.assertEqual(
            (denied.exception.status, denied.exception.code), (409, "learning_context_unsupported")
        )
        disabled = {**self.BODY, "enabled": False, "idempotency_key": "off"}
        self.service.update_settings("agent", "organization:org-a", disabled, self.trusted)

    def test_personal_enable_still_works(self):
        result = self.service.update_settings("agent", "personal", dict(self.BODY), self.trusted)
        self.assertTrue(result["settings"]["enabled"])

    def test_approving_in_an_organization_context_is_rejected(self):
        self.organization()
        with self.assertRaises(ServiceError) as denied:
            self.service.proposals.approve(
                "agent", "organization:org-a", "lp_" + "0" * 32, {}, self.trusted
            )
        self.assertEqual(denied.exception.code, "learning_context_unsupported")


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
        marker = self.repository.profile_path("agent") / ".community-profile-owner.json"
        marker.write_text(
            json.dumps({"subject": "owner", "tenant_id": "tenant", "organization_id": "org-a"})
        )
        self.trusted.ownership_context = {
            "id": "cctx-a",
            "owner_kind": "organization",
            "organization_id": "org-a",
        }
        first = self.service._scope("agent", "organization:org-a", self.trusted)
        self.trusted.ownership_context["id"] = "cctx-b"
        self.assertEqual(first, self.service._scope("agent", "organization:org-a", self.trusted))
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
        self.assertIsNone(
            self.service.knowledge_binding(
                "agent", {"id": "cctx-1", "owner_kind": "personal"}, self.trusted
            )
        )
