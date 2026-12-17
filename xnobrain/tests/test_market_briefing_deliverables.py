"""Unit tests for verified market briefing deliverables: OOXML .xlsx, PIL .png chart, OOXML .docx (MB-04)."""

from __future__ import annotations

import base64
import hashlib
import io
import unittest
import xml.etree.ElementTree as ET
import zipfile

from PIL import Image

from xnobrain.services.market_briefing_deliverables import (
    generate_market_briefing_deliverables,
)
from xnobrain.services.market_briefing_evidence import normalize_market_evidence
from xnobrain.services.market_briefing_validator import (
    BriefingValidationReport,
    validate_market_briefing,
)


def _sample_verified_report() -> BriefingValidationReport:
    bundle = normalize_market_evidence(
        [
            {
                "evidence_id": "ev_idx_1",
                "step_id": "branch_index",
                "tool_name": "vn-index-levels-by-date",
                "catalog_id": "xno-financial-statements",
                "executed_at": "2026-04-17T08:00:00Z",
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
                "evidence_id": "ev_fgn_1",
                "step_id": "branch_foreign",
                "tool_name": "vn-latest-foreign-trading",
                "catalog_id": "xno-financial-statements",
                "executed_at": "2026-04-17T08:01:00Z",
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
                        "buy_val": "95.00",
                        "sell_val": "115.00",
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
        ],
        target_session_date="2026-04-17",
        authorized_tools=("vn-index-levels-by-date", "vn-latest-foreign-trading"),
    )
    claimed = {
        "vnindex": {
            "value": "1252.40",
            "prior": "1240.00",
            "change_pct": "1.00",
            "total_val": "21500.50",
        },
        "foreign_tickers": [
            {"symbol": "FPT", "buy_val": "120.50", "sell_val": "80.25", "net_val": "40.25"},
            {"symbol": "VCB", "buy_val": "95.00", "sell_val": "115.00", "net_val": "-20.00"},
            {"symbol": "VNM", "buy_val": "65.10", "sell_val": "45.00", "net_val": "20.10"},
        ],
        "total_foreign_net": "40.35",
    }
    report = validate_market_briefing(claimed, bundle)
    assert report.status == "verified"
    return report


class MarketBriefingDeliverablesTests(unittest.TestCase):
    def test_verified_report_generates_matching_xlsx_png_docx(self) -> None:
        report = _sample_verified_report()
        artifacts = generate_market_briefing_deliverables(
            report,
            narrative="Thanh khoan duy tri on dinh voi dong von ngoai mua rong FPT va VNM.",
        )
        self.assertEqual(len(artifacts), 3)
        by_ext = {}
        for item in artifacts:
            raw = base64.b64decode(item["content_base64"])
            self.assertEqual(item["size"], len(raw))
            self.assertEqual(item["sha256"], "sha256:" + hashlib.sha256(raw).hexdigest())
            ext = "." + item["name"].rsplit(".", 1)[-1].lower()
            by_ext[ext] = (item, raw)

        self.assertEqual(set(by_ext.keys()), {".xlsx", ".png", ".docx"})

        # 1) Verify .xlsx formulas, 14 indicator values, and Sources sheet
        xlsx_raw = by_ext[".xlsx"][1]
        with zipfile.ZipFile(io.BytesIO(xlsx_raw), "r") as zf:
            workbook_xml = zf.read("xl/workbook.xml").decode("utf-8")
            self.assertIn("Market Briefing", workbook_xml)
            self.assertIn("Sources", workbook_xml)

            sheet1_xml = zf.read("xl/worksheets/sheet1.xml")
            root1 = ET.fromstring(sheet1_xml)
            ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
            formulas = [el.text for el in root1.findall(".//s:f", ns)]
            self.assertIn("ROUND(((B3-B4)/B4)*100,2)", formulas)
            self.assertIn("B9-C9", formulas)
            self.assertIn("B10-C10", formulas)
            self.assertIn("B11-C11", formulas)
            self.assertIn("SUM(D9:D11)", formulas)

            sheet1_text = sheet1_xml.decode("utf-8")
            for expected_val in (
                "1252.4",
                "1240",
                "21500.5",
                "120.5",
                "80.25",
                "40.25",
                "95",
                "115",
                "-20",
                "65.1",
                "45",
                "20.1",
                "40.35",
                report.data_snapshot_digest,
            ):
                self.assertIn(expected_val, sheet1_text)

            sources_text = zf.read("xl/worksheets/sheet2.xml").decode("utf-8")
            self.assertIn("vn-index-levels-by-date", sources_text)
            self.assertIn("vn-latest-foreign-trading", sources_text)
            self.assertIn("sha256:" + ("1" * 64), sources_text)
            self.assertIn(report.data_snapshot_digest, sources_text)

        # 2) Verify .png image dimensions and format
        png_raw = by_ext[".png"][1]
        with Image.open(io.BytesIO(png_raw)) as img:
            self.assertEqual(img.format, "PNG")
            self.assertEqual(img.size, (960, 540))

        # 3) Verify .docx indicators, session scope, digest, citations, and embedded chart
        docx_raw = by_ext[".docx"][1]
        with zipfile.ZipFile(io.BytesIO(docx_raw), "r") as zf:
            doc_xml = zf.read("word/document.xml").decode("utf-8")
            for expected_token in (
                "2026-04-17",
                report.data_snapshot_digest,
                "1252.4",
                "21500.5",
                "FPT",
                "40.25",
                "VCB",
                "-20",
                "VNM",
                "20.1",
                "40.35",
                "vn-index-levels-by-date",
                "rIdChart1",
            ):
                self.assertIn(expected_token, doc_xml)
            self.assertEqual(zf.read("word/media/chart1.png"), png_raw)

    def test_blocked_or_incomplete_report_fails_closed(self) -> None:
        report = _sample_verified_report()
        blocked = BriefingValidationReport(
            status="blocked",
            target_session_date=report.target_session_date,
            indicator_count=report.indicator_count,
            indicators=report.indicators,
            blocking_reasons=[{"code": "arithmetic_mismatch", "field": "vnindex.change_pct"}],
            evidence_refs=report.evidence_refs,
            data_snapshot_digest=report.data_snapshot_digest,
        )
        with self.assertRaises(ValueError) as ctx:
            generate_market_briefing_deliverables(blocked)
        self.assertIn("briefing_not_verified", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
