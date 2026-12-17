"""
Guide routes for DiyurCalc application.
Contains routes for viewing guide details and summaries.
"""
from __future__ import annotations

import calendar
import html
import time
import logging
from datetime import datetime, date, timedelta
from typing import Any, Optional, Dict, List

from fastapi import Request, HTTPException
from fastapi.responses import HTMLResponse, Response, JSONResponse
from fastapi.templating import Jinja2Templates
from core.config import config
from core.database import (
    get_conn,
    get_default_period,
    get_housing_array_filter,
    get_multi_housing_guides,
    set_housing_array_filter,
)
from core.time_utils import get_shabbat_times_cache
from core.logic import (
    get_payment_codes,
    get_available_months_for_person,
    auto_approve_substitute_travel,
)
from core.history import get_all_apartment_types_for_month, get_minimum_wage_for_month
from services.gesher_archive import has_final_gesher_export
from services.gesher_difference import build_approved_completion_gesher_rows
from services.gesher_exporter import (
    apply_completion_rows_to_monthly_totals,
    completion_days_total_keys,
)
from app_utils import get_daily_segments_data, aggregate_daily_segments_to_monthly
from core.constants import (
    HIGH_FUNCTIONING_APT_TYPE, NIGHT_WAKEFULNESS_APT_TYPES,
    CLEANING_SHIFT_ID, MEDICAL_ESCORT_SHIFT_ID, NIGHT_WATCH_SHIFT_ID, WORK_HOUR_SHIFT_ID,
    COMPLETION_APARTMENT_IDS,
    is_asd_housing_array,
    should_exclude_asd_completion_report,
)
from core.holiday_payment import (
    calculate_holiday_payments,
    get_holiday_payment_setup,
    get_holiday_payment_dates_in_month,
    save_holiday_payment_setup,
    get_holiday_dates_in_month,
    _has_sufficient_seniority,
    _get_special_holiday_payment_window_details,
    _report_overlaps_special_holiday_window,
)
from core.recovery_pay import (
    apply_recovery_pay_to_totals,
    calculate_recovery_pay_for_person,
)
from core.clothing_pay import (
    apply_clothing_pay_to_totals,
    calculate_clothing_pay_for_person,
)
from core.auth import create_action_token, enforce_housing_filter_guide_access
from services.pdf_renderer import render_html_to_pdf_bytes
from utils.utils import month_range_ts, format_currency, format_currency_total, human_date

logger = logging.getLogger(__name__)
templates = Jinja2Templates(directory=str(config.TEMPLATES_DIR))
templates.env.filters["format_currency"] = format_currency
templates.env.filters["format_currency_total"] = format_currency_total
templates.env.filters["human_date"] = human_date
templates.env.globals["app_version"] = config.VERSION


def _completion_rows_for_guide_report(
    rows: list[dict[str, Any]],
    *,
    payment_year: int,
    payment_month: int,
) -> list[dict[str, Any]]:
    """Convert the exact completion Gesher rows into visible guide-report rows."""
    result = []
    for row in rows:
        symbol = str(row.get("symbol") or "")
        display_name = row.get("display_name") or "השלמה"
        source_symbols = str(row.get("source_symbols") or "").strip()
        result.append({
            "description": f"סמל {symbol} - {display_name}",
            "detail": f"סמלי מקור: {source_symbols}" if source_symbols else "",
            "amount": round(float(row.get("amount") or 0), 2),
            "note": f"לתשלום ב-{payment_month:02d}/{payment_year}",
            "is_payment_period_completion": True,
        })
    return result

COMPLETION_APARTMENT_NAME = "השלמות"
GENERIC_ERROR = "שגיאת מערכת. נסי שוב מאוחר יותר"
DISPLAY_PRIORITY_SHIFT_IDS = {
    WORK_HOUR_SHIFT_ID,
    CLEANING_SHIFT_ID,
    MEDICAL_ESCORT_SHIFT_ID,
    NIGHT_WATCH_SHIFT_ID,
}

AUDIT_TABLE_LABELS = {
    "payment_components": "רכיב תשלום",
    "guide_fixed_payments": "תשלום קבוע",
    "time_reports": "משמרת",
}

AUDIT_ACTION_LABELS = {
    "INSERT": "יצירה",
    "UPDATE": "עדכון",
    "DELETE": "מחיקה",
}

AUDIT_FIELD_LABELS = {
    "date": "תאריך",
    "start_date": "מתאריך",
    "end_date": "עד תאריך",
    "component_type_id": "סוג רכיב",
    "quantity": "כמות",
    "rate": "תעריף/סכום",
    "description": "תיאור",
    "is_active": "פעיל",
    "is_approved": "מאושר",
    "for_pension": "לפנסיה",
    "payment_year": "שנת תשלום",
    "payment_month": "חודש תשלום",
    "payment_note": "הערת תשלום",
    "apartment_id": "דירה",
    "shift_type_id": "סוג משמרת",
    "start_time": "שעת התחלה",
    "end_time": "שעת סיום",
    "is_approved": "מאושר",
    "approved_by": "אושר על ידי",
    "approved_at": "אושר בתאריך",
    "rate_apartment_type_id": "סוג דירה לתעריף",
    "asd_night_marking": "סימון לילה ASD",
    "exclude_standby": "לא לכלול כוננות",
    "fixed_payment_id": "תשלום קבוע מקור",
    "created_by": "נוצר על ידי",
    "updated_by": "עודכן על ידי",
    "created_at": "נוצר בתאריך",
    "updated_at": "עודכן בתאריך",
}

AUDIT_DISPLAY_FIELDS = (
    "date", "start_date", "end_date", "component_type_id", "quantity", "rate",
    "description", "is_active", "is_approved", "for_pension",
    "payment_year", "payment_month", "payment_note", "apartment_id",
    "shift_type_id", "start_time", "end_time", "approved_by", "approved_at",
    "rate_apartment_type_id", "asd_night_marking", "exclude_standby",
    "fixed_payment_id",
)


def _format_shifts_email_text(template: str, person_name: str, year: int, month: int) -> str:
    """Apply the small set of placeholders allowed in shift report emails."""
    return (
        (template or "")
        .replace("{name}", person_name)
        .replace("{month}", f"{month:02d}")
        .replace("{year}", str(year))
    )


def _sanitize_email_subject(subject: str) -> str:
    return " ".join((subject or "").split())


def _build_shifts_email_body(person_name: str, year: int, month: int, extra_message: str = "") -> str:
    formatted_extra = _format_shifts_email_text(extra_message, person_name, year, month).strip()
    safe_extra = html.escape(formatted_extra).replace("\n", "<br>")
    extra_block = f"\n{safe_extra}\n" if safe_extra else ""
    return f"""שלום {html.escape(person_name)},

מצורף דוח המשמרות שלך לחודש {month:02d}/{year}.
{extra_block}
בברכה,
מדור שכר
צהר הלב

<span style="color: #888; font-size: 11px;">─────────────────────────────</span>
<span style="color: red; font-size: 11px;">הודעה זו נשלחה באופן אוטומטי. אין להשיב למייל זה.</span>
"""


def _is_completion_apartment(apartment_id: Optional[int] = None, apartment_name: Optional[str] = None) -> bool:
    """האם הדירה היא דירת השלמות - זיהוי לפי ID."""
    if apartment_id is not None:
        return apartment_id in COMPLETION_APARTMENT_IDS
    if not apartment_name:
        return False
    normalized = " ".join(str(apartment_name).split())
    base_name = normalized.split("(", 1)[0].strip()
    return base_name == COMPLETION_APARTMENT_NAME


def _validate_guide_access(person_id: int, housing_filter: Optional[int]) -> None:
    """בדיקת הרשאת צפייה במדריך לפי פילטר מערך דיור."""
    enforce_housing_filter_guide_access(person_id, housing_filter)


