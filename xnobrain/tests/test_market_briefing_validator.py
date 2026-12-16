"""Tests for deterministic Decimal 14-indicator market briefing validation (MB-02)."""

from __future__ import annotations

import json
import unittest
from decimal import Decimal

from xnobrain.services.market_briefing_evidence import normalize_market_evidence
from xnobrain.services.market_briefing_validator import (
    validate_briefing_output,
    validate_market_briefing,
)


def _valid_evidence_records(*, news_authorized: bool = False) -> list[dict]:
    records = [
        {
            "evidence_id": "ev_idx",
            "step_id": "branch_index",
            "tool_name": "vn-index-levels-by-date",
            "catalog_id": "xno-financial-statements",
            "executed_at": "2026-04-20T00:30:00Z",
            "row_count": 1,
            "truncated": False,
            "payload_sha256": "sha256:" + ("1" * 64),
            "rows": [
                {
                    "index_code": "VNINDEX",
                    "trade_date": "2026-04-17",
                    "close": "1252.40",
                    "prior_close": "1240.00",
                    "change_pct": "1.00",
                    "total_val": "21500.50",
                    "unit": "points",
                    "liquidity_unit": "billion_vnd",
                }
            ],
        },
        {
            "evidence_id": "ev_fgn",
            "step_id": "branch_foreign",
            "tool_name": "vn-latest-foreign-trading",
            "catalog_id": "xno-financial-statements",
            "executed_at": "2026-04-20T00:30:01Z",
            "row_count": 3,
            "truncated": False,
            "payload_sha256": "sha256:" + ("2" * 64),
            "rows": [
                {
                    "symbol": "FPT",
                    "trade_date": "2026-04-17",
                    "buy_val": "120.50",
                    "sell_val": "80.25",
                    "net_val": "40.25",
                    "unit": "billion_vnd",
                },
                {
                    "symbol": "VCB",
                    "trade_date": "2026-04-17",
                    "buy_val": "90.00",
                    "sell_val": "110.00",
                    "net_val": "-20.00",
                    "unit": "billion_vnd",
                },
                {
                    "symbol": "VNM",
                    "trade_date": "2026-04-17",
                    "buy_val": "65.10",
                    "sell_val": "45.00",
                    "net_val": "20.10",
                    "unit": "billion_vnd",
                },
            ],
        },
    ]
    if news_authorized:
        records.append(
            {
                "evidence_id": "ev_news",
                "step_id": "branch_news",
                "tool_name": "vn-corporate-news",
                "catalog_id": "xno-financial-statements",
                "executed_at": "2026-04-20T00:30:02Z",
                "row_count": 0,
                "truncated": False,
                "payload_sha256": "sha256:" + ("3" * 64),
                "rows": [],
            }
        )
    return records


def _valid_claimed() -> dict:
    return {
        "vnindex": {
            "value": "1252.40",
            "prior": "1240.00",
            "change_pct": "1.00",
            "total_val": "21500.50",
        },
        "foreign_tickers": [
            {"symbol": "FPT", "buy_val": "120.50", "sell_val": "80.25", "net_val": "40.25"},
            {"symbol": "VCB", "buy_val": "90.00", "sell_val": "110.00", "net_val": "-20.00"},
            {"symbol": "VNM", "buy_val": "65.10", "sell_val": "45.00", "net_val": "20.10"},
        ],
        "total_foreign_net": "40.35",
    }


