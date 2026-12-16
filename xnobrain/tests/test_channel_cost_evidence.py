import hashlib
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "export_channel_cost_evidence.py"
_SPEC = importlib.util.spec_from_file_location("export_channel_cost_evidence", _SCRIPT)
exporter = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(exporter)

RUN_ID = "run_" + "a" * 32
OWNERSHIP = {
    "id": "ctx-1",
    "organization_id": "org-1",
    "state": "active",
    "owner_kind": "organization",
    "payer_kind": "organization",
    "schema_version": 1,
}
IDENTITY = {
    "agent_id": "agent-1",
    "conversation_id": "session-1",
    "actor_user_id": "organization:org-1",
    "actor_tenant_id": "organization-org-1",
    "channel_platform": "telegram",
}
BINDING = {
    **OWNERSHIP,
    **IDENTITY,
    "legacy_backfill": False,
    "created_at": "2026-12-01T00:00:00+00:00",
}
CREATED = 1796083200.0  # 2026-12-01T00:00:00Z
RUN = {
    **IDENTITY,
    "id": RUN_ID,
    "mode": "background",
    "status": "completed",
    "ownership_context": OWNERSHIP,
    "created_at": CREATED + 1,
    "started_at": CREATED + 2,
    "ended_at": CREATED + 3,
    "prompt": "private text",
}
EXPECTED = {
    "organization_id": "org-1",
    "agent_id": "agent-1",
    "conversation_id": "session-1",
    "run_id": RUN_ID,
    "started_at": CREATED + 2,
    "ended_at": CREATED + 3,
}


class ChannelCostEvidenceTests(unittest.TestCase):
    def evidence(self, binding=None, run=None):
        return exporter.evidence(
            {**BINDING, **(binding or {})},
            {**RUN, **(run or {})},
            "agent-1",
            "session-1",
            RUN_ID,
        )

    def test_exports_only_accounting_fields(self):
        self.assertEqual(self.evidence(), EXPECTED)

    def test_exports_every_finished_status(self):
        for status in ("completed", "failed", "timed_out", "cancelled"):
            with self.subTest(status):
                self.assertEqual(self.evidence(run={"status": status}), EXPECTED)

    def test_rejects_unproven_runs(self):
        cases = {
            "personal payer": ({"payer_kind": "personal"}, {}),
            "sponsored": ({"sponsor_grant_id": "grant-1"}, {}),
            "other payer": ({"payer_organization_id": "org-2"}, {}),
            "backfilled": ({"legacy_backfill": True}, {}),
            "revoked": ({"state": "revoked"}, {}),
            "member actor": ({}, {"actor_user_id": "user-1"}),
            "other agent": ({}, {"agent_id": "agent-2"}),
            "other run": ({}, {"id": "run_" + "b" * 32}),
            "still running": ({}, {"status": "running"}),
            "timed out without end": ({}, {"status": "timed_out", "ended_at": None}),
            "context mismatch": ({}, {"ownership_context": {**OWNERSHIP, "id": "ctx-2"}}),
            "missing end": ({}, {"ended_at": None}),
            "ends before start": ({}, {"ended_at": CREATED + 1}),
            "run before binding": ({"created_at": "2026-12-02T00:00:00+00:00"}, {}),
        }
        for name, (binding, run) in cases.items():
            with self.subTest(name):
                self.assertIsNone(self.evidence(binding, run))

    def test_reads_profiles_without_following_links(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            profile = root / "agent-1"
            runs = profile / "conversation-runs" / "session-1"
            bindings = profile / ".xnobrain" / "conversation-contexts"
            runs.mkdir(parents=True)
            bindings.mkdir(parents=True)
            digest = hashlib.sha256(b"session-1").hexdigest()
            (bindings / f"{digest}.json").write_text(json.dumps(BINDING))
            (runs / f"{RUN_ID}.json").write_text(json.dumps(RUN))
            (runs / f"run_{'c' * 32}.json").write_text("not json")
            os.symlink(runs / f"{RUN_ID}.json", runs / f"run_{'d' * 32}.json")
            os.symlink(profile, root / "agent-2")

            with exporter.directory(None, *root.parts) as folder:
                self.assertEqual(list(exporter.records(folder)), [EXPECTED])

    def test_reads_dotted_agent_profile_and_rejects_traversal(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            digest = hashlib.sha256(b"session-1").hexdigest()
            for agent in ("sales.v2", "bad..agent"):
                profile = root / agent
                runs = profile / "conversation-runs" / "session-1"
                bindings = profile / ".xnobrain" / "conversation-contexts"
                runs.mkdir(parents=True)
                bindings.mkdir(parents=True)
                (bindings / f"{digest}.json").write_text(json.dumps({**BINDING, "agent_id": agent}))
                (runs / f"{RUN_ID}.json").write_text(json.dumps({**RUN, "agent_id": agent}))

            with exporter.directory(None, *root.parts) as folder:
                self.assertEqual(
                    list(exporter.records(folder)),
                    [{**EXPECTED, "agent_id": "sales.v2"}],
                )


if __name__ == "__main__":
    unittest.main()
