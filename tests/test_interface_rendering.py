"""Rendering contracts for the shared interface, without database access."""
from pathlib import Path
from types import SimpleNamespace
from html.parser import HTMLParser

import pytest
from jinja2 import Environment, FileSystemLoader


ROOT = Path(__file__).resolve().parents[1]


class Elements(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.elements = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))


def render(template, role="super_admin", **context):
    env = Environment(loader=FileSystemLoader(ROOT / "templates"), autoescape=True)
    request = SimpleNamespace(state=SimpleNamespace(current_user={
        "name": "משתמשת בדיקה", "role": role,
    }))
    return env.get_template(template).render(
        request=request, app_version="test", **context,
    )


def test_shell_has_screen_only_styles_and_accessible_navigation():
    elements = Elements(render("base.html")).elements
    assert any(tag == "link" and attrs.get("href", "").startswith("/static/interface.css")
               and attrs.get("media") == "screen" for tag, attrs in elements)
    assert any(tag == "nav" and attrs.get("aria-label") for tag, attrs in elements)


@pytest.mark.parametrize("role,has_demo,has_scope", [
    ("super_admin", True, True),
    ("framework_manager", False, False),
])
def test_header_preserves_navigation_and_role_controls(role, has_demo, has_scope):
    elements = Elements(render("base.html", role=role)).elements
    hrefs = {attrs.get("href") for tag, attrs in elements if tag == "a"}
    assert {"/", "/summary", "/stats", "/reports", "/completions",
            "/admin/gesher-files", "/notes", "/logout"} <= hrefs
    admin_links = {"/admin/payment-codes", "/admin/business-rules", "/admin/special-days",
                   "/admin/email-settings", "/admin/demo-sync"}
    assert (admin_links <= hrefs) == has_demo
    ids = {attrs.get("id") for _, attrs in elements}
    assert ("demo-toggle-btn" in ids) == has_demo
    assert ("housing-array-select" in ids) == has_scope
    assert "db-name-display" in ids


def test_guide_list_retains_every_column_value_badge_and_sort_key():
    html = render("index.html", months=[{"month": 12, "year": 2026, "label": "דצמבר"}],
                  years=[2026], selected_month=12, selected_year=2026, q="",
                  guides=[{"id": 901, "name": "מדריכת בדיקה", "id_number": "000000018",
                           "meirav_code": "00742", "type": "permanent", "is_active": True,
                           "seniority_months": 37, "seniority_display": "3 שנים וחודש"}],
                  counts={901: 19}, overlap_counts={901: 1}, notes_counts={901: 3},
                  payment_period_counts={901: 1}, multi_housing={901: ["מערך נוסף"]})
    elements = Elements(html).elements
    columns = [attrs["data-sort"] for tag, attrs in elements if tag == "th" and "data-sort" in attrs]
    assert columns == ["name", "id-number", "employee", "type", "seniority", "shifts", "alerts", "notes", "status"]
    for value in ["מדריכת בדיקה", "000000018", "00742", "37", "19", "קבוע", "פעיל",
                  "חפיפה", "לתשלום בחודש", "מרובה מערכים", "מערך נוסף"]:
        assert value in html
    assert any(tag == "a" and attrs.get("href") == "/guide/901?month=12&year=2026"
               for tag, attrs in elements)
    assert any(tag == "input" and attrs.get("name") == "q" for tag, attrs in elements)


def test_login_preserves_payload_error_and_password_toggle():
    html = render("login.html", error="שגיאת בדיקה", id_number="000000018")
    elements = Elements(html).elements
    assert any(tag == "form" and attrs.get("method") == "post" and attrs.get("action") == "/login"
               for tag, attrs in elements)
    fields = {attrs.get("name"): attrs for tag, attrs in elements if tag == "input"}
    assert fields["id_number"]["value"] == "000000018"
    assert fields["password"]["type"] == "password"
    assert fields["password"]["autocomplete"] == "current-password"
    assert "שגיאת בדיקה" in html
    assert any(tag == "button" and attrs.get("id") == "password-toggle" and attrs.get("type") == "button"
               for tag, attrs in elements)


def test_report_management_keeps_email_preview_export_and_bulk_actions():
    html = render("reports.html", selected_month=12, selected_year=2026,
                  years=[2026], months=[{"month": 12, "year": 2026, "label": "12/2026"}],
                  guides=[{"id": 901, "name": "מדריכת בדיקה", "email": "guide@example.test",
                           "type": "קבוע", "shift_count": 19, "payment_period_count": 2}],
                  housing_arrays=[], total_guides=1, guides_with_email=1,
                  bulk_send_token="test", retry_failed_token="test")
    elements = Elements(html).elements
    assert len([1 for tag, _ in elements if tag == "th"]) == 6
    assert any(tag == "input" and attrs.get("value") == "guide@example.test"
               for tag, attrs in elements)
    assert any(tag == "a" and attrs.get("href") == "/guide/901/shifts/preview?month=12&year=2026"
               for tag, attrs in elements)
    assert any(tag == "button" and attrs.get("onclick") == "sendGuideEmail(901, this)"
               for tag, attrs in elements)
    for identifier in ["sendAllEmailBtn", "singleEmailInput", "sendToSingleBtn", "bulkDialog"]:
        assert any(attrs.get("id") == identifier for _, attrs in elements)
