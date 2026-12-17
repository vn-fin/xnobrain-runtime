"""Verified market briefing deliverable generator: OOXML .xlsx, PIL .png chart, OOXML .docx (MB-04)."""

from __future__ import annotations

import base64
import hashlib
import io
import zipfile
from decimal import Decimal
from typing import Any
from xml.sax.saxutils import escape

from PIL import Image, ImageDraw, ImageFont

from .market_briefing_validator import BriefingValidationReport

REQUIRED_DELIVERABLE_EXTENSIONS: tuple[str, ...] = (".xlsx", ".png", ".docx")


def _xml_text(value: Any) -> str:
    return escape("" if value is None else str(value), {'"': "&quot;", "'": "&apos;"})


def _col_letter(idx: int) -> str:
    """Convert 1-based column index to Excel column letters (1 -> A)."""
    out = []
    cur = idx
    while cur > 0:
        cur, rem = divmod(cur - 1, 26)
        out.append(chr(ord("A") + rem))
    return "".join(reversed(out))


def _cell_str(ref: str, value: Any) -> str:
    return f'<c r="{ref}" t="inlineStr"><is><t>{_xml_text(value)}</t></is></c>'


def _cell_num(ref: str, value: Decimal | str | int | float, *, formula: str | None = None) -> str:
    if formula:
        return f'<c r="{ref}"><f>{_xml_text(formula)}</f><v>{_xml_text(value)}</v></c>'
    return f'<c r="{ref}"><v>{_xml_text(value)}</v></c>'


def _build_sheet_xml(rows_xml: list[str]) -> bytes:
    body = "\n".join(rows_xml)
    doc = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">\n'
        "  <sheetData>\n"
        f"{body}\n"
        "  </sheetData>\n"
        "</worksheet>\n"
    )
    return doc.encode("utf-8")


def _row_xml(row_num: int, cells: list[str]) -> str:
    return f'    <row r="{row_num}">{"".join(cells)}</row>'