def _audit_json(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _audit_changed_fields(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value]
    return []


def _audit_month_range(year: int, month: int) -> tuple[date, date]:
    start = date(year, month, 1)
    if month == 12:
        return start, date(year + 1, 1, 1)
    return start, date(year, month + 1, 1)


def _format_audit_datetime(value: Any) -> str:
    if not value:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%d/%m/%Y %H:%M")
    return str(value)


def _format_audit_value(field: str, value: Any, lookups: dict[str, dict[int, str]], table_name: str) -> str:
    if value is None or value == "":
        return "-"
    if isinstance(value, bool):
        return "כן" if value else "לא"
    if field in {"created_at", "updated_at"}:
        return _format_audit_datetime(value)
    if field == "component_type_id":
        try:
            return lookups["components"].get(int(value), str(value))
        except (TypeError, ValueError):
            return str(value)
    if field == "apartment_id":
        try:
            return lookups["apartments"].get(int(value), str(value))
        except (TypeError, ValueError):
            return str(value)
    if field == "shift_type_id":
        try:
            return lookups["shift_types"].get(int(value), str(value))
        except (TypeError, ValueError):
            return str(value)
    if field == "rate_apartment_type_id":
        try:
            return lookups["apartment_types"].get(int(value), str(value))
        except (TypeError, ValueError):
            return str(value)
    if field in {"created_by", "updated_by"}:
        try:
            return lookups["people"].get(int(value), str(value))
        except (TypeError, ValueError):
            return str(value)
    if field == "rate" and table_name in {"payment_components", "guide_fixed_payments"}:
        try:
            return f"{float(value) / 100:,.2f} ₪"
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _audit_record_title(row: dict, lookups: dict[str, dict[int, str]]) -> str:
    data = _audit_json(row.get("new_data")) or _audit_json(row.get("old_data"))
    table_name = row.get("table_name") or ""
    if table_name in {"payment_components", "guide_fixed_payments"}:
        component_name = _format_audit_value(
            "component_type_id",
            data.get("component_type_id"),
            lookups,
            table_name,
        )
        if table_name == "payment_components":
            date_text = data.get("date") or ""
            return f"{component_name} {date_text}".strip()
        start_text = data.get("start_date") or ""
        return f"{component_name} מתאריך {start_text}".strip()
    return AUDIT_TABLE_LABELS.get(table_name, table_name)


def _build_audit_details(row: dict, lookups: dict[str, dict[int, str]]) -> list[dict]:
    table_name = row.get("table_name") or ""
    action = row.get("action") or ""
    old_data = _audit_json(row.get("old_data"))
    new_data = _audit_json(row.get("new_data"))
    changed_fields = _audit_changed_fields(row.get("changed_fields"))

    if action == "UPDATE":
        fields = [field for field in changed_fields if field in AUDIT_DISPLAY_FIELDS]
    else:
        source = new_data if action == "INSERT" else old_data
        fields = [field for field in AUDIT_DISPLAY_FIELDS if field in source]

    details = []
    for field in fields:
        before = old_data.get(field)
        after = new_data.get(field)
        details.append({
            "field": AUDIT_FIELD_LABELS.get(field, field),
            "before": _format_audit_value(field, before, lookups, table_name),
            "after": _format_audit_value(field, after, lookups, table_name),
        })
    return details


def _fetch_audit_lookups(conn) -> dict[str, dict[int, str]]:
    component_rows = conn.execute("SELECT id, name FROM payment_component_types").fetchall()
    apartment_rows = conn.execute("SELECT id, name FROM apartments").fetchall()
    apartment_type_rows = conn.execute("SELECT id, name FROM apartment_types").fetchall()
    shift_type_rows = conn.execute("SELECT id, name FROM shift_types").fetchall()
    people_rows = conn.execute("SELECT id, name FROM people").fetchall()
    return {
        "components": {int(row["id"]): row["name"] for row in component_rows},
        "apartments": {int(row["id"]): row["name"] for row in apartment_rows},
        "apartment_types": {int(row["id"]): row["name"] for row in apartment_type_rows},
        "shift_types": {int(row["id"]): row["name"] for row in shift_type_rows},
        "people": {int(row["id"]): row["name"] for row in people_rows},
    }


def _fetch_guide_audit_events(conn, person_id: int, year: int, month: int) -> list[dict]:
    start_date, end_date = _audit_month_range(year, month)
    rows = conn.execute(
        """
        SELECT al.*, actor.name AS actor_name
        FROM audit_log al
        LEFT JOIN people actor ON actor.id = al.actor_person_id
        WHERE al.table_name IN ('payment_components', 'guide_fixed_payments', 'time_reports')
          AND (
              (al.old_data->>'person_id')::int = %s
              OR (al.new_data->>'person_id')::int = %s
          )
          AND (
              (
                  al.table_name = 'payment_components'
                  AND COALESCE(al.new_data->>'date', al.old_data->>'date')::date >= %s
                  AND COALESCE(al.new_data->>'date', al.old_data->>'date')::date < %s
              )
              OR (
                  al.table_name = 'guide_fixed_payments'
                  AND COALESCE(al.new_data->>'start_date', al.old_data->>'start_date')::date < %s
                  AND COALESCE(
                      NULLIF(COALESCE(al.new_data->>'end_date', al.old_data->>'end_date'), '')::date,
                      DATE '9999-12-31'
                  ) >= %s
              )
              OR (
                  al.table_name = 'time_reports'
                  AND COALESCE(al.new_data->>'date', al.old_data->>'date')::date >= %s
                  AND COALESCE(al.new_data->>'date', al.old_data->>'date')::date < %s
              )
          )
        ORDER BY al.changed_at DESC, al.id DESC
        LIMIT 500
        """,
        (person_id, person_id, start_date, end_date, end_date, start_date, start_date, end_date),
    ).fetchall()
    lookups = _fetch_audit_lookups(conn)
    events = []
    for row in rows:
        event = dict(row)
        event["table_label"] = AUDIT_TABLE_LABELS.get(event.get("table_name"), event.get("table_name"))
        event["action_label"] = AUDIT_ACTION_LABELS.get(event.get("action"), event.get("action"))
        event["changed_at_label"] = _format_audit_datetime(event.get("changed_at"))
        event["actor_label"] = event.get("actor_name") or "-"
        event["record_title"] = _audit_record_title(event, lookups)
        event["details"] = _build_audit_details(event, lookups)
        events.append(event)
    return events


def _inject_holiday_payment(
    conn, monthly_totals: dict, person_id: int,
    year: int, month: int, shabbat_cache: dict,
    minimum_wage: float, housing_filter: int | None,
) -> None:
    """הזרקת תשלום חג ל-monthly_totals (in-place)."""
    hp_map = calculate_holiday_payments(
        conn.conn, year, month, shabbat_cache, minimum_wage,
        housing_filter=housing_filter,
    )
    hp_data = hp_map.get(person_id)
    if hp_data and hp_data["amount"] > 0:
        hp = hp_data["amount"]
        monthly_totals["holiday_payment"] = hp
        monthly_totals["holiday_payment_count"] = hp_data["count"]
        monthly_totals["holiday_payment_rate"] = hp_data["rate"]
        hp_details = hp_data.get("details", []) or []
        monthly_totals["holiday_payment_hours"] = round(
            sum(float(item.get("hours") or 0) for item in hp_details), 2
        )
        monthly_totals["holiday_payment_details"] = hp_details
        hp_rounded = round(round(hp, 2), 1)
        monthly_totals["total_payment"] = monthly_totals.get("total_payment", 0) + hp_rounded
        monthly_totals["gesher_total"] = monthly_totals.get("gesher_total", 0) + hp_rounded
        monthly_totals["display_total"] = monthly_totals.get("display_total", 0) + hp_rounded
        monthly_totals["rounded_total"] = monthly_totals.get("rounded_total", 0) + hp_rounded


def _inject_recovery_pay(
    conn,
    monthly_totals: dict,
    person_id: int,
    year: int,
    month: int,
    housing_filter: int | None,
) -> None:
    """הזרקת דמי הבראה ל-monthly_totals (in-place)."""
    recovery_data = calculate_recovery_pay_for_person(
        conn,
        person_id,
        year,
        month,
        current_month_totals=monthly_totals,
        housing_filter=housing_filter,
    )
    apply_recovery_pay_to_totals(monthly_totals, recovery_data)


def _inject_clothing_pay(
    conn,
    monthly_totals: dict,
    person_id: int,
    year: int,
    month: int,
    housing_filter: int | None,
) -> None:
    """הזרקת דמי ביגוד ל-monthly_totals (in-place)."""
    clothing_data = calculate_clothing_pay_for_person(
        conn,
        person_id,
        year,
        month,
        current_month_totals=monthly_totals,
        housing_filter=housing_filter,
    )
    apply_clothing_pay_to_totals(monthly_totals, clothing_data)


def _annual_payments_for_report(monthly_totals: dict) -> list[dict]:
    """שורות תצוגה אחידות לרכיבי השכר השנתיים בכל סוגי הדוחות."""
    definitions = (
        ("clothing_pay", "דמי ביגוד", "#e0f2fe"),
        ("recovery_pay", "דמי הבראה", "#ede9fe"),
    )
    return [
        {
            "key": key,
            "name": name,
            "amount": round(float(monthly_totals.get(key, 0) or 0), 2),
            "background": background,
        }
        for key, name, background in definitions
        if (monthly_totals.get(key, 0) or 0) > 0
    ]


def _as_date(value) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return None


def _build_holiday_payment_chain_summary(
    conn,
    person_id: int,
    year: int,
    month: int,
    shabbat_cache: dict,
    minimum_wage: float,
    housing_filter: int | None,
) -> dict:
    """פירוט תשלום חג לתצוגה בתחתית דוח הרצפים."""
    holiday_dates, work_dates_by_holiday = get_holiday_payment_dates_in_month(
        conn.conn, year, month, shabbat_cache
    )
    summary = {
        "has_holiday_dates": bool(holiday_dates),
        "holiday_dates": [d.strftime("%d/%m/%Y") for d in holiday_dates],
        "amount": 0.0,
        "count": 0,
        "rate": 0.0,
        "status": "none",
        "calculation": "",
        "payment_details": [],
        "notes": [],
    }
    if not holiday_dates:
        return summary

    person = conn.execute(
        "SELECT id, start_date FROM people WHERE id = %s",
        (person_id,),
    ).fetchone()
    if not person:
        summary["status"] = "cancelled"
        summary["notes"].append("לא שולם: העובד לא נמצא.")
        return summary

    start_date = _as_date(person.get("start_date"))
    has_seniority = _has_sufficient_seniority(start_date, year, month)

    hp_map = calculate_holiday_payments(
        conn.conn, year, month, shabbat_cache, minimum_wage,
        housing_filter=housing_filter,
    )
    hp_data = hp_map.get(person_id)
    if hp_data:
        summary["amount"] = round(float(hp_data.get("amount") or 0), 2)
        summary["count"] = int(hp_data.get("count") or 0)
        summary["rate"] = round(float(hp_data.get("rate") or 0), 2)
    if summary["amount"] > 0:
        summary["status"] = "paid"
        summary["calculation"] = (
            f"{summary['count']} ימי חג × {summary['rate']:.2f} ₪ = {summary['amount']:.2f} ₪"
        )
        breakdown = hp_data.get("standby_breakdown") if hp_data else None
        if breakdown:
            summary["payment_details"].append({
                "count": summary["count"],
                "hours": breakdown["work_hours"],
                "rate": breakdown["work_rate"],
                "standby_gross": breakdown["standby_gross"],
                "standby_deduction": breakdown["standby_deduction"],
                "standby_net": breakdown["standby_net"],
                "payment": summary["amount"],
            })
        else:
            hourly_rate = hp_data["details"][0]["hourly_rate"]
            summary["payment_details"].append({
                "count": summary["count"],
                "hours": round(summary["rate"] / hourly_rate, 2),
                "rate": hourly_rate,
                "payment": summary["amount"],
            })
    else:
        summary["status"] = "cancelled"

    if not has_seniority:
        summary["notes"].append("לא שולם/בוטל: אין ותק של 3 חודשים בתחילת חודש הדיווח.")

    start_dt, end_dt = month_range_ts(year, month)
    if housing_filter is not None:
        reports = conn.execute("""
            SELECT tr.apartment_id, tr.date, tr.start_time, tr.end_time, tr.shift_type_id,
                   ap.name AS apartment_name
            FROM time_reports tr
            JOIN apartments ap ON ap.id = tr.apartment_id
            WHERE tr.person_id = %s
              AND tr.date >= %s AND tr.date < %s
              AND ap.housing_array_id = %s
        """, (person_id, start_dt.date(), end_dt.date(), housing_filter)).fetchall()
    else:
        reports = conn.execute("""
            SELECT tr.apartment_id, tr.date, tr.start_time, tr.end_time, tr.shift_type_id,
                   ap.name AS apartment_name
            FROM time_reports tr
            LEFT JOIN apartments ap ON ap.id = tr.apartment_id
            WHERE tr.person_id = %s
              AND tr.date >= %s AND tr.date < %s
        """, (person_id, start_dt.date(), end_dt.date())).fetchall()

    reports_by_apartment: dict[int, list[dict]] = {}
    month_apartments: set[int] = set()
    for report in reports:
        apt_id = report.get("apartment_id")
        report_date = _as_date(report.get("date"))
        if not apt_id or not report_date:
            continue
        month_apartments.add(apt_id)
        reports_by_apartment.setdefault(apt_id, []).append({
            "date": report_date,
            "start_time": report.get("start_time"),
            "end_time": report.get("end_time"),
            "shift_type_id": report.get("shift_type_id"),
            "apartment_name": report.get("apartment_name") or "",
        })

    saved_rows = conn.execute("""
        SELECT apartment_id, guide_1_id, guide_2_id, guide_3_id, guide_2_no_holiday_payment
        FROM holiday_payment_apartment_guides
        WHERE year = %s AND month = %s
          AND (%s IN (guide_1_id, guide_2_id, guide_3_id))
    """, (year, month, person_id)).fetchall()
    saved_any = conn.execute("""
        SELECT 1
        FROM holiday_payment_apartment_guides
        WHERE year = %s AND month = %s
        LIMIT 1
    """, (year, month)).fetchone()
    candidate_apartments = {row["apartment_id"] for row in saved_rows} if saved_any else month_apartments

    if not candidate_apartments:
        summary["notes"].append("לא שולם: המדריך לא משויך כמדריך קבוע לדירה בחודש זה.")

    regular_holiday_dates = set(get_holiday_dates_in_month(year, month, shabbat_cache))
    special_holiday_windows = _get_special_holiday_payment_window_details(conn.conn, year, month)

    for holiday_date in holiday_dates:
        work_dates = work_dates_by_holiday.get(holiday_date, {holiday_date})
        worked_apartments = []
        for apt_id in candidate_apartments:
            for report in reports_by_apartment.get(apt_id, []):
                worked_on_regular_holiday = (
                    holiday_date in regular_holiday_dates
                    and report["date"] == holiday_date
                )
                worked_in_special_window = any(
                    _report_overlaps_special_holiday_window(
                        conn.conn, report, holiday_date, window
                    )
                    for window in special_holiday_windows.get(holiday_date, [])
                )
                worked_on_legacy_holiday_date = (
                    not special_holiday_windows.get(holiday_date)
                    and report["date"] in work_dates
                )
                if worked_on_regular_holiday or worked_in_special_window or worked_on_legacy_holiday_date:
                    worked_apartments.append(report["apartment_name"] or f"דירה {apt_id}")
                    break
        if worked_apartments:
            apt_text = ", ".join(sorted(set(worked_apartments)))
            summary["notes"].append(
                f"{holiday_date.strftime('%d/%m/%Y')}: לא שולם עבור {apt_text} כי יש דיווח עבודה ביום/חלון החג."
            )
        elif has_seniority and summary["amount"] <= 0 and candidate_apartments:
            summary["notes"].append(
                f"{holiday_date.strftime('%d/%m/%Y')}: לא שולם לפי ניהול תשלום חג לחודש זה."
            )

    if summary["amount"] <= 0 and not summary["calculation"]:
        summary["calculation"] = "0 ימי חג לתשלום = 0.00 ₪"

    seen = set()
    unique_notes = []
    for note in summary["notes"]:
        if note not in seen:
            seen.add(note)
            unique_notes.append(note)
    summary["notes"] = unique_notes
    return summary


def _sort_shift_rows_for_display(shifts_data: list[dict]) -> list[dict]:
    """העברת משמרות דירת השלמות לסוף הטבלה והסתרת התאריך/יום שלהן."""
    ordered_rows: list[dict] = []
    for idx, shift in enumerate(shifts_data):
        row = dict(shift)
        row["is_completion_apartment"] = _is_completion_apartment(
            apartment_id=row.get("apartment_id"),
            apartment_name=row.get("apartment"),
        )
        row["_display_order"] = idx
        if row["is_completion_apartment"]:
            row["date"] = ""
            row["day"] = ""
        ordered_rows.append(row)

    ordered_rows.sort(
        key=lambda row: (
            1 if row.get("is_completion_apartment") else 0,
            row.get("_display_order", 0),
        )
    )

    for row in ordered_rows:
        row.pop("_display_order", None)

    return ordered_rows


def _parse_hhmm_to_minutes(value: str) -> int:
    hours, minutes = map(int, str(value)[:5].split(":"))
    return hours * 60 + minutes


def _workday_axis_interval(start_time: str, end_time: str) -> tuple[int, int]:
    """המרת שעות לציר יום עבודה 08:00-08:00 לצורך התאמת שורות הדוח לחישוב."""
    start = _parse_hhmm_to_minutes(start_time)
    end = _parse_hhmm_to_minutes(end_time)

    if start < 480:
        start += 1440
    if end <= start:
        end += 1440
    elif end <= 480:
        end += 1440

    return start, end


def _allocation_windows_for_report(report_date: date, start_time: str, end_time: str) -> list[tuple[date, int, int]]:
    start, end = _workday_axis_interval(start_time, end_time)
    if end <= 1920:
        return [(report_date, start, end)]
    return [
        (report_date, start, 1920),
        (report_date + timedelta(days=1), 480, end - 1440),
    ]


def _payment_marker_text(marker: dict) -> str:
    payment_year = marker.get("payment_year")
    payment_month = marker.get("payment_month")
    if not payment_year or not payment_month:
        return ""
    return f"לתשלום ב-{int(payment_month):02d}/{int(payment_year)}"


def _marked_payment_windows_for_report(report: dict, work_year: int, work_month: int) -> list[dict]:
    payment_year = report.get("payment_year")
    payment_month = report.get("payment_month")
    if not payment_year or not payment_month:
        return []
    if int(payment_year) == work_year and int(payment_month) == work_month:
        return []

    report_date = report.get("date")
    if isinstance(report_date, datetime):
        report_date = report_date.date()
    if not isinstance(report_date, date):
        return []

    base_marker = {
        "payment_year": int(payment_year),
        "payment_month": int(payment_month),
        "payment_note": report.get("payment_note") or "",
    }
    start_time = report.get("start_time")
    end_time = report.get("end_time")
    if not start_time or not end_time:
        marker = dict(base_marker)
        marker.update({"day": report_date, "start": None, "end": None})
        return [marker]

    start, end = _workday_axis_interval(str(start_time), str(end_time))
    if end <= 1920:
        marker = dict(base_marker)
        marker.update({"day": report_date, "start": start, "end": end})
        return [marker]

    first = dict(base_marker)
    first.update({"day": report_date, "start": start, "end": 1920})
    second = dict(base_marker)
    second.update({"day": report_date + timedelta(days=1), "start": 480, "end": end - 1440})
    return [first, second]


def _apply_payment_period_markers_to_chains(daily_segments: list[dict], markers: list[dict]) -> None:
    """סימון שורות רצפים שמקורן בדיווח שמשולם בחודש אחר, לתצוגה בלבד."""
    markers_by_day: dict[date, list[dict]] = {}
    for marker in markers:
        marker_day = marker.get("day")
        if isinstance(marker_day, date):
            markers_by_day.setdefault(marker_day, []).append(marker)

    for day in daily_segments:
        day_date = day.get("date_obj")
        if day_date is None:
            continue
        day_markers = markers_by_day.get(day_date, [])
        if not day_markers:
            continue

        for chain in day.get("chains", []):
            chain_start = chain.get("start_time")
            chain_end = chain.get("end_time")
            if not chain_start or not chain_end:
                continue

            chain_axis_start, chain_axis_end = _workday_axis_interval(chain_start, chain_end)
            matched = []
            for marker in day_markers:
                marker_start = marker.get("start")
                marker_end = marker.get("end")
                if marker_start is None or marker_end is None:
                    matched.append(marker)
                    continue
                if max(chain_axis_start, marker_start) < min(chain_axis_end, marker_end):
                    matched.append(marker)

            if not matched:
                continue

            labels = []
            notes = []
            for marker in matched:
                label = _payment_marker_text(marker)
                if label and label not in labels:
                    labels.append(label)
                note = (marker.get("payment_note") or "").strip()
                if note and note not in notes:
                    notes.append(note)

            chain["payment_period_label"] = " | ".join(labels)
            chain["payment_period_note"] = " | ".join(notes)


def _load_payment_period_markers(conn, person_id: int, year: int, month: int, housing_filter: int | None) -> list[dict]:
    params: list = [person_id, date(year, month, 1)]
    if month == 12:
        end_date = date(year + 1, 1, 1)
    else:
        end_date = date(year, month + 1, 1)
    params.append(end_date)
    housing_sql = ""
    if housing_filter is not None:
        housing_sql = " AND ap.housing_array_id = %s"
        params.append(housing_filter)

    rows = conn.execute(f"""
        SELECT tr.date, tr.start_time, tr.end_time,
               tr.payment_year, tr.payment_month, tr.payment_note
        FROM time_reports tr
        JOIN apartments ap ON ap.id = tr.apartment_id
        WHERE tr.person_id = %s
          AND tr.date >= %s AND tr.date < %s
          AND tr.payment_year IS NOT NULL
          AND tr.payment_month IS NOT NULL
          AND (tr.payment_year != EXTRACT(YEAR FROM tr.date)::int
               OR tr.payment_month != EXTRACT(MONTH FROM tr.date)::int)
          {housing_sql}
    """, tuple(params)).fetchall()

    markers = []
    for row in rows:
        markers.extend(_marked_payment_windows_for_report(dict(row), year, month))
    return markers


def _chain_paid_minutes(chain: dict) -> tuple[float, float]:
    """מחזיר (דקות עבודה לתצוגה, דקות כוננות לתצוגה) לפי מקור החישוב."""
    total_minutes = chain.get("total_minutes", 0) or 0
    chain_type = chain.get("type", "work")

    if chain_type == "standby":
        return 0.0, float(total_minutes)
    if chain_type == "sick":
        sick_rate = (chain.get("sick_rate_percent", 100) or 0) / 100
        return float(total_minutes) * sick_rate, 0.0
    return float(total_minutes), 0.0


def _prioritized_overlap_rows(chain: dict, overlaps: list[tuple[dict, int]]) -> list[tuple[dict, int]]:
    """
    בחפיפה בין משמרת ארוכה לשורה נקודתית, השורה הנקודתית מקבלת את השעות שלה.

    זה משפיע רק על תצוגת שורות הדוח. סה"כ השעות נשאר לפי מנוע השכר.
    """
    chain_shift_id = chain.get("shift_id")
    if chain_shift_id not in DISPLAY_PRIORITY_SHIFT_IDS:
        return overlaps

    priority_overlaps = [
        (row, overlap)
        for row, overlap in overlaps
        if row.get("_allocation_shift_type_id") == chain_shift_id
    ]
    return priority_overlaps or overlaps


def _apply_calculated_hours_to_shift_rows(shifts_data: list[dict], daily_segments: list[dict]) -> tuple[float, int]:
    """
    התאמת עמודות עבודה/כוננות בשורות דוח המשמרות למנוע החישוב בלי לשנות את מבנה הדוח.

    השורות נשארות שורות דיווח. ההקצאה נעשית לפי חפיפת זמן מול רצפי החישוב של אותו יום עבודה.
    """
    rows_by_day: dict[date, list[dict]] = {}
    for row in shifts_data:
        row["_calc_by_day"] = {}
        windows = row.get("_allocation_windows", [])
        if windows:
            for day, _start, _end in windows:
                rows_by_day.setdefault(day, []).append(row)
        elif row.get("_allocation_no_time_day") is not None:
            rows_by_day.setdefault(row["_allocation_no_time_day"], []).append(row)

    for day in daily_segments:
        day_date = day.get("date_obj")
        if day_date is None:
            continue
        day_rows = rows_by_day.get(day_date, [])
        if not day_rows:
            continue

        def add_row_minutes(row: dict, work_minutes: float = 0.0, standby_minutes: float = 0.0) -> None:
            day_alloc = row["_calc_by_day"].setdefault(day_date, {"work": 0.0, "standby": 0.0})
            day_alloc["work"] += work_minutes
            day_alloc["standby"] += standby_minutes

        for chain in day.get("chains", []):
            chain_start = chain.get("start_time")
            chain_end = chain.get("end_time")
            if not chain_start or not chain_end:
                continue

            calc_work_minutes, calc_standby_minutes = _chain_paid_minutes(chain)
            calc_minutes = calc_work_minutes + calc_standby_minutes
            if calc_minutes <= 0:
                continue

            chain_axis_start, chain_axis_end = _workday_axis_interval(chain_start, chain_end)
            chain_duration = max(0, chain_axis_end - chain_axis_start)
            if chain_duration <= 0:
                continue

            overlaps: list[tuple[dict, int]] = []
            for row in day_rows:
                overlap = 0
                for window_day, row_start, row_end in row.get("_allocation_windows", []):
                    if window_day != day_date:
                        continue
                    overlap += max(0, min(chain_axis_end, row_end) - max(chain_axis_start, row_start))
                if overlap > 0:
                    overlaps.append((row, overlap))

            if not overlaps:
                chain_type = chain.get("type", "work")
                candidate_rows = [
                    row for row in day_rows
                    if not row.get("_allocation_windows")
                    and (
                        chain_type == "work"
                        or (chain_type == "sick" and "מחלה" in (row.get("shift_type") or ""))
                        or (chain_type == "vacation" and "חופשה" in (row.get("shift_type") or ""))
                    )
                ]
                if not candidate_rows:
                    continue

                target_row = candidate_rows[0]
                add_row_minutes(target_row, calc_work_minutes, calc_standby_minutes)
                continue

            allocation_overlaps = _prioritized_overlap_rows(chain, overlaps)
            total_overlap = sum(overlap for _row, overlap in allocation_overlaps)
            if total_overlap <= 0:
                continue

            work_ratio = calc_work_minutes / chain_duration
            standby_ratio = calc_standby_minutes / chain_duration
            for row, overlap in allocation_overlaps:
                weight = overlap / total_overlap
                add_row_minutes(
                    row,
                    calc_work_minutes * weight if total_overlap != chain_duration else overlap * work_ratio,
                    calc_standby_minutes * weight if total_overlap != chain_duration else overlap * standby_ratio,
                )

        target_work_minutes = day.get("total_minutes_no_standby", 0) or 0
        for chain in day.get("chains", []):
            if chain.get("type") == "sick":
                sick_rate = (chain.get("sick_rate_percent", 100) or 0) / 100
                target_work_minutes -= (chain.get("total_minutes", 0) or 0) * (1 - sick_rate)

        current_work_minutes = sum(
            (row.get("_calc_by_day", {}).get(day_date, {}) or {}).get("work", 0.0)
            for row in day_rows
        )
        work_diff = round(target_work_minutes - current_work_minutes, 6)
        if abs(work_diff) > 0.000001:
            adjustable_rows = [
                row for row in day_rows
                if ((row.get("_calc_by_day", {}).get(day_date, {}) or {}).get("work", 0.0) > 0)
            ]
            if work_diff > 0:
                target_row = adjustable_rows[-1] if adjustable_rows else day_rows[-1]
                add_row_minutes(target_row, work_diff, 0.0)
            else:
                remaining_reduction = abs(work_diff)
                for row in reversed(adjustable_rows):
                    current = (row.get("_calc_by_day", {}).get(day_date, {}) or {}).get("work", 0.0)
                    reduction = min(current, remaining_reduction)
                    row["_calc_by_day"][day_date]["work"] = current - reduction
                    remaining_reduction -= reduction
                    if remaining_reduction <= 0.000001:
                        break

    total_work_hours = 0.0
    standby_count = 0
    for row in shifts_data:
        row_work_minutes = sum(day_alloc.get("work", 0.0) for day_alloc in row.get("_calc_by_day", {}).values())
        row_standby_minutes = sum(day_alloc.get("standby", 0.0) for day_alloc in row.get("_calc_by_day", {}).values())
        work_hours = round(row_work_minutes / 60, 2)
        standby_hours = round(row_standby_minutes / 60, 2)
        row["work_hours"] = work_hours
        row["standby_hours"] = standby_hours
        total_work_hours += work_hours
        if standby_hours > 0:
            standby_count += 1

    target_work_hours = 0.0
    target_standby_hours = 0.0
    for day in daily_segments:
        target_work_minutes = day.get("total_minutes_no_standby", 0) or 0
        for chain in day.get("chains", []):
            if chain.get("type") == "sick":
                sick_rate = (chain.get("sick_rate_percent", 100) or 0) / 100
                target_work_minutes -= (chain.get("total_minutes", 0) or 0) * (1 - sick_rate)
            elif chain.get("type") == "standby":
                target_standby_hours += (chain.get("total_minutes", 0) or 0) / 60
        target_work_hours += target_work_minutes / 60

    def close_rounding_gap(field: str, target_hours: float) -> None:
        current_hours = round(sum(row.get(field, 0.0) or 0.0 for row in shifts_data), 2)
        diff = round(round(target_hours, 2) - current_hours, 2)
        if diff == 0:
            return
        for row in reversed(shifts_data):
            if row.get(field, 0.0) > 0:
                row[field] = round((row.get(field, 0.0) or 0.0) + diff, 2)
                return

    close_rounding_gap("work_hours", target_work_hours)
    close_rounding_gap("standby_hours", target_standby_hours)
    total_work_hours = round(sum(row.get("work_hours", 0.0) or 0.0 for row in shifts_data), 2)
    standby_count = sum(1 for row in shifts_data if (row.get("standby_hours", 0.0) or 0.0) > 0)

    for key in ("_calc_by_day", "_allocation_windows", "_allocation_no_time_day", "_allocation_shift_type_id"):
        for row in shifts_data:
            row.pop(key, None)

    return round(total_work_hours, 2), standby_count


def _summarize_display_chains(chains: list[dict]) -> dict:
    """סיכומי תצוגה לשורות רצפים שמוצגות בפועל."""
    summary = {
        "payment": 0.0,
        "calc100": 0.0,
        "calc125": 0.0,
        "calc150": 0.0,
        "calc175": 0.0,
        "calc200": 0.0,
        "total_minutes": 0.0,
        "total_minutes_no_standby": 0.0,
        "has_work": False,
    }

    for chain in chains:
        total_minutes = chain.get("total_minutes", 0) or 0
        chain_type = chain.get("type")

        summary["total_minutes"] += total_minutes

        if chain_type == "standby":
            continue

        summary["payment"] += chain.get("payment", 0) or 0
        summary["calc100"] += chain.get("calc100", 0) or 0
        summary["calc125"] += chain.get("calc125", 0) or 0
        summary["calc150"] += chain.get("calc150", 0) or 0
        summary["calc175"] += chain.get("calc175", 0) or 0
        summary["calc200"] += chain.get("calc200", 0) or 0
        summary["total_minutes_no_standby"] += total_minutes
        if chain_type == "work":
            summary["has_work"] = True

    return summary


def _prepare_daily_segments_for_display(daily_segments: list[dict]) -> list[dict]:
    """
    הכנת רצפים לתצוגה בלי לשנות את הסדר הכרונולוגי.

    דירת השלמות מוצגת בתוך היום המקורי שלה כמו כל דירה אחרת.
    """
    display_days: list[dict] = []

    for day in daily_segments:
        display_day = dict(day)
        display_chains: list[dict] = []
        day_token = day.get("date_obj").isoformat() if day.get("date_obj") else day.get("day", "")

        for chain in day.get("chains", []):
            display_chain = dict(chain)
            display_chain["display_group_token"] = day_token
            display_chain["is_completion_apartment"] = _is_completion_apartment(
                apartment_name=display_chain.get("apartment_name")
            )
            display_chains.append(display_chain)

        display_day["chains"] = display_chains
        display_days.append(display_day)

    return display_days


def _hide_public_payment_period_notes(daily_segments: list[dict]) -> None:
    """בדוח רצפים שנשלח למדריך משאירים את חודש התשלום בלי הערת תשלום פנימית."""
    for day in daily_segments:
        for chain in day.get("chains", []):
            if chain.get("payment_period_note"):
                chain["payment_period_note"] = ""


def guide_view(
    request: Request,
    person_id: int,
    month: Optional[int] = None,
    year: Optional[int] = None
) -> HTMLResponse:
    """Detailed guide view with full monthly report."""
    # בדיקת הרשאה - מנהל מסגרת יכול לראות רק מדריכים מהמערך שלו
    housing_filter = get_housing_array_filter()
    _validate_guide_access(person_id, housing_filter)

    func_start_time = time.time()
    logger.info(f"Starting guide_view for person_id={person_id}, {month}/{year}")

    conn_start = time.time()
    with get_conn() as conn:
        conn_time = time.time() - conn_start
        logger.info(f"Database connection took: {conn_time:.4f}s")

        # שכר מינימום יישלף בהמשך לפי החודש הנבחר

        person = conn.execute(
            """
            SELECT p.id, p.name, p.phone, p.email, p.type, p.is_active, p.start_date, p.meirav_code, p.id_number,
                   e.code as employer_code, e.name as employer_name
            FROM people p
            LEFT JOIN employers e ON p.employer_id = e.id
            WHERE p.id = %s
            """,
            (person_id,),
        ).fetchone()
        if not person:
            raise HTTPException(status_code=404, detail="מדריך לא נמצא")

        # Fetch payment codes early to avoid connection issues later
        payment_start = time.time()
        payment_codes = get_payment_codes(conn.conn)
        logger.info(f"get_payment_codes took: {time.time() - payment_start:.4f}s")
        if not payment_codes:
            # Try once more with a fresh connection if first fetch failed
            try:
                with get_conn() as temp_conn:
                    payment_codes = get_payment_codes(temp_conn.conn)
            except Exception as e:
                logger.warning(f"Secondary fetch of payment codes failed: {e}")

        # Optimized: Fetch available months
        months_start = time.time()
        months = get_available_months_for_person(conn.conn, person_id)
        logger.info(f"get_available_months_for_person took: {time.time() - months_start:.4f}s")

        # Prepare months options for template
        months_options = [{"year": y, "month": m, "label": f"{m:02d}/{y}"} for y, m in months]

        shabbat_cache = None
        if not months:
            selected_year, selected_month = year or datetime.now().year, month or datetime.now().month
            # שליפת שכר מינימום לפי החודש הנבחר
            MINIMUM_WAGE = get_minimum_wage_for_month(conn.conn, selected_year, selected_month)
            daily_segments = []
            monthly_totals = {
                "total_hours": 0.0,
                "calc100": 0.0,
                "calc125": 0.0,
                "calc150": 0.0,
                "calc150_shabbat": 0.0,
                "calc150_shabbat_100": 0.0,
                "calc150_shabbat_50": 0.0,
                "calc150_overtime": 0.0,
                "calc175": 0.0,
                "calc200": 0.0,
                "vacation_minutes": 0.0,
                "vacation_payment": 0.0,
                "travel": 0.0,
                "extras": 0.0,
                "sick_days_accrued": 0.0,
                "vacation_days_accrued": 0.0,
                "payment": 0.0,
                "actual_work_days": 0.0,
                "vacation_days_taken": 0.0,
                "standby": 0.0,
                "standby_payment": 0.0,
            }
        else:
            # Select month/year
            if month is None or year is None:
                selected_year, selected_month = months[-1]
            else:
                selected_year, selected_month = year, month

            # שליפת שכר מינימום לפי החודש הנבחר
            wage_start = time.time()
            MINIMUM_WAGE = get_minimum_wage_for_month(conn.conn, selected_year, selected_month)
            logger.info(f"get_minimum_wage_for_month took: {time.time() - wage_start:.4f}s, value={MINIMUM_WAGE} for {selected_year}/{selected_month}")

            # Get monthly data
            shabbat_start = time.time()
            shabbat_cache = get_shabbat_times_cache(conn.conn)
            logger.info(f"get_shabbat_times_cache took: {time.time() - shabbat_start:.4f}s")

            segments_calc_start = time.time()
            daily_segments, person_name = get_daily_segments_data(
                conn, person_id, selected_year, selected_month, shabbat_cache, MINIMUM_WAGE,
                include_deferred_payment_items=True,
            )
            logger.info(f"get_daily_segments_data took: {time.time() - segments_calc_start:.4f}s")

            # חישוב monthly_totals ממקור אחד - daily_segments
            # זה מחליף את calculate_person_monthly_totals והדריסות הידניות
            totals_start = time.time()
            payable_daily_segments, _ = get_daily_segments_data(
                conn, person_id, selected_year, selected_month, shabbat_cache, MINIMUM_WAGE
            )
            monthly_totals = aggregate_daily_segments_to_monthly(
                conn, payable_daily_segments, person_id, selected_year, selected_month, MINIMUM_WAGE,
                housing_filter=housing_filter,
            )
            logger.info(f"aggregate_daily_segments_to_monthly took: {time.time() - totals_start:.4f}s")

            _inject_holiday_payment(
                conn, monthly_totals, person_id,
                selected_year, selected_month, shabbat_cache,
                MINIMUM_WAGE, housing_filter,
            )
            _inject_recovery_pay(
                conn, monthly_totals, person_id,
                selected_year, selected_month, housing_filter,
            )
            _inject_clothing_pay(
                conn, monthly_totals, person_id,
                selected_year, selected_month, housing_filter,
            )

            # אישור אוטומטי של נסיעות מדריך מחליף
            start_dt, end_dt = month_range_ts(selected_year, selected_month)
            auto_approve_substitute_travel(conn.conn, person_id, start_dt.date(), end_dt.date())

            payment_period_markers = _load_payment_period_markers(
                conn, person_id, selected_year, selected_month, housing_filter
            )
            _apply_payment_period_markers_to_chains(daily_segments, payment_period_markers)

        completion_result = build_approved_completion_gesher_rows(
            conn,
            selected_year,
            selected_month,
            company_code=person.get("employer_code"),
            housing_array_id=housing_filter,
            person_ids={person_id},
        )
        apply_completion_rows_to_monthly_totals(
            monthly_totals,
            completion_result["rows"],
            person_id=person_id,
            employee_code=person.get("meirav_code"),
        )
        existing_keys = {code.get("internal_key") for code in payment_codes}
        for display_order, (symbol, internal_key, display_name) in enumerate((
            ("253", "completion_non_pension", "הפרשי השלמות לא לפנסיה"),
            ("317", "completion_pension", "הפרשי השלמות לפנסיה"),
            ("331", "completion_sick_pay", "תשלום מחלה רטרו"),
            ("332", "completion_vacation_pay", "תשלום חופשה רטרו"),
            ("414", "completion_sick_days", "ניצול מחלה רטרו"),
            ("427", "completion_vacation_days", "ניצול חופשה רטרו"),
            ("410", "completion_sick_entitlement", "זכות מחלה רטרו"),
            ("799", "completion_vacation_entitlement", "זכות חופשה רטרו"),
        ), start=190):
            if internal_key not in existing_keys:
                payment_codes.append({
                    "internal_key": internal_key,
                    "display_name": display_name,
                    "merav_code": symbol,
                    "display_order": display_order,
                })

        daily_segments = _prepare_daily_segments_for_display(daily_segments)
        monthly_report = prepare_guide_pdf_data(
            conn,
            person_id,
            selected_year,
            selected_month,
            housing_filter,
            completion_rows=completion_result["rows"],
        )
        if not monthly_report:
            last_day = calendar.monthrange(selected_year, selected_month)[1]
            monthly_report = {
                "person": {
                    "id": person["id"],
                    "name": person["name"],
                    "email": person["email"],
                    "type": person["type"],
                    "meirav_code": person.get("meirav_code"),
                    "id_number": person.get("id_number"),
                },
                "shifts_data": [],
                "payments_data": [],
                "completion_payments_data": [],
                "total_work_hours": 0.0,
                "standby_count": 0,
                "total_additions": 0.0,
                "total_additions_no_travel": 0.0,
                "total_salary": 0.0,
                "period_start": f"01/{selected_month:02d}/{str(selected_year)[2:]}",
                "period_end": f"{last_day}/{selected_month:02d}/{str(selected_year)[2:]}",
                "generation_time": datetime.now(config.LOCAL_TZ).strftime("%H:%M:%S %d.%m.%Y"),
                "variable_shifts": [],
                "variable_rate_total": 0.0,
            }

        guide_notes = _fetch_notes(conn, person_id, selected_year, selected_month)
        if shabbat_cache is None:
            shabbat_cache = get_shabbat_times_cache(conn.conn)
        holiday_payment_setup = get_holiday_payment_setup(
            conn.conn, selected_year, selected_month, shabbat_cache, housing_filter,
        )
        holiday_payment_chain_summary = _build_holiday_payment_chain_summary(
            conn, person_id, selected_year, selected_month, shabbat_cache,
            MINIMUM_WAGE, housing_filter,
        )

        # בדיקת מדריך במספר מערכי דיור
        other_housing_arrays: list[str] = []
        if selected_year and selected_month:
            start_dt_date, end_dt_date = month_range_ts(selected_year, selected_month)
            multi = get_multi_housing_guides(conn, start_dt_date.date(), end_dt_date.date())
            if person_id in multi:
                other_housing_arrays = multi[person_id]

    # Calculate total standby count
    total_standby_count = monthly_totals.get("standby", 0)

    # Get unique years for dropdown
    years = sorted(set(m["year"] for m in months_options), reverse=True) if months_options else [selected_year]

    render_start = time.time()
    response = templates.TemplateResponse(
        "guide.html",
        {
            "request": request,
            "person": person,
            "months": months_options,
            "years": years,
            "selected_year": selected_year,
            "selected_month": selected_month,
            "daily_segments": daily_segments,
            "monthly_totals": monthly_totals,
            "annual_payments": _annual_payments_for_report(monthly_totals),
            "monthly_report": monthly_report,
            "payment_codes": payment_codes or {},
            "completion_days_keys": completion_days_total_keys(),
            "minimum_wage": MINIMUM_WAGE,
            "total_standby_count": total_standby_count,
            "guide_notes": guide_notes,
            "other_housing_arrays": other_housing_arrays,
            "holiday_payment_setup": holiday_payment_setup,
            "holiday_payment_chain_summary": holiday_payment_chain_summary,
            "approved_completion_events_count": len(completion_result["selected_events"]),
            "completion_status_token": create_action_token(request, "completion_status"),
        },
    )
    render_time = time.time() - render_start
    logger.info(f"Template rendering took: {render_time:.4f}s")

    total_time = time.time() - func_start_time
    logger.info(f"Total guide_view execution time: {total_time:.4f}s")

    return response


def guide_history_view(
    request: Request,
    person_id: int,
    month: Optional[int] = None,
    year: Optional[int] = None,
) -> HTMLResponse:
    """Read-only audit history for a guide in the selected work month."""
    housing_filter = get_housing_array_filter()
    _validate_guide_access(person_id, housing_filter)

    with get_conn() as conn:
        person = conn.execute(
            """
            SELECT p.id, p.name, p.meirav_code, p.id_number, p.type,
                   e.code AS employer_code, e.name AS employer_name
            FROM people p
            LEFT JOIN employers e ON p.employer_id = e.id
            WHERE p.id = %s
            """,
            (person_id,),
        ).fetchone()
        if not person:
            raise HTTPException(status_code=404, detail="מדריך לא נמצא")

        months = get_available_months_for_person(conn.conn, person_id)
        months_options = [{"year": y, "month": m, "label": f"{m:02d}/{y}"} for y, m in months]
        if month is None or year is None:
            if months:
                selected_year, selected_month = months[-1]
            else:
                selected_year, selected_month = get_default_period(request)
        else:
            selected_year, selected_month = year, month

        years = sorted(set(m["year"] for m in months_options), reverse=True) if months_options else [selected_year]
        events = _fetch_guide_audit_events(conn, person_id, selected_year, selected_month)

    return templates.TemplateResponse(
        "guide_history.html",
        {
            "request": request,
            "person": person,
            "months": months_options,
            "years": years,
            "selected_year": selected_year,
            "selected_month": selected_month,
            "events": events,
        },
    )


def _get_hebrew_day_name(date_obj: date) -> str:
    """המרת תאריך ליום בשבוע בעברית."""
    days = ["ב", "ג", "ד", "ה", "ו", "ש", "א"]  # Monday=0 ... Sunday=6
    return days[date_obj.weekday()]


def shifts_report_pdf(
    request: Request,
    person_id: int,
    month: Optional[int] = None,
    year: Optional[int] = None
) -> Response:
    """
    הורדת דוח משמרות כ-PDF.
    """
    housing_filter = get_housing_array_filter()
    _validate_guide_access(person_id, housing_filter)

    with get_conn() as conn:
        if month is None or year is None:
            now = datetime.now(config.LOCAL_TZ)
            year, month = now.year, now.month

        person = conn.execute(
            "SELECT id, name FROM people WHERE id = %s",
            (person_id,),
        ).fetchone()
        if not person:
            raise HTTPException(status_code=404, detail="מדריך לא נמצא")

    # יצירת PDF (ללא צורך ב-session token - הנתונים נשלפים ישירות)
    pdf_bytes = _generate_shifts_pdf(person_id, year, month)

    if not pdf_bytes:
        raise HTTPException(status_code=500, detail="שגיאה ביצירת PDF")

    # URL-encode Hebrew filename for Content-Disposition header
    from urllib.parse import quote
    filename = f"דוח_משמרות_{person['name']}_{month:02d}_{year}.pdf"
    filename_encoded = quote(filename, safe='')

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{filename_encoded}"
        }
    )


