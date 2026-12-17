"""Tests for step-scoped workflow MCP read tools and VN market evidence normalization (ER-02, ER-03)."""

from __future__ import annotations

import json
import unittest
from datetime import date, datetime
from decimal import Decimal
from unittest.mock import patch

import httpx

from xnobrain.integrations.workflow_mcp_tools import (
    WORKFLOW_MCP_TOOLSET,
    DefaultControlMCPTransport,
    WorkerWorkflowMCPCollector,
    WorkflowMCPToolError,
    WorkflowStepMCPScope,
    _execute_scoped_call,
    bind_run,
    canonical_step_mcp_tool_name,
    create_worker_mcp_ipc_channel,
    deserialize_worker_mcp_scope,
    install_tools,
    is_read_only_catalog_tool,
    strip_tools,
    write_worker_mcp_ipc_report,
)
from xnobrain.services.market_briefing_evidence import (
    VN_TZ,
    VietnamTradingCalendar,
    normalize_market_evidence,
)
from xnobrain.services.workflow_delivery_gate import build_invocation_gate


class _FakeTransport:
    def __init__(self, responses: dict[str, dict]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str, dict]] = []

    async def call_tool(self, scope: WorkflowStepMCPScope, tool_name: str, arguments: dict) -> dict:
        self.calls.append((scope.step_id, tool_name, dict(arguments)))
        return dict(self.responses[tool_name])


class _FakeAgent:
    def __init__(self) -> None:
        self.tools = [
            {"type": "function", "function": {"name": "terminal"}},
            {"type": "function", "function": {"name": "mcp_generic_chat_tool"}},
        ]
        self.valid_tool_names = {"terminal", "mcp_generic_chat_tool"}