def _render_xlsx(report: BriefingValidationReport) -> bytes:
    """Build OOXML .xlsx containing Market Briefing (live Excel formulas) and Sources sheets."""
    vn = report.indicators.get("vnindex") or {}
    foreign = report.indicators.get("foreign_tickers") or []
    total_fn = report.indicators.get("total_foreign_net") or {}

    sheet1_rows: list[str] = [
        _row_xml(
            1,
            [
                _cell_str("A1", "XNO Market Briefing"),
                _cell_str("B1", "Session Date"),
                _cell_str("C1", report.target_session_date),
                _cell_str("D1", "Snapshot Digest"),
                _cell_str("E1", report.data_snapshot_digest),
                _cell_str("F1", "News Status"),
                _cell_str("G1", report.news_status),
            ],
        ),
        _row_xml(
            2,
            [
                _cell_str("A2", "Indicator"),
                _cell_str("B2", "Value"),
                _cell_str("C2", "Unit"),
                _cell_str("D2", "Formula / Source Note"),
            ],
        ),
        _row_xml(
            3,
            [
                _cell_str("A3", "VNINDEX Close"),
                _cell_num("B3", vn.get("value", "0")),
                _cell_str("C3", vn.get("value_unit", "points")),
                _cell_str("D3", "Verified MCP evidence"),
            ],
        ),
        _row_xml(
            4,
            [
                _cell_str("A4", "VNINDEX Prior Close"),
                _cell_num("B4", vn.get("prior", "0")),
                _cell_str("C4", vn.get("value_unit", "points")),
                _cell_str("D4", "Verified MCP evidence"),
            ],
        ),
        _row_xml(
            5,
            [
                _cell_str("A5", "VNINDEX Change %"),
                _cell_num("B5", vn.get("change_pct", "0"), formula="ROUND(((B3-B4)/B4)*100,2)"),
                _cell_str("C5", "pct"),
                _cell_str("D5", "Live formula: ROUND(((B3-B4)/B4)*100,2)"),
            ],
        ),
        _row_xml(
            6,
            [
                _cell_str("A6", "HOSE Total Liquidity"),
                _cell_num("B6", vn.get("total_val", "0")),
                _cell_str("C6", vn.get("liquidity_unit", "unconfirmed_unit")),
                _cell_str("D6", "Verified MCP evidence"),
            ],
        ),
        _row_xml(
            8,
            [
                _cell_str("A8", "Ticker"),
                _cell_str("B8", "Buy Value"),
                _cell_str("C8", "Sell Value"),
                _cell_str("D8", "Net Value"),
                _cell_str("E8", "Unit"),
            ],
        ),
    ]

    first_ticker_row = 9
    row_idx = first_ticker_row
    sum_buy = Decimal("0")
    sum_sell = Decimal("0")
    sum_net = Decimal("0")
    for item in foreign:
        buy = Decimal(str(item.get("buy_val") or "0"))
        sell = Decimal(str(item.get("sell_val") or "0"))
        net = Decimal(str(item.get("net_val") or (buy - sell)))
        sum_buy += buy
        sum_sell += sell
        sum_net += net
        sheet1_rows.append(
            _row_xml(
                row_idx,
                [
                    _cell_str(f"A{row_idx}", item.get("symbol", "")),
                    _cell_num(f"B{row_idx}", buy),
                    _cell_num(f"C{row_idx}", sell),
                    _cell_num(f"D{row_idx}", net, formula=f"B{row_idx}-C{row_idx}"),
                    _cell_str(f"E{row_idx}", item.get("unit", "")),
                ],
            )
        )
        row_idx += 1
    last_ticker_row = max(first_ticker_row, row_idx - 1)

    total_scope = str(total_fn.get("scope") or "watchlist")
    total_val = str(total_fn.get("value") or str(sum_net))
    total_formula = (
        f"SUM(D{first_ticker_row}:D{last_ticker_row})" if total_scope == "watchlist" else None
    )
    sheet1_rows.append(
        _row_xml(
            row_idx,
            [
                _cell_str(f"A{row_idx}", f"Total Foreign Net ({total_scope})"),
                _cell_num(
                    f"B{row_idx}",
                    sum_buy,
                    formula=f"SUM(B{first_ticker_row}:B{last_ticker_row})",
                ),
                _cell_num(
                    f"C{row_idx}",
                    sum_sell,
                    formula=f"SUM(C{first_ticker_row}:C{last_ticker_row})",
                ),
                _cell_num(f"D{row_idx}", total_val, formula=total_formula),
                _cell_str(f"E{row_idx}", total_fn.get("unit", "")),
            ],
        )
    )
    row_idx += 1
    sheet1_rows.append(
        _row_xml(
            row_idx,
            [
                _cell_str(f"A{row_idx}", "Watchlist Sub-Total (3 Tickers)"),
                _cell_num(
                    f"D{row_idx}",
                    sum_net,
                    formula=f"SUM(D{first_ticker_row}:D{last_ticker_row})",
                ),
                _cell_str(f"E{row_idx}", total_fn.get("unit", "")),
            ],
        )
    )

    sheet2_rows: list[str] = [
        _row_xml(
            1,
            [
                _cell_str("A1", "Tool"),
                _cell_str("B1", "Catalog ID"),
                _cell_str("C1", "Session Date"),
                _cell_str("D1", "Observed At"),
                _cell_str("E1", "Payload SHA-256"),
                _cell_str("F1", "Snapshot Digest"),
            ],
        )
    ]
    for s_idx, ref in enumerate(report.evidence_refs, start=2):
        sheet2_rows.append(
            _row_xml(
                s_idx,
                [
                    _cell_str(f"A{s_idx}", ref.get("tool_name") or ref.get("tool") or ""),
                    _cell_str(f"B{s_idx}", ref.get("catalog_id", "")),
                    _cell_str(f"C{s_idx}", ref.get("session_date") or report.target_session_date),
                    _cell_str(f"D{s_idx}", ref.get("executed_at") or ref.get("observed_at") or ""),
                    _cell_str(f"E{s_idx}", ref.get("payload_sha256", "")),
                    _cell_str(f"F{s_idx}", report.data_snapshot_digest),
                ],
            )
        )
    if report.fallback_notice:
        note_row = len(sheet2_rows) + 1
        sheet2_rows.append(
            _row_xml(
                note_row,
                [
                    _cell_str(f"A{note_row}", "fallback_notice"),
                    _cell_str(f"B{note_row}", report.fallback_notice),
                    _cell_str(f"C{note_row}", report.target_session_date),
                ],
            )
        )

    content_types = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
        b'  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
        b'  <Default Extension="xml" ContentType="application/xml"/>\n'
        b'  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>\n'
        b'  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>\n'
        b'  <Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>\n'
        b"</Types>\n"
    )
    root_rels = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
        b'  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>\n'
        b"</Relationships>\n"
    )
    workbook_xml = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        b'<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        b'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">\n'
        b"  <sheets>\n"
        b'    <sheet name="Market Briefing" sheetId="1" r:id="rId1"/>\n'
        b'    <sheet name="Sources" sheetId="2" r:id="rId2"/>\n'
        b"  </sheets>\n"
        b"</workbook>\n"
    )
    workbook_rels = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
        b'  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>\n'
        b'  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>\n'
        b"</Relationships>\n"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        zf.writestr("xl/worksheets/sheet1.xml", _build_sheet_xml(sheet1_rows))
        zf.writestr("xl/worksheets/sheet2.xml", _build_sheet_xml(sheet2_rows))
    return buf.getvalue()


