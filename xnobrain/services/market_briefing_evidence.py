"""Vietnam trading calendar, market evidence normalization, fallback, and freshness policy (ER-03)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
MARKET_CLOSE_LOCAL = time(15, 0)

# Fixed solar public holidays in Vietnam (month, day).
_FIXED_SOLAR_HOLIDAYS: tuple[tuple[int, int], ...] = (
    (1, 1),  # New Year's Day
    (4, 30),  # Reunification Day
    (5, 1),  # International Workers' Day
    (9, 2),  # National Day
)

# Configurable Lunar / observed Vietnam market holidays (ISO YYYY-MM-DD).
DEFAULT_VN_EXTRA_HOLIDAYS: tuple[str, ...] = (
    # 2025 Tet & Hung Kings & Sep 2 observed window
    "2025-01-27",
    "2025-01-28",
    "2025-01-29",
    "2025-01-30",
    "2025-01-31",
    "2025-04-07",
    "2025-09-01",
    # 2026 Tet & Hung Kings & observed days
    "2026-02-16",
    "2026-02-17",
    "2026-02-18",
    "2026-02-19",
    "2026-02-20",
    "2026-04-26",
    "2026-04-27",
    "2026-08-31",
    "2026-09-01",
)

APPROVED_UNIT_ALIASES: dict[str, str] = {
    "vnd": "VND",
    "dong": "VND",
    "thousand_vnd": "thousand_VND",
    "thousandvnd": "thousand_VND",
    "nghìn đồng": "thousand_VND",
    "nghin dong": "thousand_VND",
    "million_vnd": "million_VND",
    "billion_vnd": "billion_VND",
    "ty dong": "billion_VND",
    "tỷ đồng": "billion_VND",
    "points": "points",
    "point": "points",
    "diem": "points",
    "điểm": "points",
    "percent": "percent",
    "pct": "percent",
    "%": "percent",
    "shares": "shares",
}


class VietnamTradingCalendar:
    """HOSE/HNX/UPCoM trading calendar operating in Asia/Ho_Chi_Minh."""

    def __init__(self, extra_holidays: Iterable[str | date] | None = None) -> None:
        self._holidays: set[date] = set()
        for raw in DEFAULT_VN_EXTRA_HOLIDAYS:
            self._holidays.add(date.fromisoformat(raw))
        if extra_holidays is not None:
            for item in extra_holidays:
                self._holidays.add(
                    item if isinstance(item, date) else date.fromisoformat(str(item).strip())
                )

    def is_holiday(self, day: date) -> bool:
        if (day.month, day.day) in _FIXED_SOLAR_HOLIDAYS:
            return True
        return day in self._holidays

    def is_trading_day(self, day: date) -> bool:
        if day.weekday() >= 5:  # Saturday=5, Sunday=6
            return False
        return not self.is_holiday(day)

    def previous_trading_day(self, day: date) -> date:
        cursor = day - timedelta(days=1)
        for _ in range(31):
            if self.is_trading_day(cursor):
                return cursor
            cursor -= timedelta(days=1)
        return cursor

    def latest_closed_trading_session(self, at: datetime | None = None) -> date:
        """Select the latest closed VN trading session for ``at`` (e.g. 07:30 -> prior trading day)."""
        now_local = at.astimezone(VN_TZ) if at is not None else datetime.now(VN_TZ)
        today = now_local.date()
        if (
            self.is_trading_day(today)
            and now_local.timetz().replace(tzinfo=None) >= MARKET_CLOSE_LOCAL
        ):
            return today
        return self.previous_trading_day(today)


def _to_decimal(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw
    text = str(raw).strip().replace(",", "")
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _normalize_unit(raw: Any) -> tuple[str, bool]:
    cleaned = str(raw or "").strip().lower()
    if not cleaned:
        return "unconfirmed_unit", False
    mapped = APPROVED_UNIT_ALIASES.get(cleaned)
    if mapped:
        return mapped, True
    return f"unconfirmed:{cleaned}", False


def _first_present(row: Mapping[str, Any], *keys: str) -> Any:
    return next((row[k] for k in keys if row.get(k) is not None), None)


def _row_date_iso(row: Mapping[str, Any]) -> str | None:
    for key in (
        "trade_date",
        "trading_date",
        "date",
        "session_date",
        "as_of_date",
        "time",
        "bucket_time",
    ):
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()[:10]
    return None


@dataclass
class MarketEvidenceBundle:
    """Normalized market evidence bundle consumed by deterministic validation."""

    target_session_date: str
    observed_session_dates: set[str] = field(default_factory=set)
    vnindex: dict[str, Any] = field(default_factory=dict)
    foreign_tickers: list[dict[str, Any]] = field(default_factory=list)
    total_foreign_net: Decimal | None = None
    total_foreign_unit: str = "unconfirmed_unit"
    total_foreign_unit_confirmed: bool = False
    fallback_used: bool = False
    fallback_from: str | None = None
    fallback_to: str | None = None
    fallback_reason: str | None = None
    same_source_not_independent: bool = False
    news_status: str = (
        "news_source_unconfigured"  # news_source_unconfigured | news_empty | news_ok | news_error
    )
    news_items: list[dict[str, Any]] = field(default_factory=list)
    evidence_refs: list[dict[str, Any]] = field(default_factory=list)
    issues: list[dict[str, Any]] = field(default_factory=list)


def normalize_market_evidence(
    evidence_records: Sequence[Mapping[str, Any]],
    *,
    target_session_date: str,
    authorized_tools: Sequence[str] = (),
    required_tickers: Sequence[str] = ("FPT", "VCB", "VNM"),
) -> MarketEvidenceBundle:
    """Normalize tool outputs strictly with unit confirmation, fallback tracking, and staleness checks."""
    bundle = MarketEvidenceBundle(target_session_date=str(target_session_date).strip()[:10])
    index_primary_rows: list[dict[str, Any]] = []
    breadth_rows: list[dict[str, Any]] = []
    foreign_rows: list[dict[str, Any]] = []
    foreign_daily_total_rows: list[dict[str, Any]] = []
    news_rows: list[dict[str, Any]] = []
    news_tool_invoked = False
    news_tool_failed = False

    for rec in evidence_records:
        if not isinstance(rec, Mapping):
            continue
        tool_name = str(rec.get("tool_name") or "").strip()
        bundle.evidence_refs.append(
            {
                "evidence_id": rec.get("evidence_id"),
                "step_id": rec.get("step_id"),
                "tool_name": tool_name,
                "catalog_id": rec.get("catalog_id"),
                "executed_at": rec.get("executed_at"),
                "row_count": rec.get("row_count"),
                "truncated": bool(rec.get("truncated", False)),
                "payload_sha256": rec.get("payload_sha256"),
            }
        )
        if rec.get("truncated"):
            bundle.issues.append(
                {
                    "code": "result_truncated",
                    "severity": "error",
                    "field": tool_name,
                    "message": f"Tool {tool_name} hit row limit; narrow query before approval",
                }
            )
        rows = [dict(r) for r in (rec.get("rows") or ()) if isinstance(r, Mapping)]
        for row in rows:
            rd = _row_date_iso(row)
            if rd:
                bundle.observed_session_dates.add(rd)
                if rd < bundle.target_session_date:
                    bundle.issues.append(
                        {
                            "code": "stale_market_data",
                            "severity": "error",
                            "field": tool_name,
                            "expected": bundle.target_session_date,
                            "actual": rd,
                            "message": f"Stale data date {rd} for expected session {bundle.target_session_date}",
                        }
                    )
                elif rd != bundle.target_session_date:
                    bundle.issues.append(
                        {
                            "code": "session_date_mismatch",
                            "severity": "error",
                            "field": tool_name,
                            "expected": bundle.target_session_date,
                            "actual": rd,
                            "message": f"Mismatched session date {rd} vs {bundle.target_session_date}",
                        }
                    )

        if tool_name in {"vn-index-levels-by-date", "vn-latest-index-levels"}:
            index_primary_rows.extend(rows)
        elif tool_name in {"vn-market-breadth-by-date", "vn-latest-market-breadth"}:
            breadth_rows.extend(rows)
        elif tool_name in {"vn-latest-foreign-trading", "vn-foreign-trading-history"}:
            foreign_rows.extend(rows)
        elif tool_name == "vn-daily-foreign-net-value":
            for row in rows:
                # Toolbox returns one row per symbol, distinct from the market total.
                if row.get("symbol") or row.get("ticker"):
                    foreign_rows.append(row)
                else:
                    foreign_daily_total_rows.append(row)
        elif "news" in tool_name.lower() or "disclosure" in tool_name.lower():
            news_tool_invoked = True
            if str(rec.get("status") or "succeeded") != "succeeded":
                news_tool_failed = True
            news_rows.extend(rows)

    if len(bundle.observed_session_dates) > 1:
        bundle.issues.append(
            {
                "code": "branch_session_mismatch",
                "severity": "error",
                "field": "session_date",
                "expected": bundle.target_session_date,
                "actual": sorted(bundle.observed_session_dates),
                "message": "Parallel branches returned mixed trading session dates",
            }
        )

    # Index & liquidity resolution with explicit approved fallback rule
    selected_index_row: dict[str, Any] | None = None
    for r in index_primary_rows:
        sym = str(r.get("index_code") or r.get("symbol") or "VNINDEX").upper()
        if (
            sym == "VNINDEX"
            and (_row_date_iso(r) or bundle.target_session_date) == bundle.target_session_date
        ):
            selected_index_row = r
            break

    if selected_index_row is None and breadth_rows:
        for r in breadth_rows:
            sym = str(r.get("index_code") or r.get("symbol") or "VNINDEX").upper()
            if (
                sym == "VNINDEX"
                and (_row_date_iso(r) or bundle.target_session_date) == bundle.target_session_date
            ):
                selected_index_row = r
                bundle.fallback_used = True
                bundle.fallback_from = "vn-index-levels-by-date"
                bundle.fallback_to = "vn-market-breadth-by-date"
                bundle.fallback_reason = "primary_empty"
                bundle.same_source_not_independent = True
                break

    if selected_index_row is not None:
        val_unit, val_unit_ok = _normalize_unit(
            selected_index_row.get("value_unit") or selected_index_row.get("unit") or "points"
        )
        liq_unit, liq_unit_ok = _normalize_unit(
            selected_index_row.get("liquidity_unit") or selected_index_row.get("total_val_unit")
        )
        if not liq_unit_ok:
            bundle.issues.append(
                {
                    "code": "unconfirmed_unit",
                    "severity": "error",
                    "field": "total_val",
                    "message": "Liquidity total_val unit is missing or unconfirmed",
                }
            )
        bundle.vnindex = {
            "session_date": _row_date_iso(selected_index_row) or bundle.target_session_date,
            "value": _to_decimal(
                selected_index_row.get("close")
                or selected_index_row.get("index_value")
                or selected_index_row.get("value")
            ),
            "prior": _to_decimal(
                selected_index_row.get("prior_close")
                or selected_index_row.get("prior")
                or selected_index_row.get("prev_close")
            ),
            "change_pct": _to_decimal(
                _first_present(selected_index_row, "change_pct", "pct_change")
            ),
            "total_val": _to_decimal(
                _first_present(selected_index_row, "total_val", "total_value")
            ),
            "value_unit": val_unit,
            "value_unit_confirmed": val_unit_ok,
            "liquidity_unit": liq_unit,
            "liquidity_unit_confirmed": liq_unit_ok,
        }

    # Foreign trading by tickers (never fabricate missing ticker rows or zero out unconfirmed units)
    by_ticker: dict[str, dict[str, Any]] = {}
    for row in foreign_rows:
        sym = str(row.get("symbol") or row.get("ticker") or "").strip().upper()
        if not sym:
            continue
        if (_row_date_iso(row) or bundle.target_session_date) != bundle.target_session_date:
            continue
        unit, unit_ok = _normalize_unit(row.get("unit") or row.get("value_unit"))
        if not unit_ok:
            bundle.issues.append(
                {
                    "code": "unconfirmed_unit",
                    "severity": "error",
                    "field": f"foreign.{sym}",
                    "message": f"Foreign trading unit for {sym} is missing or unconfirmed",
                }
            )
        by_ticker[sym] = {
            "symbol": sym,
            "buy_val": _to_decimal(
                _first_present(row, "buy_val", "foreign_buy_val", "last_buy_val")
            ),
            "sell_val": _to_decimal(
                _first_present(row, "sell_val", "foreign_sell_val", "last_sell_val")
            ),
            "net_val": _to_decimal(_first_present(row, "net_val", "foreign_net_val")),
            "unit": unit,
            "unit_confirmed": unit_ok,
        }

    for sym in required_tickers:
        upper = str(sym).strip().upper()
        if upper in by_ticker:
            bundle.foreign_tickers.append(by_ticker[upper])

    for row in foreign_daily_total_rows:
        if (_row_date_iso(row) or bundle.target_session_date) != bundle.target_session_date:
            continue
        tot = _to_decimal(
            row.get("net_val") or row.get("total_foreign_net") or row.get("total_net")
        )
        tunit, tunit_ok = _normalize_unit(row.get("unit") or row.get("value_unit"))
        if tot is not None:
            bundle.total_foreign_net = tot
            bundle.total_foreign_unit = tunit
            bundle.total_foreign_unit_confirmed = tunit_ok
            break

    # Explicitly distinguish news source unconfigured vs empty vs populated
    has_authorized_news = any(
        "news" in str(t).lower() or "disclosure" in str(t).lower() for t in authorized_tools
    )
    if news_tool_failed:
        bundle.news_status = "news_error"
    elif news_tool_invoked or has_authorized_news:
        if news_rows:
            bundle.news_status = "news_ok"
            bundle.news_items = news_rows
        else:
            bundle.news_status = "news_empty"
    else:
        bundle.news_status = "news_source_unconfigured"

    return bundle