def prepare_guide_pdf_data(
    conn,
    person_id: int,
    year: int,
    month: int,
    housing_filter: Optional[int] = None,
    public_report: bool = True,
    completion_rows: Optional[list[dict[str, Any]]] = None,
) -> Optional[Dict]:
    """
    הכנת נתונים לדוח PDF של מדריך.

    Args:
        conn: חיבור לדאטאבייס
        person_id: מזהה המדריך
        year: שנה
        month: חודש
        housing_filter: מזהה מערך דיור לסינון (None = ללא סינון)
        public_report: מסנן הערות לפי רשימת ההערות המותרות בדוח משמרות

    Returns:
        Dict עם כל הנתונים הנדרשים לתבנית guide_shifts_pdf.html, או None אם המדריך לא נמצא
    """
    import calendar
    from core.time_utils import get_shabbat_times_cache
    from core.history import get_minimum_wage_for_month

    person = conn.execute(
        """
        SELECT p.id, p.name, p.email, p.type, p.meirav_code, p.id_number,
               COALESCE(e.code, '001') AS employer_code
        FROM people p
        LEFT JOIN employers e ON e.id = p.employer_id
        WHERE p.id = %s
        """,
        (person_id,)
    ).fetchone()

    if not person:
        return None

    # תאריכי החודש
    start_dt, end_dt = month_range_ts(year, month)
    start_date = start_dt.date()
    end_date = end_dt.date()

    # שליפת משמרות (עם סינון דירות למערך כשמוגדר פילטר — תואם לחישוב הסגמנטים)
    if housing_filter is not None:
        reports = conn.execute("""
            SELECT
                tr.id, tr.date, tr.start_time, tr.end_time, tr.shift_type_id,
                tr.apartment_id,
                tr.rate_apartment_type_id, tr.asd_night_marking,
                tr.description,
                tr.payment_year, tr.payment_month, tr.payment_note,
                a.apartment_type_id,
                a.housing_array_id,
                st.name AS shift_type_name,
                a.name AS apartment_name,
                rate_at.name AS rate_apartment_type_name
            FROM time_reports tr
            LEFT JOIN shift_types st ON tr.shift_type_id = st.id
            LEFT JOIN apartments a ON tr.apartment_id = a.id
            LEFT JOIN apartment_types rate_at ON rate_at.id = tr.rate_apartment_type_id
            WHERE tr.person_id = %s
              AND tr.date >= %s AND tr.date < %s
              AND (a.id IS NULL OR a.housing_array_id = %s)
            ORDER BY tr.date, tr.start_time
        """, (person_id, start_date, end_date, housing_filter)).fetchall()
    else:
        reports = conn.execute("""
            SELECT
                tr.id, tr.date, tr.start_time, tr.end_time, tr.shift_type_id,
                tr.apartment_id,
                tr.rate_apartment_type_id, tr.asd_night_marking,
                tr.description,
                tr.payment_year, tr.payment_month, tr.payment_note,
                a.apartment_type_id,
                a.housing_array_id,
                st.name AS shift_type_name,
                a.name AS apartment_name,
                rate_at.name AS rate_apartment_type_name
            FROM time_reports tr
            LEFT JOIN shift_types st ON tr.shift_type_id = st.id
            LEFT JOIN apartments a ON tr.apartment_id = a.id
            LEFT JOIN apartment_types rate_at ON rate_at.id = tr.rate_apartment_type_id
            WHERE tr.person_id = %s
              AND tr.date >= %s AND tr.date < %s
            ORDER BY tr.date, tr.start_time
        """, (person_id, start_date, end_date)).fetchall()

    reports = [
        report for report in reports
        if not should_exclude_asd_completion_report(
            year,
            month,
            report.get("housing_array_id"),
            report.get("apartment_id"),
        )
    ]
    # סוג הדירה בחודש הדיווח (כמו בחישוב השכר) - קובע ערות בלילה ותווית ASD
    month_apartment_types = get_all_apartment_types_for_month(
        conn, list({r["apartment_id"] for r in reports if r.get("apartment_id")}), year, month
    )
    for report in reports:
        if report.get("apartment_id") in month_apartment_types:
            report["apartment_type_id"] = month_apartment_types[report["apartment_id"]]

    # שליפת סגמנטים
    shift_ids = list({r["shift_type_id"] for r in reports if r["shift_type_id"]})
    segments_by_shift = {}
    if shift_ids:
        placeholders = ",".join(["%s"] * len(shift_ids))
        segments = conn.execute(f"""
            SELECT shift_type_id, segment_type, start_time, end_time
            FROM shift_time_segments
            WHERE shift_type_id IN ({placeholders})
            ORDER BY shift_type_id, order_index
        """, tuple(shift_ids)).fetchall()
        for seg in segments:
            segments_by_shift.setdefault(seg["shift_type_id"], []).append(seg)

    shabbat_cache = get_shabbat_times_cache(conn.conn if hasattr(conn, "conn") else conn)

    # בניית שורות הדוח
    shifts_data = []
    total_work_hours = 0.0
    standby_count = 0

    def _build_apartment_display_simple(r: dict) -> str:
        """בונה שם דירה עם סוג תשלום שונה אם קיים."""
        apt_name = r.get("apartment_name") or ""
        rate_type_name = r.get("rate_apartment_type_name")
        if rate_type_name and r.get("rate_apartment_type_id") != r.get("apartment_type_id"):
            return f"{apt_name} (משולם כ: {rate_type_name})"
        return apt_name

    def _asd_night_note_pdf(r: dict) -> str:
        """תווית ASD לילה לפי סוג דירה."""
        if not r.get("asd_night_marking"):
            return ""
        apt_type = r.get("apartment_type_id")
        if apt_type == HIGH_FUNCTIONING_APT_TYPE:
            return "שינה בסלון"
        if apt_type in NIGHT_WAKEFULNESS_APT_TYPES:
            return "ערות בלילה"
        return ""

    def _payment_period_label_for_report(r: dict) -> str:
        payment_year = r.get("payment_year")
        payment_month = r.get("payment_month")
        if not payment_year or not payment_month:
            return ""
        report_date = r.get("date")
        if isinstance(report_date, datetime):
            report_date = report_date.date()
        if not isinstance(report_date, date):
            return ""
        if int(payment_year) == report_date.year and int(payment_month) == report_date.month:
            return ""
        return f"לתשלום ב-{int(payment_month):02d}/{int(payment_year)}"

    def _compose_shift_note(r: dict) -> str:
        """שילוב הערת הדיווח, סימון חודש תשלום והערת ASD לעמודת ההערה בדוח."""
        note_parts: list[str] = []
        description = (r.get("description") or "").strip()
        payment_period_label = _payment_period_label_for_report(r)
        payment_note = (r.get("payment_note") or "").strip()
        asd_note = _asd_night_note_pdf(r)

        if payment_period_label:
            note_parts.append(payment_period_label)
        if public_report:
            public_note_parts = []
            if payment_period_label:
                public_note_parts.append(payment_period_label)
            if asd_note:
                public_note_parts.append(asd_note)
            return " | ".join(public_note_parts)
        if description:
            note_parts.insert(0, description)
        if payment_note and payment_note not in note_parts:
            note_parts.append(payment_note)
        if asd_note and asd_note not in note_parts:
            note_parts.append(asd_note)

        return " | ".join(note_parts)

    def _is_payment_period_completion(r: dict) -> bool:
        return bool(_payment_period_label_for_report(r))

    def _is_asd_apartment_pdf(r: dict) -> bool:
        """האם הדירה שייכת למערך ASD."""
        return is_asd_housing_array(r.get("housing_array_id"))

    for r in reports:
        r_date = r["date"]
        if isinstance(r_date, datetime):
            r_date = r_date.date()

        # עיבוד שם סוג משמרת (הסרת המילה "משמרת")
        shift_name = r["shift_type_name"] or ""
        if shift_name.startswith("משמרת "):
            shift_name = shift_name[len("משמרת "):]

        # בדיקה אם זו משמרת תגבור עם מקטעים
        is_tagbor = "תגבור" in shift_name
        segment_list = segments_by_shift.get(r["shift_type_id"], [])

        if is_tagbor and segment_list and r["start_time"] and r["end_time"]:
            # תצוגה מיוחדת למשמרת תגבור - שורה לכל מקטע
            from core.shift_hours import calculate_tagbur_segments
            tagbur_segs = calculate_tagbur_segments(
                r["start_time"], r["end_time"],
                r["shift_type_id"], segments_by_shift,
                report_date=r_date,
                year=year,
                month=month,
                shabbat_cache=shabbat_cache,
            )
            for seg_data in tagbur_segs:
                work_hours = seg_data["work_hours"]
                standby_hours = seg_data["standby_hours"]
                alloc_start, alloc_end = _workday_axis_interval(
                    seg_data["display_start"], seg_data["display_end"]
                )
                total_work_hours += work_hours
                if standby_hours > 0:
                    standby_count += 1

                shifts_data.append({
                    "date": r_date.strftime("%d/%m/%y") if seg_data["is_first"] else "",
                    "day": _get_hebrew_day_name(r_date) if seg_data["is_first"] else "",
                    "apartment": _build_apartment_display_simple(r) if seg_data["is_first"] else "",
                    "apartment_id": r.get("apartment_id"),
                    "shift_type": shift_name if seg_data["is_first"] else "",
                    "start_time": seg_data["display_start"],
                    "end_time": seg_data["display_end"],
                    "work_hours": work_hours,
                    "standby_hours": standby_hours,
                    "note": _compose_shift_note(r) if seg_data["is_first"] else "",
                    "is_payment_period_completion": _is_payment_period_completion(r),
                    "tagbor_group": True,
                    "tagbor_first": seg_data["is_first"],
                    "tagbor_last": seg_data["is_last"],
                    "_allocation_windows": [(r_date, alloc_start, alloc_end)],
                    "_allocation_shift_type_id": r["shift_type_id"],
                })
        else:
            # חישוב שעות - פונקציה מרכזית (לילה/רגיל/ASD)
            from core.shift_hours import calculate_shift_hours
            work_hours, standby_hours = 0.0, 0.0
            if r["start_time"] and r["end_time"]:
                work_hours, standby_hours = calculate_shift_hours(
                    r["start_time"], r["end_time"],
                    r["shift_type_id"], segments_by_shift,
                    apartment_type_id=r.get("apartment_type_id"),
                    housing_array_id=r.get("housing_array_id"),
                    asd_night_marking=r.get("asd_night_marking"),
                )

            total_work_hours += work_hours
            if standby_hours > 0:
                standby_count += 1
            allocation_windows = []
            if r["start_time"] and r["end_time"]:
                allocation_windows = _allocation_windows_for_report(r_date, r["start_time"], r["end_time"])

            shifts_data.append({
                "date": r_date.strftime("%d/%m/%y"),
                "day": _get_hebrew_day_name(r_date),
                "apartment": _build_apartment_display_simple(r),
                "apartment_id": r.get("apartment_id"),
                "shift_type": shift_name,
                "start_time": r["start_time"][:5] if r["start_time"] else "",
                "end_time": r["end_time"][:5] if r["end_time"] else "",
                "work_hours": round(work_hours, 2),
                "standby_hours": round(standby_hours, 2),
                "note": _compose_shift_note(r),
                "is_payment_period_completion": _is_payment_period_completion(r),
                "_allocation_windows": allocation_windows,
                "_allocation_no_time_day": r_date if not allocation_windows else None,
                "_allocation_shift_type_id": r["shift_type_id"],
            })

    # שליפת תשלומים נוספים (לפי דירות במערך כשמוגדר פילטר)
    if housing_filter is not None:
        payment_comps = conn.execute("""
            SELECT
                pc.quantity, pc.rate, pc.description, pc.date,
                pc.apartment_id,
                pc.payment_year, pc.payment_month, pc.payment_note,
                pct.name AS component_type_name
            FROM payment_components pc
            LEFT JOIN payment_component_types pct ON pc.component_type_id = pct.id
            INNER JOIN apartments a ON pc.apartment_id = a.id
            WHERE pc.person_id = %s
              AND pc.date >= %s AND pc.date < %s
              AND a.housing_array_id = %s
            ORDER BY pc.date
        """, (person_id, start_date, end_date, housing_filter)).fetchall()
    else:
        payment_comps = conn.execute("""
            SELECT
                pc.quantity, pc.rate, pc.description, pc.date,
                pc.apartment_id,
                pc.payment_year, pc.payment_month, pc.payment_note,
                pct.name AS component_type_name
            FROM payment_components pc
            LEFT JOIN payment_component_types pct ON pc.component_type_id = pct.id
            WHERE pc.person_id = %s
              AND pc.date >= %s AND pc.date < %s
            ORDER BY pc.date
        """, (person_id, start_date, end_date)).fetchall()

    payments_by_type: Dict[tuple[str, str], dict] = {}
    completion_payments_by_type: Dict[tuple[str, str], dict] = {}
    total_additions = 0.0
    total_additions_no_travel = 0.0
    for pc in payment_comps:
        # תעריפים באגורות - מחלקים ב-100
        amount = (pc["quantity"] * pc["rate"]) / 100
        total_additions += amount
        type_name = pc["component_type_name"] or "אחר"
        # בדיקה אם זה נסיעות - אם כן, איחוד לשורה אחת ללא תיאור
        is_travel = "נסיעות" in type_name or "נסיעה" in type_name
        is_professional_support = "תומך מקצועי" in type_name
        if is_travel or is_professional_support:
            # נסיעות / תומך מקצועי - שורה אחת עם שם הסוג בלבד
            key = type_name
        elif pc["description"]:
            key = f"{type_name} - {pc['description']}"
        else:
            key = type_name
        payment_period_label = _payment_period_label_for_report(pc)
        payment_period_note = (pc.get("payment_note") or "").strip()
        note_parts = []
        if payment_period_label:
            note_parts.append(payment_period_label)
        if public_report:
            note_parts = []
            if payment_period_label:
                note_parts.append(payment_period_label)
            if payment_period_label and payment_period_note:
                note_parts.append(payment_period_note)
        elif payment_period_note:
            note_parts.append(payment_period_note)
        note = " | ".join(note_parts)
        # פיצול תשלומים: השלמות לחוד, רגילים לחוד
        target = completion_payments_by_type if _is_completion_apartment(apartment_id=pc.get("apartment_id")) else payments_by_type
        target_key = (key, note)
        if target_key not in target:
            target[target_key] = {
                "description": key,
                "note": note,
                "amount": 0.0,
                "is_payment_period_completion": bool(payment_period_label),
            }
        target[target_key]["amount"] += amount
        # חישוב תוספות ללא נסיעות
        if not is_travel:
            total_additions_no_travel += amount

    payments_data = [
        {
            "description": item["description"],
            "amount": round(item["amount"], 2),
            "note": item["note"],
            "is_payment_period_completion": item["is_payment_period_completion"],
        }
        for item in payments_by_type.values()
    ]
    completion_payments_data = [
        {
            "description": item["description"],
            "amount": round(item["amount"], 2),
            "note": item["note"],
            "is_payment_period_completion": item["is_payment_period_completion"],
        }
        for item in completion_payments_by_type.values()
    ]

    # חישוב תעריפים משתנים מ-daily_segments
    MINIMUM_WAGE = get_minimum_wage_for_month(conn.conn, year, month)
    shabbat_cache = get_shabbat_times_cache(conn.conn)

    daily_segments, _ = get_daily_segments_data(
        conn, person_id, year, month, shabbat_cache, MINIMUM_WAGE,
        include_deferred_payment_items=True,
    )
    payable_daily_segments, _ = get_daily_segments_data(
        conn, person_id, year, month, shabbat_cache, MINIMUM_WAGE
    )
    monthly_totals = aggregate_daily_segments_to_monthly(
        conn, payable_daily_segments, person_id, year, month, MINIMUM_WAGE,
        housing_filter=housing_filter,
    )
    _inject_holiday_payment(
        conn, monthly_totals, person_id,
        year, month, shabbat_cache,
        MINIMUM_WAGE, housing_filter,
    )
    _inject_recovery_pay(
        conn, monthly_totals, person_id,
        year, month, housing_filter,
    )
    _inject_clothing_pay(
        conn, monthly_totals, person_id,
        year, month, housing_filter,
    )
    if completion_rows is None:
        completion_result = build_approved_completion_gesher_rows(
            conn,
            year,
            month,
            company_code=person.get("employer_code"),
            housing_array_id=housing_filter,
            person_ids={person_id},
        )
        completion_rows = completion_result["rows"]
    apply_completion_rows_to_monthly_totals(
        monthly_totals,
        completion_rows,
        person_id=person_id,
        employee_code=person.get("meirav_code"),
    )
    completion_payments_data.extend(_completion_rows_for_guide_report(
        completion_rows,
        payment_year=year,
        payment_month=month,
    ))
    total_work_hours, standby_count = _apply_calculated_hours_to_shift_rows(
        shifts_data, daily_segments
    )

    # הוספת שורת תשלום חג לטבלת התשלומים
    if monthly_totals.get("holiday_payment"):
        hp_hours = monthly_totals.get("holiday_payment_hours", 0) or 0
        holiday_dates, _holiday_work_dates = get_holiday_payment_dates_in_month(
            conn.conn, year, month, shabbat_cache
        )
        holiday_count = len(holiday_dates)
        hp_details = monthly_totals.get("holiday_payment_details", []) or []
        apartment_ids = sorted({
            detail.get("apartment_id")
            for detail in hp_details
            if detail.get("apartment_id")
        })
        apartment_names = {}
        if apartment_ids:
            apt_rows = conn.execute(
                "SELECT id, name FROM apartments WHERE id = ANY(%s)",
                (apartment_ids,),
            ).fetchall()
            apartment_names = {row["id"]: row["name"] for row in apt_rows}
        hours_by_apartment = {}
        for detail in hp_details:
            apartment_id = detail.get("apartment_id")
            if not apartment_id:
                continue
            hours_by_apartment[apartment_id] = (
                hours_by_apartment.get(apartment_id, 0)
                + (detail.get("hours") or 0)
            )
        holiday_detail = "; ".join(
            f"{apartment_names.get(apartment_id, f'דירה {apartment_id}')}: {hours:.2f} שעות"
            for apartment_id, hours in sorted(
                hours_by_apartment.items(),
                key=lambda item: apartment_names.get(item[0], ""),
            )
        )
        payments_data.append({
            "description": f"תשלום חג ({holiday_count} חגים)",
            "detail": holiday_detail,
            "amount": round(monthly_totals["holiday_payment"], 2),
            "work_hours": round(hp_hours, 2),
        })
        total_additions += monthly_totals["holiday_payment"]
        total_additions_no_travel += monthly_totals["holiday_payment"]

    annual_payments = _annual_payments_for_report(monthly_totals)
    for payment in annual_payments:
        payments_data.append({
            "description": payment["name"],
            "amount": payment["amount"],
        })
        total_additions += payment["amount"]
        total_additions_no_travel += payment["amount"]

    # פירוט שורות תלוש/גשר שבהן יש פילוג תעריפים.
    # ב-ASD מציגים רק רכיבי שכר שבהם אותה שורת תלוש מורכבת מיותר מתעריף בסיס אחד.
    is_asd = housing_filter is not None and is_asd_housing_array(housing_filter)
    variable_shifts = []
    variable_rate_total_from_rows = 0.0  # סה"כ מחושב מהשורות המעוגלות
    show_asd_breakdown = False

    if is_asd:
        component_labels = {
            "calc100": "שעות רגילות (100%)",
            "calc125": "שעות נוספות (125%)",
            "calc150_overtime": "שעות נוספות (150%)",
            "calc150_shabbat_100": "שעות שבת - בסיס (100%)",
            "calc150_shabbat_50": "שעות שבת - תוספת (50%)",
            "calc175": "שעות שבת (175%)",
            "calc200": "שעות שבת (200%)",
        }
        component_multipliers = {
            "calc100": 1.0,
            "calc125": 1.25,
            "calc150_overtime": 1.5,
            "calc150_shabbat_100": 1.0,
            "calc150_shabbat_50": 0.5,
            "calc175": 1.75,
            "calc200": 2.0,
        }
        variable_by_component = {}

        def add_component_breakdown(component_key: str, minutes: int | float, chain: dict, rate: float) -> None:
            if minutes <= 0:
                return
            rounded_rate = round(rate, 2)
            apartment_type_name = (chain.get("apartment_type_name") or "").replace("דירה ", "").strip()
            supplement_parts = []
            apartment_supplement = chain.get("apartment_hourly_supplement_nis", 0) or 0
            if apartment_supplement > 0:
                supplement_parts.append(f"+{apartment_supplement:.2f} סוג דירה")
            asd_seniority_supplement = chain.get("asd_seniority_supplement_nis", 0) or 0
            if asd_seniority_supplement > 0:
                supplement_parts.append(f"+{asd_seniority_supplement:.2f} ותק ASD")
            reason = " | ".join([part for part in [apartment_type_name, ", ".join(supplement_parts)] if part]) or "-"
            group_key = (component_key, rounded_rate, reason)
            if group_key not in variable_by_component:
                variable_by_component[group_key] = {
                    "component_key": component_key,
                    "shift_name": component_labels[component_key],
                    "minutes": 0,
                    "payment": 0.0,
                    "rate": rounded_rate,
                    "multiplier": component_multipliers[component_key],
                    "reason": reason,
                }
            hours = round(minutes / 60, 2)
            variable_by_component[group_key]["minutes"] += minutes
            variable_by_component[group_key]["payment"] += hours * round(
                rounded_rate * component_multipliers[component_key], 2
            )

        for day in daily_segments:
            for chain in day.get("chains", []):
                if chain.get("type", "work") != "work":
                    continue
                chain_rate = chain.get("effective_rate", MINIMUM_WAGE) or MINIMUM_WAGE
                add_component_breakdown("calc100", chain.get("calc100", 0) or 0, chain, chain_rate)
                add_component_breakdown("calc125", chain.get("calc125", 0) or 0, chain, chain_rate)
                add_component_breakdown("calc150_overtime", chain.get("calc150_overtime", 0) or 0, chain, chain_rate)
                shabbat_150_minutes = chain.get("calc150_shabbat", 0) or 0
                add_component_breakdown("calc150_shabbat_100", shabbat_150_minutes, chain, chain_rate)
                add_component_breakdown("calc150_shabbat_50", shabbat_150_minutes, chain, chain_rate)
                add_component_breakdown("calc175", chain.get("calc175", 0) or 0, chain, chain_rate)
                add_component_breakdown("calc200", chain.get("calc200", 0) or 0, chain, chain_rate)

        component_rates = {}
        for (component_key, rate, _reason) in variable_by_component.keys():
            component_rates.setdefault(component_key, set()).add(rate)
        component_keys_with_multiple_rates = {
            component_key for component_key, rates in component_rates.items() if len(rates) > 1
        }
        show_asd_breakdown = bool(component_keys_with_multiple_rates)

        for data in variable_by_component.values():
            if data["component_key"] not in component_keys_with_multiple_rates:
                continue
            hours = round(data["minutes"] / 60, 2)
            payment = round(data["payment"], 1)
            base_payment = round(hours * data["rate"], 2)
            overtime_payment = round(payment - base_payment, 1)
            variable_shifts.append({
                "shift_name": data["shift_name"],
                "hours": hours,
                "rate": data["rate"],
                "overtime_payment": overtime_payment,
                "payment": payment,
                "reason": data["reason"],
            })
            variable_rate_total_from_rows += payment

    else:
        variable_by_shift = {}
        for day in daily_segments:
            for chain in day.get("chains", []):
                chain_shift_name = chain.get("shift_name", "") or ""
                chain_rate = chain.get("effective_rate", MINIMUM_WAGE) or MINIMUM_WAGE

                if not chain_shift_name:
                    continue

                is_special_hourly = chain.get("is_special_hourly", False)
                supplement = float(chain.get("hourly_wage_supplement", 0)) / 100
                is_variable_rate = is_special_hourly or abs(chain_rate - MINIMUM_WAGE - supplement) > 0.01
                if not is_variable_rate:
                    continue

                calc100 = chain.get("calc100", 0) or 0
                calc125 = chain.get("calc125", 0) or 0
                calc150 = chain.get("calc150", 0) or 0
                calc150_shabbat = chain.get("calc150_shabbat", 0) or 0
                calc175 = chain.get("calc175", 0) or 0
                calc200 = chain.get("calc200", 0) or 0
                total_minutes = calc100 + calc125 + calc150 + calc175 + calc200
                shabbat_minutes = calc150_shabbat + calc175 + calc200

                if total_minutes <= 0:
                    continue

                rounded_rate = round(chain_rate, 2)
                gesher_payment = (
                    round(calc100 / 60, 2) * 1.0 * rounded_rate +
                    round(calc125 / 60, 2) * 1.25 * rounded_rate +
                    round(calc150 / 60, 2) * 1.5 * rounded_rate +
                    round(calc175 / 60, 2) * 1.75 * rounded_rate +
                    round(calc200 / 60, 2) * 2.0 * rounded_rate +
                    (chain.get("escort_bonus_pay", 0) or 0)
                )

                group_key = (chain_shift_name, rounded_rate)
                if group_key not in variable_by_shift:
                    variable_by_shift[group_key] = {
                        "shift_name": chain_shift_name,
                        "minutes": 0,
                        "shabbat_minutes": 0,
                        "payment": 0,
                        "rate": rounded_rate,
                    }
                variable_by_shift[group_key]["minutes"] += total_minutes
                variable_by_shift[group_key]["shabbat_minutes"] += shabbat_minutes
                variable_by_shift[group_key]["payment"] += gesher_payment

        shift_name_rates = {}
        for (shift_name, rate), _data in variable_by_shift.items():
            shift_name_rates.setdefault(shift_name, set()).add(rate)
        shift_names_with_multiple_rates = {
            shift_name for shift_name, rates in shift_name_rates.items() if len(rates) > 1
        }

        for data in variable_by_shift.values():
            hours = round(data["minutes"] / 60, 2)
            payment = round(data["payment"], 1)
            rate = data["rate"]
            base_shift_name = data["shift_name"]
            if base_shift_name in shift_names_with_multiple_rates:
                is_shabbat = data["shabbat_minutes"] > (data["minutes"] * 0.5)
                display_name = f"{base_shift_name} (שבת)" if is_shabbat else f"{base_shift_name} (חול)"
            else:
                display_name = base_shift_name

            base_payment = round(hours * rate, 2)
            overtime_payment = round(payment - base_payment, 1)
            variable_shifts.append({
                "shift_name": display_name,
                "hours": hours,
                "rate": rate,
                "overtime_payment": overtime_payment,
                "payment": payment,
                "reason": "-",
            })
            variable_rate_total_from_rows += payment

    # חישוב תאריכי תקופה
    last_day = calendar.monthrange(year, month)[1]
    period_start = f"01/{month:02d}/{str(year)[2:]}"
    period_end = f"{last_day}/{month:02d}/{str(year)[2:]}"
    generation_time = datetime.now(config.LOCAL_TZ).strftime("%H:%M:%S %d.%m.%Y")

    summary_total_salary = monthly_totals.get("rounded_total", 0)
    # סה"כ תעריף משתנה - סכום הערכים המעוגלים המוצגים בטבלה
    variable_rate_total = round(variable_rate_total_from_rows, 1)
    shifts_data = _sort_shift_rows_for_display(shifts_data)
    payment_period_labels = sorted({
        (row.get("note") or "").split("|", 1)[0].strip()
        for row in shifts_data
        if row.get("is_payment_period_completion") and row.get("note")
    })
    for payment in payments_data + completion_payments_data:
        if payment.get("is_payment_period_completion") and payment.get("note"):
            label = (payment.get("note") or "").split("|", 1)[0].strip()
            if label and label not in payment_period_labels:
                payment_period_labels.append(label)
    payment_period_months = [
        label.replace("לתשלום ב-", "").strip()
        for label in payment_period_labels
        if label.startswith("לתשלום ב-")
    ]

    return {
        "person": dict(person),
        "shifts_data": shifts_data,
        "payments_data": payments_data,
        "annual_payments": annual_payments,
        "completion_payments_data": completion_payments_data,
        "total_work_hours": round(total_work_hours, 2),
        "standby_count": standby_count,
        "total_additions": round(total_additions, 2),
        "total_additions_no_travel": round(total_additions_no_travel, 2),
        "total_salary": round(summary_total_salary, 2),
        "period_start": period_start,
        "period_end": period_end,
        "generation_time": generation_time,
        "variable_shifts": variable_shifts,
        "variable_rate_total": variable_rate_total,
        "is_asd_multi_rate": is_asd and show_asd_breakdown,
        "payment_period_legend": (
            f"השורות המסומנות בצבע כתום הן השלמות ששולמו בחודש התשלום {', '.join(payment_period_months)}"
            if payment_period_months else ""
        ),
    }