def _render_chart_png(report: BriefingValidationReport, *, chart_title: str) -> bytes:
    """Render PNG chart using PIL documenting session scope, VN-Index, and foreign ticker flows."""
    width, height = 960, 540
    img = Image.new("RGB", (width, height), (248, 250, 252))
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default()

    vn = report.indicators.get("vnindex") or {}
    foreign = report.indicators.get("foreign_tickers") or []
    total_fn = report.indicators.get("total_foreign_net") or {}

    unit_label = str(total_fn.get("unit") or "unconfirmed_unit")
    scope_label = str(total_fn.get("scope") or "watchlist")
    draw.rectangle([(0, 0), (width, 78)], fill=(15, 23, 42))
    draw.text(
        (28, 18),
        f"{chart_title} | Session {report.target_session_date} | Scope: {scope_label} ({unit_label})",
        fill=(248, 250, 252),
        font=font,
    )
    draw.text(
        (28, 44),
        (
            f"VNINDEX {vn.get('value', 'n/a')} ({vn.get('change_pct', '0')}%) "
            f"| Liq {vn.get('total_val', 'n/a')} {vn.get('liquidity_unit', '')} "
            f"| Total Foreign Net: {total_fn.get('value', 'n/a')} "
            f"| Digest: {report.data_snapshot_digest[:22]}..."
        ),
        fill=(203, 213, 225),
        font=font,
    )

    chart_top, chart_bottom = 110, 445
    chart_left, chart_right = 80, width - 60
    zero_y = 300
    draw.line([(chart_left, zero_y), (chart_right, zero_y)], fill=(100, 116, 139), width=2)

    magnitudes = [Decimal("1")]
    for item in foreign:
        for key in ("buy_val", "sell_val", "net_val"):
            raw = item.get(key)
            if raw is not None:
                magnitudes.append(abs(Decimal(str(raw))))
    max_mag = float(max(magnitudes))

    count = max(1, len(foreign))
    slot_w = (chart_right - chart_left) / count
    pos_h = zero_y - chart_top
    neg_h = chart_bottom - zero_y

    for i, item in enumerate(foreign):
        sym = str(item.get("symbol") or f"T{i + 1}")
        buy = float(item.get("buy_val") or 0)
        sell = float(item.get("sell_val") or 0)
        net = float(item.get("net_val") or 0)
        base_x = chart_left + i * slot_w + 24

        buy_h = int((abs(buy) / max_mag) * (pos_h - 18))
        draw.rectangle(
            [(base_x, zero_y - buy_h), (base_x + 36, zero_y)],
            fill=(16, 185, 129),
        )
        draw.text(
            (base_x, max(chart_top, zero_y - buy_h - 14)),
            f"+{item.get('buy_val')}",
            fill=(6, 95, 70),
            font=font,
        )

        sell_h = int((abs(sell) / max_mag) * (pos_h - 18))
        draw.rectangle(
            [(base_x + 44, zero_y - sell_h), (base_x + 80, zero_y)],
            fill=(244, 63, 94),
        )
        draw.text(
            (base_x + 44, max(chart_top, zero_y - sell_h - 14)),
            f"-{item.get('sell_val')}",
            fill=(159, 18, 57),
            font=font,
        )

        if net >= 0:
            net_h = int((abs(net) / max_mag) * (pos_h - 18))
            draw.rectangle(
                [(base_x + 88, zero_y - net_h), (base_x + 124, zero_y)], fill=(37, 99, 235)
            )
        else:
            net_h = int((abs(net) / max_mag) * (neg_h - 18))
            draw.rectangle(
                [(base_x + 88, zero_y), (base_x + 124, zero_y + net_h)], fill=(234, 88, 12)
            )

        draw.text(
            (base_x + 12, chart_bottom + 14),
            f"{sym}: net {item.get('net_val')} {item.get('unit', '')}",
            fill=(15, 23, 42),
            font=font,
        )

    draw.text(
        (28, height - 30),
        f"Scope: Session {report.target_session_date} verified MCP evidence | News: {report.news_status}",
        fill=(71, 85, 105),
        font=font,
    )

    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def _docx_paragraph(text: str, *, bold: bool = False) -> str:
    rpr = "<w:rPr><w:b/></w:rPr>" if bold else ""
    return f"<w:p><w:r>{rpr}<w:t>{_xml_text(text)}</w:t></w:r></w:p>"