class WorkflowMCPToolsTests(unittest.IsolatedAsyncioTestCase):
    async def test_index_tool_failure_is_not_empty_evidence(self) -> None:
        name = "vn-latest-index-levels"
        scope = WorkflowStepMCPScope(
            run_id="run",
            attempt=1,
            step_id="index",
            catalog_id="xno-financial-statements",
            grant="mcp_wf_" + "a" * 64,
            allowed_tools=(name,),
            max_rows=50,
            expires_at="2099-01-01T00:00:00Z",
            session_id="test",
            agent_id="reader",
        )
        collector = WorkerWorkflowMCPCollector()
        with (
            patch.dict("os.environ", RUNTIME_CONTROL_URL="http://control"),
            patch("httpx.AsyncClient.post") as post,
        ):
            post.return_value = httpx.Response(
                200,
                json={
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": "private diagnostic"}],
                    }
                },
            )
            args = (scope, DefaultControlMCPTransport(), collector, name, {"index_code": "VNINDEX"})
            failure = await _execute_scoped_call(*args)
            self.assertNotIn("private diagnostic", failure)
            self.assertEqual(json.loads(failure)["error"]["code"], "mcp_tool_execution_failed")
            sent = post.call_args.kwargs["json"]["params"]["arguments"]
            self.assertEqual(sent["symbol"], "VNINDEX")
            self.assertIn("value", sent["fields"])
            self.assertNotIn("index_code", sent)
            post.return_value = httpx.Response(200, json={"result": {"content": []}})
            empty = json.loads(await _execute_scoped_call(*args))
            self.assertTrue(empty["success"])
            self.assertEqual(empty["provenance"]["row_count"], 0)

    async def test_dated_market_fields_and_bounds(self) -> None:
        for name, field in (
            ("vn-market-breadth-by-date", "value"),
            ("vn-daily-foreign-net-value", "net_val"),
        ):
            scope = WorkflowStepMCPScope(
                run_id="run",
                attempt=1,
                step_id="index",
                catalog_id="xno-financial-statements",
                grant="mcp_wf_" + "a" * 64,
                allowed_tools=(name,),
                max_rows=50,
                expires_at="2099-01-01T00:00:00Z",
                session_id="test",
                agent_id="reader",
            )
            with (
                patch.dict("os.environ", RUNTIME_CONTROL_URL="http://control"),
                patch("httpx.AsyncClient.post") as post,
            ):
                post.return_value = httpx.Response(200, json={"result": {"content": []}})
                args = (scope, DefaultControlMCPTransport(), WorkerWorkflowMCPCollector(), name)
                await _execute_scoped_call(*args, {"trade_date": "2026-12-11"})
                sent = post.call_args.kwargs["json"]["params"]["arguments"]
                self.assertIn(field, sent["fields"])
                self.assertEqual(sent["from_date"], "2026-12-11")
                self.assertEqual(sent["to_date"], "2026-12-11")
                await _execute_scoped_call(*args, {"fields": ["symbol"]})
                self.assertEqual(
                    post.call_args.kwargs["json"]["params"]["arguments"]["fields"], ["symbol"]
                )
                bad = await _execute_scoped_call(
                    *args, {"trade_date": "2026-12-11", "from_date": "2026-12-10"}
                )
                self.assertIn("mcp_tool_arguments_invalid", bad)
                self.assertEqual(post.call_count, 2)

    async def test_step_scoped_read_only_execution_and_cross_step_isolation(self) -> None:
        scope = WorkflowStepMCPScope(
            run_id="run_test_1",
            attempt=1,
            step_id="branch_index",
            catalog_id="xno-financial-statements",
            grant="mcp_wf_" + ("a" * 64),
            allowed_tools=("vn-index-levels-by-date",),
            max_rows=50,
            expires_at="2099-01-01T00:00:00Z",
            session_id="team-exec-run_test_1-branch_index",
            agent_id="agent-market",
        )
        transport = _FakeTransport(
            {
                "vn-index-levels-by-date": {
                    "payload_sha256": "sha256:" + ("1" * 64),
                    "rows": [
                        {
                            "index_code": "VNINDEX",
                            "trade_date": "2026-04-17",
                            "close": "1250.50",
                            "prior_close": "1240.00",
                            "total_val": "21500.5",
                            "liquidity_unit": "billion_vnd",
                        }
                    ],
                    "row_count": 1,
                    "truncated": False,
                }
            }
        )
        collector = WorkerWorkflowMCPCollector()
        with bind_run(scope, session_id=scope.session_id, transport=transport, collector=collector):
            fake_agent = _FakeAgent()
            self.assertTrue(install_tools(fake_agent, scope.session_id))
            names = {t["function"]["name"] for t in fake_agent.tools}
            self.assertIn("xno_mcp__vn_index_levels_by_date", names)
            self.assertNotIn("xno_mcp__vn_latest_foreign_trading", names)

            ok_raw = await _execute_scoped_call(
                scope,
                transport,
                collector,
                "vn-index-levels-by-date",
                {"trade_date": "2026-04-17"},
            )
            ok_doc = json.loads(ok_raw)
            self.assertTrue(ok_doc["success"])
            self.assertEqual(ok_doc["provenance"]["tool_name"], "vn-index-levels-by-date")
            self.assertEqual(ok_doc["provenance"]["row_count"], 1)
            self.assertTrue(ok_doc["provenance"]["payload_sha256"].startswith("sha256:"))

            # Cross-step / unlisted tool must be denied locally & recorded in denials.
            denied_raw = await _execute_scoped_call(
                scope,
                transport,
                collector,
                "vn-latest-foreign-trading",
                {"symbol": "FPT"},
            )
            denied_doc = json.loads(denied_raw)
            self.assertFalse(denied_doc["success"])
            self.assertEqual(denied_doc["error"]["code"], "mcp_tool_not_allowed")

            # Over-limit arguments rejected cleanly.
            bad_limit_raw = await _execute_scoped_call(
                scope,
                transport,
                collector,
                "vn-index-levels-by-date",
                {"limit": 500},
            )
            self.assertEqual(
                json.loads(bad_limit_raw)["error"]["code"], "mcp_tool_arguments_invalid"
            )

            # strip_tools cleanly detaches xno_mcp__* when exiting workflow context.
            strip_tools(fake_agent)
            self.assertFalse(
                any(t["function"]["name"].startswith("xno_mcp__") for t in fake_agent.tools)
            )

        self.assertEqual(len(collector.evidence_records()), 1)
        self.assertEqual(len(collector.denials()), 1)

    async def test_expired_grant_and_write_verbs_rejected(self) -> None:
        self.assertFalse(is_read_only_catalog_tool("write-order"))
        self.assertFalse(is_read_only_catalog_tool("send_email"))
        self.assertFalse(is_read_only_catalog_tool("delete_record"))
        self.assertTrue(is_read_only_catalog_tool("vn-index-levels-by-date"))

        expired = WorkflowStepMCPScope(
            run_id="run_exp",
            attempt=1,
            step_id="branch_index",
            grant="mcp_wf_" + ("b" * 64),
            allowed_tools=("vn-index-levels-by-date",),
            expires_at="2020-01-01T00:00:00Z",
            session_id="team-exec-exp",
        )
        collector = WorkerWorkflowMCPCollector()
        res = json.loads(
            await _execute_scoped_call(
                expired,
                _FakeTransport({}),
                collector,
                "vn-index-levels-by-date",
                {},
            )
        )
        self.assertFalse(res["success"])
        self.assertEqual(res["error"]["code"], "mcp_grant_expired")
        self.assertEqual(collector.denials()[0]["reason"], "mcp_grant_expired")

    def test_worker_ipc_mac_round_trip_and_tamper_detection(self) -> None:
        scope = WorkflowStepMCPScope(
            run_id="run_ipc",
            attempt=2,
            step_id="branch_foreign",
            grant="mcp_wf_" + ("c" * 64),
            allowed_tools=("vn-latest-foreign-trading",),
            max_rows=100,
            session_id="team-exec-ipc",
        )
        channel = create_worker_mcp_ipc_channel(scope)
        try:
            parsed_scope = deserialize_worker_mcp_scope(
                channel.scope_env_value(), nonce=channel.nonce
            )
            self.assertEqual(parsed_scope.step_id, "branch_foreign")
            self.assertEqual(parsed_scope.grant, scope.grant)

            collector = WorkerWorkflowMCPCollector()
            collector.record_evidence(
                {
                    "evidence_id": "ev_1",
                    "step_id": "branch_foreign",
                    "tool_name": "vn-latest-foreign-trading",
                    "row_count": 3,
                    "payload_sha256": "sha256:" + ("d" * 64),
                    "rows": [],
                }
            )
            write_worker_mcp_ipc_report(channel.report_path, channel.nonce, parsed_scope, collector)
            report = channel.read_and_validate()
            self.assertEqual(len(report["evidence_records"]), 1)

            # Tamper report file and verify MAC fails closed.
            raw = channel.report_path.read_text(encoding="utf-8")
            channel.report_path.write_text(raw.replace("ev_1", "ev_tampered"), encoding="utf-8")
            with self.assertRaises(WorkflowMCPToolError):
                channel.read_and_validate()
        finally:
            channel.cleanup()

    def test_invocation_gate_blocks_generic_mcp_and_allows_only_step_scoped_tools(self) -> None:
        allowed_name = canonical_step_mcp_tool_name("vn-index-levels-by-date")
        gate = build_invocation_gate(
            run_id="run_gate",
            step_id="branch_index",
            configured_tools=["mcp", "terminal", "execute_code", "send_email", allowed_name],
            is_test_run=True,
            require_result_review=True,
            extra_allowed_tools=[WORKFLOW_MCP_TOOLSET],
            scoped_mcp_tools=[allowed_name],
        )
        self.assertTrue(gate.is_tool_allowed(allowed_name))
        self.assertFalse(gate.is_tool_allowed("xno_mcp__vn_latest_foreign_trading"))
        self.assertFalse(gate.is_tool_allowed("mcp"))
        self.assertFalse(gate.is_tool_allowed("terminal"))
        self.assertFalse(gate.is_tool_allowed("execute_code"))
        self.assertFalse(gate.is_tool_allowed("send_email"))

    def test_invocation_gate_never_passes_catalog_refs_as_hermes_toolsets(self) -> None:
        # UI-built steps declare ``xno-data:<tool>``; Hermes rejects that as a
        # toolset id (invalid_skill_id), so only the scoped grant may expose it.
        allowed_name = canonical_step_mcp_tool_name("xno-data:vn-market-breadth-by-date")
        for is_test_run, require_review in ((True, False), (False, True), (False, False)):
            with self.subTest(is_test_run=is_test_run, require_review=require_review):
                gate = build_invocation_gate(
                    run_id="run_ref",
                    step_id="step-1",
                    configured_tools=["xno-data:vn-market-breadth-by-date", "todo"],
                    is_test_run=is_test_run,
                    require_result_review=require_review,
                    extra_allowed_tools=[WORKFLOW_MCP_TOOLSET],
                    scoped_mcp_tools=[allowed_name],
                    allow_default_test_tools=True,
                )
                self.assertNotIn("xno-data:vn-market-breadth-by-date", gate.allowed_toolsets)
                self.assertIn("todo", gate.allowed_toolsets)
                self.assertIn(WORKFLOW_MCP_TOOLSET, gate.allowed_toolsets)
                self.assertIn("xno-data:vn-market-breadth-by-date", gate.configured_toolsets)
                self.assertTrue(gate.is_tool_allowed(allowed_name))

        unscoped = build_invocation_gate(
            run_id="run_ref",
            step_id="step-1",
            configured_tools=["xno-data:vn-market-breadth-by-date"],
            is_test_run=True,
            require_result_review=False,
            allow_default_test_tools=True,
        )
        self.assertEqual(unscoped.allowed_toolsets, ())
        self.assertTrue(unscoped.deny_all)
        self.assertFalse(unscoped.is_tool_allowed(allowed_name))