def shifts_report_preview(
    request: Request,
    person_id: int,
    month: Optional[int] = None,
    year: Optional[int] = None
) -> HTMLResponse:
    """תצוגה מקדימה של דוח משמרות (זהה ל-PDF) — למשתמש מורשה לפי מערך דיור."""
    housing_filter = get_housing_array_filter()
    _validate_guide_access(person_id, housing_filter)

    if month is None or year is None:
        now = datetime.now(config.LOCAL_TZ)
        year, month = now.year, now.month

    with get_conn() as conn:
        pdf_data = prepare_guide_pdf_data(
            conn, person_id, year, month, housing_filter, public_report=True
        )

    if not pdf_data:
        raise HTTPException(status_code=404, detail="מדריך לא נמצא")

    return templates.TemplateResponse("guide_shifts_pdf.html", {
        "request": request,
        "show_total_salary": True,
        **pdf_data,
    })


def _generate_shifts_pdf(person_id: int, year: int, month: int, session_token: Optional[str] = None) -> Optional[bytes]:
    """
    יצירת PDF לדוח משמרות באמצעות Edge/Chrome headless.
    משתמש ב-prepare_guide_pdf_data להכנת הנתונים.

    Args:
        person_id: מזהה המדריך
        year: שנה
        month: חודש
        session_token: לא בשימוש (נשמר לתאימות)
    """
    from jinja2 import Environment, FileSystemLoader

    try:
        logger.info(f"Generating shifts PDF for person_id={person_id}, {month}/{year}")

        # הכנת נתונים באמצעות הפונקציה המשותפת
        with get_conn() as conn:
            hf = get_housing_array_filter()
            pdf_data = prepare_guide_pdf_data(
                conn, person_id, year, month, hf, public_report=True
            )

        if not pdf_data:
            logger.error(f"Person not found: {person_id}")
            return None

        # רנדור התבנית
        env = Environment(loader=FileSystemLoader(str(config.TEMPLATES_DIR)))
        template = env.get_template("guide_shifts_pdf.html")
        html_content = template.render(**pdf_data)

        return render_html_to_pdf_bytes(html_content)

    except Exception as e:
        logger.error(f"Error generating shifts PDF: {e}", exc_info=True)
        return None