def _render_docx(
    report: BriefingValidationReport,
    chart_png: bytes,
    *,
    narrative: str = "",
) -> bytes:
    """Build OOXML .docx matching the 14 indicators, snapshot digest, sources, and embedded chart."""
    vn = report.indicators.get("vnindex") or {}
    foreign = report.indicators.get("foreign_tickers") or []
    total_fn = report.indicators.get("total_foreign_net") or {}

    paragraphs: list[str] = [
        _docx_paragraph(f"XNO Market Briefing - Session {report.target_session_date}", bold=True),
        _docx_paragraph(
            f"Snapshot Digest: {report.data_snapshot_digest} | Status: {report.status} | News: {report.news_status}"
        ),
    ]
    if report.fallback_notice:
        paragraphs.append(_docx_paragraph(f"Notice: {report.fallback_notice}"))

    paragraphs.extend(
        [
            _docx_paragraph("1. VN-Index & Liquidity (4 Indicators)", bold=True),
            _docx_paragraph(
                f"VNINDEX Close: {vn.get('value')} {vn.get('value_unit')} | "
                f"Prior Close: {vn.get('prior')} {vn.get('value_unit')} | "
                f"Change %: {vn.get('change_pct')}% | "
                f"Total Liquidity: {vn.get('total_val')} {vn.get('liquidity_unit')}"
            ),
            _docx_paragraph("2. Foreign Trading Watchlist & Market Net (10 Indicators)", bold=True),
        ]
    )
    for row in foreign:
        paragraphs.append(
            _docx_paragraph(
                f"{row.get('symbol')}: Buy={row.get('buy_val')}, Sell={row.get('sell_val')}, "
                f"Net={row.get('net_val')} ({row.get('unit')})"
            )
        )
    paragraphs.append(
        _docx_paragraph(
            f"Total Foreign Net ({total_fn.get('scope')}): {total_fn.get('value')} ({total_fn.get('unit')})"
        )
    )
    if narrative.strip():
        paragraphs.append(_docx_paragraph("3. Verified Commentary", bold=True))
        paragraphs.append(_docx_paragraph(narrative.strip()))

    paragraphs.append(_docx_paragraph("4. Embedded Chart & Source Provenance", bold=True))
    drawing_para = (
        "<w:p><w:r><w:drawing>"
        '<wp:inline xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing">'
        '<wp:extent cx="5486400" cy="3086100"/>'
        '<wp:docPr id="1" name="Market Briefing Chart"/>'
        '<a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        '<pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        '<pic:nvPicPr><pic:cNvPr id="0" name="chart1.png"/><pic:cNvPicPr/></pic:nvPicPr>'
        '<pic:blipFill><a:blip r:embed="rIdChart1"/></pic:blipFill>'
        '<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="5486400" cy="3086100"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr>'
        "</pic:pic></a:graphicData></a:graphic></wp:inline>"
        "</w:r></w:p>"
    )
    paragraphs.append(drawing_para)
    for ref in report.evidence_refs:
        tool_label = ref.get("tool_name") or ref.get("tool") or ""
        sess_label = ref.get("session_date") or report.target_session_date
        paragraphs.append(
            _docx_paragraph(
                f"Source {tool_label} ({ref.get('catalog_id', '')}) "
                f"session={sess_label} sha256={ref.get('payload_sha256')}"
            )
        )

    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">\n'
        "  <w:body>\n"
        f"{''.join(paragraphs)}\n"
        "    <w:sectPr/>\n"
        "  </w:body>\n"
        "</w:document>\n"
    ).encode()
    content_types = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
        b'  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
        b'  <Default Extension="xml" ContentType="application/xml"/>\n'
        b'  <Default Extension="png" ContentType="image/png"/>\n'
        b'  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>\n'
        b"</Types>\n"
    )
    root_rels = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
        b'  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>\n'
        b"</Relationships>\n"
    )
    doc_rels = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
        b'  <Relationship Id="rIdChart1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/chart1.png"/>\n'
        b"</Relationships>\n"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("word/document.xml", document_xml)
        zf.writestr("word/_rels/document.xml.rels", doc_rels)
        zf.writestr("word/media/chart1.png", chart_png)
    return buf.getvalue()