class VietnamTradingCalendarAndEvidenceTests(unittest.TestCase):
    def test_vn_trading_calendar_skips_weekends_holidays_and_0730_selects_prior_session(
        self,
    ) -> None:
        cal = VietnamTradingCalendar()
        # Sunday -> prior Friday (2026-04-17)
        sun_morning = datetime(2026, 4, 19, 7, 30, tzinfo=VN_TZ)
        self.assertFalse(cal.is_trading_day(sun_morning.date()))
        self.assertEqual(cal.latest_closed_trading_session(sun_morning), date(2026, 4, 17))

        # Monday 07:30 -> prior Friday (2026-04-17), since 15:00 hasn't closed yet
        mon_morning = datetime(2026, 4, 20, 7, 30, tzinfo=VN_TZ)
        self.assertEqual(cal.latest_closed_trading_session(mon_morning), date(2026, 4, 17))

        # Monday 15:30 -> Monday itself (2026-04-20)
        mon_close = datetime(2026, 4, 20, 15, 30, tzinfo=VN_TZ)
        self.assertEqual(cal.latest_closed_trading_session(mon_close), date(2026, 4, 20))

        # Tet holiday 2026-02-18 (Wednesday) skipped back to 2026-02-13 (Friday)
        self.assertFalse(cal.is_trading_day(date(2026, 2, 18)))
        self.assertEqual(cal.previous_trading_day(date(2026, 2, 18)), date(2026, 2, 13))

        # May 1 International Workers' Day skipped (2026-05-01 is Friday -> 2026-04-30 also holiday -> 2026-04-29)
        self.assertEqual(cal.previous_trading_day(date(2026, 5, 1)), date(2026, 4, 29))

    def test_evidence_normalization_fallback_staleness_units_truncation_and_news_status(
        self,
    ) -> None:
        records = [
            {
                "evidence_id": "ev_primary_empty",
                "step_id": "branch_index",
                "tool_name": "vn-index-levels-by-date",
                "catalog_id": "xno-financial-statements",
                "executed_at": "2026-04-20T00:30:00Z",
                "row_count": 0,
                "truncated": False,
                "payload_sha256": "sha256:" + ("0" * 64),
                "rows": [],
            },
            {
                "evidence_id": "ev_breadth_fallback",
                "step_id": "branch_index",
                "tool_name": "vn-market-breadth-by-date",
                "catalog_id": "xno-financial-statements",
                "executed_at": "2026-04-20T00:30:01Z",
                "row_count": 1,
                "truncated": False,
                "payload_sha256": "sha256:" + ("1" * 64),
                "rows": [
                    {
                        "index_code": "VNINDEX",
                        "trade_date": "2026-04-17",
                        "close": "1250.00",
                        "prior_close": "1240.00",
                        "change_pct": "0.81",
                        "total_val": "21500.00",
                        "unit": "points",
                        "liquidity_unit": "billion_vnd",
                    }
                ],
            },
            {
                "evidence_id": "ev_foreign",
                "step_id": "branch_foreign",
                "tool_name": "vn-latest-foreign-trading",
                "catalog_id": "xno-financial-statements",
                "executed_at": "2026-04-20T00:30:02Z",
                "row_count": 3,
                "truncated": True,
                "payload_sha256": "sha256:" + ("2" * 64),
                "rows": [
                    {
                        "symbol": "FPT",
                        "trade_date": "2026-04-17",
                        "buy_val": "100",
                        "sell_val": "60",
                        "net_val": "40",
                        "unit": "billion_vnd",
                    },
                    {
                        "symbol": "VCB",
                        "trade_date": "2026-04-17",
                        "buy_val": "80",
                        "sell_val": "90",
                        "net_val": "-10",
                    },  # missing unit!
                    {
                        "symbol": "VNM",
                        "trade_date": "2026-04-16",
                        "buy_val": "50",
                        "sell_val": "30",
                        "net_val": "20",
                        "unit": "billion_vnd",
                    },  # stale!
                ],
            },
        ]
        bundle = normalize_market_evidence(
            records,
            target_session_date="2026-04-17",
            authorized_tools=(
                "vn-index-levels-by-date",
                "vn-market-breadth-by-date",
                "vn-latest-foreign-trading",
            ),
        )
        self.assertTrue(bundle.fallback_used)
        self.assertEqual(bundle.fallback_from, "vn-index-levels-by-date")
        self.assertEqual(bundle.fallback_to, "vn-market-breadth-by-date")
        self.assertTrue(bundle.same_source_not_independent)
        self.assertEqual(bundle.vnindex["value"], Decimal("1250.00"))
        self.assertEqual(bundle.vnindex["liquidity_unit"], "billion_VND")
        self.assertEqual(bundle.news_status, "news_source_unconfigured")

        issue_codes = {iss["code"] for iss in bundle.issues}
        self.assertIn("result_truncated", issue_codes)
        self.assertIn("unconfirmed_unit", issue_codes)
        self.assertIn("stale_market_data", issue_codes)
        self.assertIn("branch_session_mismatch", issue_codes)

        # When an authorized news tool is present and returns 0 rows -> news_empty (distinct from unconfigured).
        empty_news = normalize_market_evidence(
            [],
            target_session_date="2026-04-17",
            authorized_tools=("vn-index-levels-by-date", "vn-corporate-news"),
        )
        self.assertEqual(empty_news.news_status, "news_empty")