async def shifts_report_email(
    request: Request,
    person_id: int,
    year: int,
    month: int
) -> JSONResponse:
    """
    שליחת דוח משמרות במייל.
    """
    import asyncio
    from services.email_service import get_email_settings, send_email_with_pdf

    try:
        housing_filter = get_housing_array_filter()
        _validate_guide_access(person_id, housing_filter)

        # קבלת פרטי מייל מותאמים מה-body
        custom_email = None
        custom_subject = ""
        extra_message = ""
        try:
            body = await request.json()
            custom_email = body.get('email')
            custom_subject = body.get('subject') or ""
            extra_message = body.get('extra_message') or ""
        except Exception:
            pass

    except HTTPException as e:
        return JSONResponse({"success": False, "error": e.detail}, status_code=e.status_code)
    except Exception as e:
        logger.error(f"Error in shifts_report_email setup: {e}", exc_info=True)
        return JSONResponse({"success": False, "error": GENERIC_ERROR})

    array_filter_for_thread = housing_filter

    def send_email_task(
        pid: int,
        y: int,
        m: int,
        email: Optional[str],
        subject_template: str,
        message_template: str,
    ) -> dict:
        """
        רץ בתהליכון: חובה לקבע את פילטר מערך הדיור ב-ContextVar
        (אחרת מנהל מסגרת לא מקבל את אותו חישוב כמו בבקשת HTTP).
        """
        set_housing_array_filter(array_filter_for_thread)
        try:
            with get_conn() as conn:
                settings = get_email_settings(conn)
                if not settings:
                    return {"success": False, "error": "הגדרות מייל לא נמצאו"}

                person = conn.execute(
                    "SELECT id, name, email FROM people WHERE id = %s",
                    (pid,)
                ).fetchone()

                if not person:
                    return {"success": False, "error": "מדריך לא נמצא"}

                target_email = email if email else person['email']
                if not target_email:
                    return {"success": False, "error": f"למדריך {person['name']} אין כתובת מייל"}

                # יצירת PDF
                pdf_bytes = _generate_shifts_pdf(pid, y, m)
                if not pdf_bytes:
                    return {"success": False, "error": "שגיאה ביצירת PDF"}

                default_subject = f"דוח משמרות - {person['name']} - {m:02d}/{y}"
                formatted_subject = _format_shifts_email_text(
                    subject_template,
                    person['name'],
                    y,
                    m,
                )
                subject = _sanitize_email_subject(formatted_subject) or default_subject
                body_text = _build_shifts_email_body(person['name'], y, m, message_template)
                pdf_filename = f"דוח_משמרות_{person['name']}_{m:02d}_{y}.pdf"

                result = send_email_with_pdf(
                    settings=settings,
                    to_email=target_email,
                    to_name=person['name'],
                    subject=subject,
                    body=body_text,
                    pdf_bytes=pdf_bytes,
                    pdf_filename=pdf_filename
                )

                if result['success']:
                    return {"success": True, "message": f"המייל נשלח בהצלחה ל-{target_email}"}
                return result

        except Exception as e:
            logger.error(f"Error sending shifts email: {e}")
            return {"success": False, "error": GENERIC_ERROR}
        finally:
            set_housing_array_filter(None)

    try:
        result = await asyncio.to_thread(
            send_email_task,
            person_id,
            year,
            month,
            custom_email,
            custom_subject,
            extra_message,
        )
        return JSONResponse(result)
    except Exception as e:
        logger.error(f"Error in shifts_report_email execution: {e}", exc_info=True)
        return JSONResponse({"success": False, "error": GENERIC_ERROR})