def _artifact_record(name: str, media_type: str, content: bytes) -> dict[str, Any]:
    digest = hashlib.sha256(content).hexdigest()
    art_id = f"art_{digest[:16]}"
    return {
        "id": art_id,
        "artifact_id": art_id,
        "name": name,
        "media_type": media_type,
        "size": len(content),
        "sha256": f"sha256:{digest}",
        "content_base64": base64.b64encode(content).decode("ascii"),
        "scope": "workflow_deliverable",
    }


def generate_market_briefing_deliverables(
    report: BriefingValidationReport,
    *,
    narrative: str = "",
    chart_title: str = "Foreign Flows (FPT, VCB, VNM)",
) -> list[dict[str, Any]]:
    """Generate verified .xlsx, .png chart, and .docx deliverables; fail closed if unverified."""
    if (
        report.status != "verified"
        or report.blocking_reasons
        or report.indicator_count < 14
        or not str(report.data_snapshot_digest or "").strip()
    ):
        raise ValueError("briefing_not_verified")

    session = report.target_session_date or "session"
    xlsx_bytes = _render_xlsx(report)
    chart_bytes = _render_chart_png(report, chart_title=chart_title)
    docx_bytes = _render_docx(report, chart_bytes, narrative=narrative)

    return [
        _artifact_record(
            f"market-briefing-{session}.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            xlsx_bytes,
        ),
        _artifact_record(
            f"market-briefing-{session}-foreign-chart.png",
            "image/png",
            chart_bytes,
        ),
        _artifact_record(
            f"market-briefing-{session}.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            docx_bytes,
        ),
    ]