class MarketBriefingValidatorTests(unittest.TestCase):
    def test_toolbox_dated_ticker_rows_are_not_market_totals(self):
        rows = [
            {
                "tool_name": "vn-market-breadth-by-date",
                "rows": [
                    {
                        "time": "2026-12-11T08:05:00Z",
                        "symbol": "VNINDEX",
                        "value": 1660.1,
                        "prior": 1672.03,
                        "total_val": 0,
                    }
                ],
            },
            {
                "tool_name": "vn-daily-foreign-net-value",
                "rows": [
                    {
                        "bucket_time": "2026-12-11T00:00:00Z",
                        "symbol": "HPG",
                        "last_buy_val": 0,
                        "last_sell_val": 0,
                        "net_val": 0,
                    }
                ],
            },
        ]
        bundle = normalize_market_evidence(
            rows, target_session_date="2026-12-11", required_tickers=["HPG"]
        )
        self.assertEqual(bundle.foreign_tickers[0]["buy_val"], Decimal(0))
        self.assertEqual(bundle.foreign_tickers[0]["net_val"], Decimal(0))
        self.assertFalse(bundle.foreign_tickers[0]["unit_confirmed"])
        self.assertIsNone(bundle.total_foreign_net)
        self.assertEqual(bundle.vnindex["total_val"], Decimal(0))
        stale = normalize_market_evidence(
            rows, target_session_date="2026-12-14", required_tickers=["HPG"]
        )
        self.assertFalse(stale.foreign_tickers)
        self.assertFalse(stale.vnindex)
        self.assertIn("stale_market_data", {err["code"] for err in stale.issues})

    def test_exact_14_indicators_pass_with_deterministic_digest(self) -> None:
        bundle = normalize_market_evidence(
            _valid_evidence_records(),
            target_session_date="2026-04-17",
            authorized_tools=("vn-index-levels-by-date", "vn-latest-foreign-trading"),
        )
        rep = validate_market_briefing(
            _valid_claimed(),
            bundle,
            narrative="VN-Index tang 1.00% len 1252.40 diem.",
        )
        self.assertEqual(rep.status, "verified", rep.blocking_reasons)
        self.assertEqual(rep.indicator_count, 14)
        self.assertEqual(rep.blocking_reasons, [])
        self.assertEqual(rep.news_status, "news_source_unconfigured")
        self.assertTrue(rep.data_snapshot_digest.startswith("sha256:"))

        # Repeat produces identical deterministic digest.
        rep2 = validate_market_briefing(_valid_claimed(), bundle)
        self.assertEqual(rep.data_snapshot_digest, rep2.data_snapshot_digest)

    def test_arithmetic_tolerance_pass_and_exceed_fail(self) -> None:
        bundle = normalize_market_evidence(
            _valid_evidence_records(news_authorized=True),
            target_session_date="2026-04-17",
            authorized_tools=(
                "vn-index-levels-by-date",
                "vn-latest-foreign-trading",
                "vn-corporate-news",
            ),
        )
        within = _valid_claimed()
        within["total_foreign_net"] = "40.36"  # +0.01 rounding delta -> passes
        rep_ok = validate_market_briefing(within, bundle, tolerance=Decimal("0.01"))
        self.assertEqual(rep_ok.status, "verified")
        self.assertEqual(rep_ok.news_status, "news_empty")

        exceeds = _valid_claimed()
        exceeds["total_foreign_net"] = "40.40"  # +0.05 > 0.01 -> blocked
        rep_bad = validate_market_briefing(exceeds, bundle, tolerance=Decimal("0.01"))
        self.assertEqual(rep_bad.status, "blocked")
        self.assertIn("arithmetic_mismatch", {b["code"] for b in rep_bad.blocking_reasons})

    def test_blocks_divide_by_zero_cli_leak_missing_ticker_unconfirmed_unit_stale_truncated(
        self,
    ) -> None:
        records = _valid_evidence_records()
        # Inject zero prior_close, unconfirmed unit on FPT, stale date, truncated flag, and missing VNM
        records[0]["rows"][0]["prior_close"] = "0"
        records[0]["rows"][0]["liquidity_unit"] = ""
        records[1]["truncated"] = True
        records[1]["rows"][0].pop("unit")
        records[1]["rows"][1]["trade_date"] = "2026-04-16"
        records[1]["rows"] = records[1]["rows"][:2]  # drop VNM

        bundle = normalize_market_evidence(
            records,
            target_session_date="2026-04-17",
            authorized_tools=("vn-index-levels-by-date", "vn-latest-foreign-trading"),
        )
        claimed = _valid_claimed()
        claimed["vnindex"]["prior"] = "0"
        rep = validate_market_briefing(
            claimed,
            bundle,
            narrative="⚠ Warning: raw banner leaked into final text",
        )
        self.assertEqual(rep.status, "blocked")
        codes = {b["code"] for b in rep.blocking_reasons}
        self.assertTrue(
            {
                "cli_warning_in_briefing",
                "divide_by_zero",
                "unconfirmed_unit",
                "stale_market_data",
                "result_truncated",
                "missing_source_evidence",
            }
            <= codes,
            codes,
        )


class RunValidationTests(unittest.TestCase):
    def test_final_output_requires_complete_claims_and_granted_evidence(self):
        records = _valid_evidence_records(news_authorized=True)
        grants = {
            r["step_id"]: {"allowed_tools": [r["tool_name"]], "catalog_id": r["catalog_id"]}
            for r in records
        }

        def check(payload, session="2026-04-17"):
            return validate_briefing_output(json.dumps(payload), records, grants, session)

        valid = _valid_claimed()
        self.assertEqual(check(valid)["status"], "verified")
        for date in ("", "2026-04-18", "2026-04-16", "2026-04-20"):
            self.assertEqual(check(valid, date)["status"], "blocked")
        for key in valid["vnindex"]:
            incomplete = _valid_claimed()
            del incomplete["vnindex"][key]
            self.assertEqual(check(incomplete)["status"], "blocked")
        for key in ("buy_val", "sell_val", "net_val"):
            incomplete = _valid_claimed()
            del incomplete["foreign_tickers"][1][key]
            self.assertEqual(check(incomplete)["status"], "blocked")
        bad = _valid_claimed()
        bad["total_foreign_net"] = "999"
        self.assertEqual(check(bad)["status"], "blocked")
        self.assertEqual(check({**valid, "total_foreign_net": None})["status"], "blocked")
        records[0]["rows"][0]["liquidity_unit"] = "shares"
        self.assertEqual(check(valid)["status"], "blocked")
        records[0]["rows"][0]["liquidity_unit"] = "billion_vnd"
        records[1]["truncated"] = True
        self.assertEqual(check(valid)["status"], "blocked")
        records[1]["truncated"] = False
        grants["branch_foreign"]["max_rows"] = 2
        self.assertEqual(check(valid)["status"], "blocked")
        grants["branch_foreign"]["max_rows"] = 3
        records.pop()
        self.assertEqual(check(valid)["news_status"], "news_source_unconfigured")
        records[1]["step_id"] = "branch_index"
        self.assertEqual(check(valid)["blocking_reasons"][0]["code"], "invalid_step_evidence")