def _prepare_chains_pdf_data(conn, person_id: int, year: int, month: int) -> Optional[dict]:
    """הכנת נתונים לתבנית PDF של דוח רצפים."""
    person = conn.execute(
        """
        SELECT p.id, p.name, p.type, p.email, p.meirav_code
        FROM people p WHERE p.id = %s
        """,
        (person_id,),
    ).fetchone()
    if not person:
        return None

    MINIMUM_WAGE = get_minimum_wage_for_month(conn.conn, year, month)
    shabbat_cache = get_shabbat_times_cache(conn.conn)
    daily_segments, _ = get_daily_segments_data(
        conn, person_id, year, month, shabbat_cache, MINIMUM_WAGE,
        include_deferred_payment_items=True,
    )
    payable_daily_segments, _ = get_daily_segments_data(
        conn, person_id, year, month, shabbat_cache, MINIMUM_WAGE
    )
    hf = get_housing_array_filter()
    monthly_totals = aggregate_daily_segments_to_monthly(
        conn, payable_daily_segments, person_id, year, month, MINIMUM_WAGE, housing_filter=hf
    )
    _inject_holiday_payment(
        conn, monthly_totals, person_id,
        year, month, shabbat_cache,
        MINIMUM_WAGE, hf,
    )
    _inject_recovery_pay(
        conn, monthly_totals, person_id,
        year, month, hf,
    )
    _inject_clothing_pay(
        conn, monthly_totals, person_id,
        year, month, hf,
    )
    holiday_payment_chain_summary = _build_holiday_payment_chain_summary(
        conn, person_id, year, month, shabbat_cache, MINIMUM_WAGE, hf,
    )
    payment_period_markers = _load_payment_period_markers(conn, person_id, year, month, hf)
    _apply_payment_period_markers_to_chains(daily_segments, payment_period_markers)
    _hide_public_payment_period_notes(daily_segments)
    daily_segments = _prepare_daily_segments_for_display(daily_segments)
    monthly_report = prepare_guide_pdf_data(
        conn, person_id, year, month, hf, public_report=True
    )

    return {
        "person": person,
        "daily_segments": daily_segments,
        "monthly_totals": monthly_totals,
        "annual_payments": _annual_payments_for_report(monthly_totals),
        "monthly_report": monthly_report,
        "minimum_wage": MINIMUM_WAGE,
        "selected_month": month,
        "selected_year": year,
        "holiday_payment_chain_summary": holiday_payment_chain_summary,
        "generation_time": datetime.now().strftime("%d/%m/%Y %H:%M"),
    }


