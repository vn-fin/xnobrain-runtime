"""Deterministic Decimal validation for 14 market briefing indicators and provenance (MB-02)."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from .market_briefing_evidence import MarketEvidenceBundle

DEFAULT_TOLERANCE = Decimal("0.01")
_CLI_LEAK_RE = re.compile(
    r"(\u26a0|Auto-repaired tool name|DeprecationWarning|UserWarning|WARNING:\s)",
    re.IGNORECASE,
)


def _dec(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() else None
    text = str(raw).strip().replace(",", "")
    if not text:
        return None
    try:
        val = Decimal(text)
    except InvalidOperation:
        return None
    return val if val.is_finite() else None


def _fmt_dec(val: Decimal) -> str:
    return format(val.normalize(), "f") if val != 0 else "0"


@dataclass
class BriefingValidationReport:
    """Validation outcome gating approval submission and deliverable generation."""

    status: str  # "verified" | "blocked"
    target_session_date: str
    indicator_count: int
    indicators: dict[str, Any] = field(default_factory=dict)
    blocking_reasons: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    evidence_refs: list[dict[str, Any]] = field(default_factory=list)
    fallback_used: bool = False
    fallback_notice: str | None = None
    news_status: str = "news_source_unconfigured"
    data_snapshot_digest: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "target_session_date": self.target_session_date,
            "indicator_count": self.indicator_count,
            "indicators": self.indicators,
            "blocking_reasons": list(self.blocking_reasons),
            "warnings": list(self.warnings),
            "evidence_refs": list(self.evidence_refs),
            "fallback_used": self.fallback_used,
            "fallback_notice": self.fallback_notice,
            "news_status": self.news_status,
            "data_snapshot_digest": self.data_snapshot_digest,
        }


def validate_market_briefing(
    claimed: Mapping[str, Any],
    bundle: MarketEvidenceBundle,
    *,
    required_tickers: Sequence[str] = ("FPT", "VCB", "VNM"),
    tolerance: Decimal = DEFAULT_TOLERANCE,
    narrative: str = "",
) -> BriefingValidationReport:
    """Verify 4 + 9 + 1 market briefing indicators using pure Decimal math against MCP evidence."""
    blocking: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    normalized_indicators: dict[str, Any] = {}

    def block(code: str, field_name: str, message: str, **extra: Any) -> None:
        item = {"code": code, "field": field_name, "message": message}
        item.update(extra)
        blocking.append(item)

    def check_diff(
        field_name: str, a: Decimal, b: Decimal, code: str = "arithmetic_mismatch"
    ) -> bool:
        diff = abs(a - b)
        if diff > tolerance:
            block(
                code,
                field_name,
                f"{field_name}: claimed {a} differs from expected {b} (diff {diff} > tolerance {tolerance})",
                claimed=str(a),
                expected=str(b),
                diff=str(diff),
            )
            return False
        return True

    if narrative and _CLI_LEAK_RE.search(narrative):
        block(
            "cli_warning_in_briefing",
            "narrative",
            "Briefing text contains unsanitized CLI warning output",
        )

    if not bundle.evidence_refs:
        block(
            "missing_source_evidence",
            "evidence_refs",
            "No MCP tool evidence records were captured for this run",
        )

    for issue in bundle.issues:
        sev = str(issue.get("severity") or "error").lower()
        entry = {
            "code": str(issue.get("code") or "evidence_error"),
            "field": str(issue.get("field") or "evidence"),
            "message": str(issue.get("message") or "Evidence validation failure"),
        }
        if sev == "warning":
            warnings.append(entry)
        else:
            blocking.append(entry)

    if bundle.fallback_used:
        warnings.append(
            {
                "code": "same_source_not_independent",
                "field": "vnindex",
                "message": (
                    f"Fallback used from {bundle.fallback_from} to {bundle.fallback_to} "
                    "(same upstream XNO Data source, not independent verification)"
                ),
            }
        )

    if bundle.news_status == "news_error":
        block(
            "news_tool_failed",
            "news",
            "Authorized news tool failed during briefing collection",
        )

    # --- Group A: 4 VN-Index & liquidity indicators ---
    claimed_vn = claimed.get("vnindex") if isinstance(claimed.get("vnindex"), Mapping) else {}
    ev_vn = bundle.vnindex if isinstance(bundle.vnindex, Mapping) else {}

    v_close = _dec(claimed_vn.get("value") if "value" in claimed_vn else ev_vn.get("value"))
    v_prior = _dec(claimed_vn.get("prior") if "prior" in claimed_vn else ev_vn.get("prior"))
    v_chg = _dec(
        claimed_vn.get("change_pct") if "change_pct" in claimed_vn else ev_vn.get("change_pct")
    )
    v_liq = _dec(
        claimed_vn.get("total_val") if "total_val" in claimed_vn else ev_vn.get("total_val")
    )

    ev_close = _dec(ev_vn.get("value"))
    ev_prior = _dec(ev_vn.get("prior"))
    ev_liq = _dec(ev_vn.get("total_val"))

    if not ev_vn or ev_close is None or ev_prior is None or ev_liq is None:
        block(
            "missing_source_evidence",
            "vnindex",
            "VN-Index close, prior_close, or liquidity evidence is missing",
        )
    else:
        if not ev_vn.get("value_unit_confirmed", False):
            block("unconfirmed_unit", "vnindex.value", "VN-Index point unit is unconfirmed")
        if not ev_vn.get("liquidity_unit_confirmed", False):
            block("unconfirmed_unit", "vnindex.total_val", "VN-Index liquidity unit is unconfirmed")

    for name, cval, eval_ in (
        ("vnindex.value", v_close, ev_close),
        ("vnindex.prior", v_prior, ev_prior),
        ("vnindex.total_val", v_liq, ev_liq),
    ):
        if cval is None:
            block("missing_indicator", name, f"Indicator {name} is missing")
        elif eval_ is not None:
            check_diff(name, cval, eval_, code="source_value_mismatch")

    if v_close is not None and v_prior is not None:
        if v_prior == 0:
            block("divide_by_zero", "vnindex.change_pct", "VN-Index prior_close cannot be zero")
        else:
            expected_chg = (((v_close - v_prior) / v_prior) * Decimal("100")).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            if v_chg is None:
                v_chg = expected_chg
            else:
                # Recompute against exact formula unrounded as well to stay fair within tolerance.
                exact_chg = ((v_close - v_prior) / v_prior) * Decimal("100")
                if abs(v_chg - exact_chg) > tolerance and abs(v_chg - expected_chg) > tolerance:
                    block(
                        "arithmetic_mismatch",
                        "vnindex.change_pct",
                        f"vnindex.change_pct {v_chg} != recomputed {expected_chg}",
                        claimed=str(v_chg),
                        expected=str(expected_chg),
                    )
    elif v_chg is None:
        block("missing_indicator", "vnindex.change_pct", "VN-Index change_pct is missing")

    normalized_indicators["vnindex"] = {
        "value": _fmt_dec(v_close) if v_close is not None else None,
        "prior": _fmt_dec(v_prior) if v_prior is not None else None,
        "change_pct": _fmt_dec(v_chg) if v_chg is not None else None,
        "total_val": _fmt_dec(v_liq) if v_liq is not None else None,
        "value_unit": ev_vn.get("value_unit", "points"),
        "liquidity_unit": ev_vn.get("liquidity_unit", "unconfirmed_unit"),
    }

    # --- Group B: 9 Foreign trading indicators (3 tickers x buy/sell/net) ---
    claimed_foreign_raw = claimed.get("foreign_tickers") or []
    claimed_by_sym: dict[str, Mapping[str, Any]] = {}
    if isinstance(claimed_foreign_raw, Mapping):
        for k, v in claimed_foreign_raw.items():
            if isinstance(v, Mapping):
                claimed_by_sym[str(k).strip().upper()] = v
    elif isinstance(claimed_foreign_raw, Sequence):
        for item in claimed_foreign_raw:
            if isinstance(item, Mapping):
                sym = str(item.get("symbol") or item.get("ticker") or "").strip().upper()
                if sym:
                    claimed_by_sym[sym] = item

    ev_by_sym = {
        str(row.get("symbol") or "").strip().upper(): row
        for row in bundle.foreign_tickers
        if isinstance(row, Mapping)
    }

    watchlist_net_sum = Decimal("0")
    watchlist_complete = True
    normalized_foreign: list[dict[str, Any]] = []
    foreign_units: set[str] = set()

    for raw_sym in required_tickers:
        sym = str(raw_sym).strip().upper()
        ev_row = ev_by_sym.get(sym)
        cl_row = claimed_by_sym.get(sym, {})
        if not ev_row:
            watchlist_complete = False
            block(
                "missing_source_evidence",
                f"foreign.{sym}",
                f"Missing foreign trading evidence for required ticker {sym}",
            )
            continue
        if not ev_row.get("unit_confirmed", False):
            block(
                "unconfirmed_unit",
                f"foreign.{sym}",
                f"Unconfirmed monetary unit for foreign trading ticker {sym}",
            )
        else:
            foreign_units.add(str(ev_row.get("unit")))

        c_buy = _dec(cl_row.get("buy_val") if "buy_val" in cl_row else ev_row.get("buy_val"))
        c_sell = _dec(cl_row.get("sell_val") if "sell_val" in cl_row else ev_row.get("sell_val"))
        c_net = _dec(cl_row.get("net_val") if "net_val" in cl_row else ev_row.get("net_val"))

        e_buy = _dec(ev_row.get("buy_val"))
        e_sell = _dec(ev_row.get("sell_val"))
        e_net = _dec(ev_row.get("net_val"))

        for fname, cv, evv in (
            (f"foreign.{sym}.buy_val", c_buy, e_buy),
            (f"foreign.{sym}.sell_val", c_sell, e_sell),
            (f"foreign.{sym}.net_val", c_net, e_net),
        ):
            if cv is None:
                watchlist_complete = False
                block("missing_indicator", fname, f"Missing {fname}")
            elif evv is not None:
                check_diff(fname, cv, evv, code="source_value_mismatch")

        if c_buy is not None and c_sell is not None:
            recomputed_net = c_buy - c_sell
            if c_net is None:
                watchlist_net_sum += recomputed_net
            else:
                check_diff(
                    f"foreign.{sym}.net_val", c_net, recomputed_net, code="arithmetic_mismatch"
                )
                watchlist_net_sum += c_net
        else:
            watchlist_complete = False

        normalized_foreign.append(
            {
                "symbol": sym,
                "buy_val": _fmt_dec(c_buy) if c_buy is not None else None,
                "sell_val": _fmt_dec(c_sell) if c_sell is not None else None,
                "net_val": _fmt_dec(c_net) if c_net is not None else None,
                "unit": ev_row.get("unit", "unconfirmed_unit"),
            }
        )

    if len(foreign_units) > 1:
        block(
            "unit_mismatch",
            "foreign_tickers",
            f"Foreign ticker rows mix incompatible units: {sorted(foreign_units)}",
        )

    normalized_indicators["foreign_tickers"] = normalized_foreign

    # --- Group C: 1 Total foreign net indicator ---
    c_total = _dec(claimed.get("total_foreign_net"))
    total_scope = str(claimed.get("total_foreign_scope") or "").strip().lower()
    if not total_scope:
        total_scope = "market_wide" if bundle.total_foreign_net is not None else "watchlist"

    if total_scope == "market_wide":
        if bundle.total_foreign_net is None:
            block(
                "missing_source_evidence",
                "total_foreign_net",
                "Market-wide total_foreign_net evidence is missing",
            )
        elif not bundle.total_foreign_unit_confirmed:
            block(
                "unconfirmed_unit",
                "total_foreign_net",
                "Market-wide total_foreign_net unit is unconfirmed",
            )
        else:
            if c_total is None:
                c_total = bundle.total_foreign_net
            else:
                check_diff(
                    "total_foreign_net",
                    c_total,
                    bundle.total_foreign_net,
                    code="source_value_mismatch",
                )
    else:
        if c_total is None and watchlist_complete:
            c_total = watchlist_net_sum
        elif c_total is None:
            block("missing_indicator", "total_foreign_net", "total_foreign_net is missing")
        elif watchlist_complete:
            check_diff("total_foreign_net", c_total, watchlist_net_sum, code="arithmetic_mismatch")

    normalized_indicators["total_foreign_net"] = {
        "value": _fmt_dec(c_total) if c_total is not None else None,
        "scope": total_scope,
        "unit": (
            bundle.total_foreign_unit
            if total_scope == "market_wide"
            else (next(iter(foreign_units)) if len(foreign_units) == 1 else "unconfirmed_unit")
        ),
    }

    digest_payload = {
        "target_session_date": bundle.target_session_date,
        "indicators": normalized_indicators,
        "evidence_sha256": sorted(
            str(ref.get("payload_sha256") or "")
            for ref in bundle.evidence_refs
            if ref.get("payload_sha256")
        ),
        "fallback_used": bundle.fallback_used,
        "news_status": bundle.news_status,
    }
    digest_bytes = json.dumps(digest_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    snapshot_digest = "sha256:" + hashlib.sha256(digest_bytes).hexdigest()

    indicator_count = 4 + (3 * len(normalized_foreign)) + 1
    status = "verified" if len(blocking) == 0 else "blocked"
    return BriefingValidationReport(
        status=status,
        target_session_date=bundle.target_session_date,
        indicator_count=indicator_count,
        indicators=normalized_indicators,
        blocking_reasons=blocking,
        warnings=warnings,
        evidence_refs=list(bundle.evidence_refs),
        fallback_used=bundle.fallback_used,
        fallback_notice="same_source_not_independent" if bundle.fallback_used else None,
        news_status=bundle.news_status,
        data_snapshot_digest=snapshot_digest,
    )


_INDEX_TOOLS = frozenset(
    {
        "vn-index-levels-by-date",
        "vn-latest-index-levels",
        "vn-market-breadth-by-date",
        "vn-latest-market-breadth",
    }
)
_FOREIGN_TOOLS = frozenset(
    {
        "vn-latest-foreign-trading",
        "vn-foreign-trading-history",
        "vn-daily-foreign-net-value",
    }
)


def is_market_briefing(grants: Mapping[str, Any]) -> bool:
    tools = {
        tool
        for grant in grants.values()
        if isinstance(grant, Mapping)
        for tool in (grant.get("allowed_tools") or ())
    }
    return bool(tools & _INDEX_TOOLS and tools & _FOREIGN_TOOLS)


def validate_briefing_output(
    output: str, records: Sequence[Mapping[str, Any]], grants: Mapping[str, Any], session: str
) -> dict[str, Any]:
    """Validate the final synthesis, never substituting source values for omitted claims."""
    from datetime import date

    from .market_briefing_evidence import (
        VietnamTradingCalendar,
        _row_date_iso,
        normalize_market_evidence,
    )

    def blocked(code: str, field_name: str) -> dict[str, Any]:
        return BriefingValidationReport(
            status="blocked",
            target_session_date=session,
            indicator_count=0,
            blocking_reasons=[
                {
                    "code": code,
                    "field": field_name,
                    "message": "Không đủ dữ liệu để kiểm chứng bản tin.",
                }
            ],
        ).to_dict()

    try:
        target = date.fromisoformat(session)
    except ValueError:
        return blocked("missing_target_session", "session_date")
    calendar = VietnamTradingCalendar()
    if not calendar.is_trading_day(target) or target > calendar.latest_closed_trading_session():
        return blocked("invalid_target_session", "session_date")

    try:
        claimed = json.loads(output, parse_float=Decimal)
    except (ValueError, RecursionError, InvalidOperation):
        return blocked("invalid_briefing_output", "summary")
    if not isinstance(claimed, dict):
        return blocked("invalid_briefing_output", "summary")
    index = claimed.get("vnindex")
    foreign = claimed.get("foreign_tickers")
    if not isinstance(index, dict) or not isinstance(foreign, list) or len(foreign) != 3:
        return blocked("missing_indicator", "summary")
    symbols = []
    for row in foreign:
        if not isinstance(row, dict) or not re.fullmatch(
            r"[A-Z0-9]{1,12}", str(row.get("symbol") or "")
        ):
            return blocked("invalid_ticker", "foreign_tickers")
        symbols.append(str(row["symbol"]))
    if len(set(symbols)) != 3 or claimed.get("total_foreign_scope", "watchlist") != "watchlist":
        return blocked("invalid_watchlist", "foreign_tickers")
    claimed["total_foreign_scope"] = "watchlist"
    for row, keys in [
        (index, ("value", "prior", "change_pct", "total_val")),
        *((item, ("buy_val", "sell_val", "net_val")) for item in foreign),
        (claimed, ("total_foreign_net",)),
    ]:
        for key in keys:
            value = _dec(row.get(key))
            if value is None or abs(value.adjusted()) > 24:
                return blocked("missing_indicator", key)

    for record in records:
        grant = grants.get(record.get("step_id"))
        tool = record.get("tool_name")
        if (
            not isinstance(grant, Mapping)
            or tool not in (grant.get("allowed_tools") or ())
            or grant.get("catalog_id") != record.get("catalog_id")
            or not record.get("payload_sha256")
            or record.get("status", "succeeded") != "succeeded"
        ):
            return blocked("invalid_step_evidence", "evidence_refs")
        rows = record.get("rows") or []
        if (
            not isinstance(rows, list)
            or len(rows) != record.get("row_count")
            or len(rows) > int(grant.get("max_rows") or 500)
        ):
            return blocked("invalid_row_count", "evidence_refs")
        if tool in _INDEX_TOOLS | _FOREIGN_TOOLS and any(
            not isinstance(row, Mapping) or not _row_date_iso(row) for row in rows
        ):
            return blocked("missing_session_date", "evidence_refs")

    bundle = normalize_market_evidence(
        records, target_session_date=session, required_tickers=symbols
    )
    money_units = {"VND", "thousand_VND", "million_VND", "billion_VND"}
    if bundle.vnindex and bundle.vnindex.get("value_unit") != "points":
        return blocked("unit_mismatch", "vnindex.value")
    if (
        bundle.vnindex
        and bundle.vnindex.get("liquidity_unit_confirmed")
        and bundle.vnindex.get("liquidity_unit") not in money_units
    ):
        return blocked("unit_mismatch", "vnindex.total_val")
    if any(
        row.get("unit_confirmed") and row.get("unit") not in money_units
        for row in bundle.foreign_tickers
    ):
        return blocked("unit_mismatch", "foreign_tickers")
    if any(
        row.get("buy_val") is None or row.get("sell_val") is None for row in bundle.foreign_tickers
    ):
        return blocked("missing_source_evidence", "foreign_tickers")
    report = validate_market_briefing(claimed, bundle, required_tickers=symbols, narrative=output)
    if report.news_status == "news_source_unconfigured":
        report.status = "blocked"
        report.blocking_reasons.append(
            {
                "code": report.news_status,
                "field": "news",
                "message": "Chưa có nguồn tin doanh nghiệp được phép.",
            }
        )
    return report.to_dict()