def _generate_chains_pdf(person_id: int, year: int, month: int) -> Optional[bytes]:
    """יצירת PDF לדוח רצפים באמצעות Edge/Chrome headless."""
    from jinja2 import Environment, FileSystemLoader

    try:
        logger.info(f"Generating chains PDF for person_id={person_id}, {month}/{year}")

        with get_conn() as conn:
            pdf_data = _prepare_chains_pdf_data(conn, person_id, year, month)

        if not pdf_data:
            logger.error(f"Person not found: {person_id}")
            return None

        env = Environment(loader=FileSystemLoader(str(config.TEMPLATES_DIR)))
        template = env.get_template("guide_chains_pdf.html")
        html_content = template.render(**pdf_data)

        return render_html_to_pdf_bytes(html_content)

    except Exception as e:
        logger.error(f"Error generating chains PDF: {e}", exc_info=True)
        return None


async def chains_report_email(
    request: Request,
    person_id: int,
    year: int,
    month: int
) -> JSONResponse:
    """שליחת דוח רצפים במייל כ-PDF."""
    import asyncio
    from services.email_service import get_email_settings, send_email_with_pdf

    try:
        housing_filter = get_housing_array_filter()
        _validate_guide_access(person_id, housing_filter)

        custom_email = None
        try:
            body = await request.json()
            custom_email = body.get('email')
        except Exception:
            pass

    except HTTPException as e:
        return JSONResponse({"success": False, "error": e.detail}, status_code=e.status_code)
    except Exception as e:
        logger.error(f"Error in chains_report_email setup: {e}", exc_info=True)
        return JSONResponse({"success": False, "error": GENERIC_ERROR})

    array_filter_for_thread = housing_filter

    def send_email_task(pid: int, y: int, m: int, email: Optional[str]) -> dict:
        set_housing_array_filter(array_filter_for_thread)
        try:
            # שליפת הגדרות ופרטי מדריך - חיבור DB קצר
            with get_conn() as conn:
                settings = get_email_settings(conn)
                if not settings:
                    return {"success": False, "error": "הגדרות מייל לא נמצאו"}

                person = conn.execute(
                    "SELECT id, name, email FROM people WHERE id = %s",
                    (pid,)
                ).fetchone()

            if not person:
                return {"success": False, "error": "מדריך לא נמצא"}

            target_email = email if email else person['email']
            if not target_email:
                return {"success": False, "error": f"למדריך {person['name']} אין כתובת מייל"}

            # יצירת PDF ושליחת מייל - ללא חיבור DB
            pdf_bytes = _generate_chains_pdf(pid, y, m)
            if not pdf_bytes:
                return {"success": False, "error": "שגיאה ביצירת PDF"}

            subject = f"דוח פירוט רצפים - {person['name']} - {m:02d}/{y}"
            body_text = f"""שלום {person['name']},

מצורף דוח פירוט הרצפים שלך לחודש {m:02d}/{y}.

בברכה,
מדור שכר
צהר הלב

<span style="color: #888; font-size: 11px;">─────────────────────────────</span>
<span style="color: red; font-size: 11px;">הודעה זו נשלחה באופן אוטומטי. אין להשיב למייל זה.</span>
"""
            pdf_filename = f"דוח_רצפים_{person['name']}_{m:02d}_{y}.pdf"

            result = send_email_with_pdf(
                settings=settings,
                to_email=target_email,
                to_name=person['name'],
                subject=subject,
                body=body_text,
                pdf_bytes=pdf_bytes,
                pdf_filename=pdf_filename
            )

            if result['success']:
                return {"success": True, "message": f"המייל נשלח בהצלחה ל-{target_email}"}
            return result

        except Exception as e:
            logger.error(f"Error sending chains email: {e}")
            return {"success": False, "error": GENERIC_ERROR}
        finally:
            set_housing_array_filter(None)

    try:
        result = await asyncio.to_thread(send_email_task, person_id, year, month, custom_email)
        return JSONResponse(result)
    except Exception as e:
        logger.error(f"Error in chains_report_email execution: {e}", exc_info=True)
        return JSONResponse({"success": False, "error": GENERIC_ERROR})


# =============================================================================
# הערות למדריך - Guide Monthly Notes
# =============================================================================


def _fetch_notes(conn, person_id: int, year: int, month: int) -> List[dict]:
    """שליפת הערות למדריך וחודש מסוים."""
    rows = conn.execute(
        """
        SELECT n.id, n.content, n.created_at, n.updated_at,
               p.name AS created_by_name
        FROM guide_monthly_notes n
        LEFT JOIN people p ON n.created_by = p.id
        WHERE n.person_id = %s AND n.year = %s AND n.month = %s
        ORDER BY n.created_at DESC
        """,
        (person_id, year, month),
    ).fetchall()
    return [dict(r) for r in rows]


def _fetch_all_notes_for_month(
    conn,
    year: int,
    month: int,
    housing_filter: int | None = None,
) -> List[dict]:
    """שליפת כל הערות המדריכים לחודש, עם סינון מערך דיור אם קיים."""
    if housing_filter is not None:
        rows = conn.execute(
            """
            SELECT n.id, n.person_id, n.content, n.created_at, n.updated_at,
                   guide.name AS guide_name,
                   guide.meirav_code AS guide_employee_number,
                   guide.id_number AS guide_id_number,
                   creator.name AS created_by_name
            FROM guide_monthly_notes n
            JOIN people guide ON guide.id = n.person_id
            LEFT JOIN people creator ON creator.id = n.created_by
            WHERE n.year = %s AND n.month = %s
              AND guide.housing_array_id = %s
            ORDER BY guide.name, n.created_at DESC, n.id DESC
            """,
            (year, month, housing_filter),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT n.id, n.person_id, n.content, n.created_at, n.updated_at,
                   guide.name AS guide_name,
                   guide.meirav_code AS guide_employee_number,
                   guide.id_number AS guide_id_number,
                   creator.name AS created_by_name
            FROM guide_monthly_notes n
            JOIN people guide ON guide.id = n.person_id
            LEFT JOIN people creator ON creator.id = n.created_by
            WHERE n.year = %s AND n.month = %s
            ORDER BY guide.name, n.created_at DESC, n.id DESC
            """,
            (year, month),
        ).fetchall()
    return [dict(r) for r in rows]


def guide_notes_management(
    request: Request,
    year: int | None = None,
    month: int | None = None,
) -> HTMLResponse:
    """עמוד ניהול מרוכז לכל הערות המדריכים בחודש."""
    if year is None or month is None:
        default_year, default_month = get_default_period(request)
        year = year or default_year
        month = month or default_month

    housing_filter = get_housing_array_filter()
    with get_conn() as conn:
        notes = _fetch_all_notes_for_month(conn, year, month, housing_filter)

    return templates.TemplateResponse(
        "guide_notes_management.html",
        {
            "request": request,
            "notes": notes,
            "selected_year": year,
            "selected_month": month,
            "years": list(range(2023, 2028)),
        },
    )


def get_guide_notes(request: Request, person_id: int, year: int, month: int) -> JSONResponse:
    """API: שליפת הערות למדריך וחודש."""
    _validate_guide_access(person_id, get_housing_array_filter())
    with get_conn() as conn:
        notes = _fetch_notes(conn, person_id, year, month)
    for n in notes:
        n["created_at"] = n["created_at"].strftime("%d/%m/%Y %H:%M") if n["created_at"] else ""
    return JSONResponse({"notes": notes})


async def add_guide_note(request: Request, person_id: int) -> JSONResponse:
    """API: הוספת הערה למדריך."""
    _validate_guide_access(person_id, get_housing_array_filter())
    data = await request.json()
    content = (data.get("content") or "").strip()
    year = data.get("year")
    month = data.get("month")

    if not content:
        return JSONResponse({"success": False, "error": "תוכן ההערה ריק"}, status_code=400)

    user = getattr(request.state, "current_user", None)
    created_by = user.get("person_id") if user else None

    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO guide_monthly_notes (person_id, year, month, content, created_by)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (person_id, year, month, content, created_by),
        )
        conn.conn.commit()

    return JSONResponse({"success": True})


async def delete_guide_note(request: Request, note_id: int) -> JSONResponse:
    """API: מחיקת הערה."""
    with get_conn() as conn:
        note = conn.execute(
            "SELECT person_id FROM guide_monthly_notes WHERE id = %s",
            (note_id,),
        ).fetchone()
        if not note:
            return JSONResponse({"success": False, "error": "הערה לא נמצאה"}, status_code=404)

        _validate_guide_access(note["person_id"], get_housing_array_filter())
        conn.execute("DELETE FROM guide_monthly_notes WHERE id = %s", (note_id,))
        conn.conn.commit()

    return JSONResponse({"success": True})


def get_holiday_payment_setup_api(request: Request, year: int, month: int) -> JSONResponse:
    """API: נתוני ניהול תשלום חג לחודש."""
    housing_filter = get_housing_array_filter()
    with get_conn() as conn:
        shabbat_cache = get_shabbat_times_cache(conn.conn)
        setup = get_holiday_payment_setup(conn.conn, year, month, shabbat_cache, housing_filter)
    return JSONResponse(setup)


async def save_holiday_payment_setup_api(request: Request) -> JSONResponse:
    """API: שמירת ניהול תשלום חג לחודש. חסום אם קיים לחודש קובץ גשר סופי."""
    data = await request.json()
    year = int(data.get("year") or 0)
    month = int(data.get("month") or 0)
    rows = data.get("rows") or []
    if year <= 0 or month < 1 or month > 12:
        return JSONResponse({"success": False, "error": "חודש או שנה לא תקינים"}, status_code=400)
    if not isinstance(rows, list):
        return JSONResponse({"success": False, "error": "מבנה נתונים לא תקין"}, status_code=400)

    housing_filter = get_housing_array_filter()
    try:
        with get_conn() as conn:
            if has_final_gesher_export(conn, year, month, housing_filter):
                return JSONResponse(
                    {"success": False, "error": "לחודש זה כבר יש קובץ גשר סופי - לא ניתן לשנות תשלום חג"},
                    status_code=400,
                )
            save_holiday_payment_setup(conn.conn, year, month, rows, housing_filter)
        return JSONResponse({"success": True})
    except ValueError as exc:
        return JSONResponse({"success": False, "error": str(exc)}, status_code=400)
    except Exception as exc:
        logger.error("Error saving holiday payment setup: %s", exc, exc_info=True)
        return JSONResponse({"success": False, "error": "שגיאה בשמירת תשלום חג"}, status_code=500)
