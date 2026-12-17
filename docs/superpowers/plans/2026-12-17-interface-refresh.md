# Interface refresh implementation plan

**Goal:** A clear, calm Hebrew RTL interface that preserves every existing datum and action.

**Architecture:** Retain FastAPI/Jinja, all report templates and business logic. Replace shared screen styling with a local stylesheet, organize the existing header into navigation and context rows, and use a small progressive enhancement for active navigation and horizontally scrollable tables. Keep existing print CSS and standalone PDF templates intact.

**Constraints:** Preserve local uncommitted work. No database access, new frontend framework, external fonts, hidden columns, truncation of values, or changes to calculations, form payloads and permissions.

**Approaches:** A shared stylesheet and header cleanup gives consistent improvements with a small data risk. Rewriting every report would add unnecessary risk to the existing report changes. A new frontend framework is outside scope.

## Tasks

- [x] Add focused rendering checks for the complete guide list, role-dependent header controls, report actions and login form.
- [x] Add shared screen-only design tokens, responsive header, controls, cards, tables and tabs; refresh login using the same stylesheet.
- [x] Add active navigation and keyboard-accessible table scrolling without modifying existing cells or handlers.
- [x] Compare all original template expressions, text, form attributes and script blocks with the initial working copy. Check unchanged report/PDF templates by exact content.
- [x] Render representative pages with synthetic data in a local preview server. Check desktop/mobile, all guide tabs, table scrolling, login controls, role-specific headers and print.
- [x] Run focused tests, template compilation and final diff/status review.

## Review focus

- Long names, many navigation links and narrow screens must wrap or scroll without losing text.
- Wide salary tables retain all columns and existing sticky positions.
- Demo mode, selected housing scope and destructive actions remain distinguishable.
- Print rules and standalone PDF/email templates remain unchanged.
- Framework managers have no demo switch; shell scripts must work when those controls are absent.

## Execution notes

Work stays in the existing workspace to preserve the user's ongoing uncommitted report changes; only shared presentation files and new focused checks are edited. Browser previews use synthetic data and do not connect to a database.

## Verification

- `py -m pytest tests/test_interface_rendering.py tests/test_person_search.py tests/test_guide_reports_excel_export.py tests/test_app_security.py -q`: 22 passed.
- All 24 Jinja templates parse. The 22 templates other than base/login match the initial working copy exactly, including pre-existing report edits. Base/login retain every Jinja expression and conditional. Base print CSS and existing action functions are unchanged, except for guarding absent demo controls in the shared visual-state updater.
- Edge/Playwright comparison of guide list, summary, guide report, report management, login and completions: all 689 checked cells/controls/action attributes match their original rendering; no JavaScript page errors.
- Checked six screens at 390px and 1440px, all four guide tabs at 390px, keyboard table scrolling, password visibility toggle, framework-manager header and chains print visibility. Financial summary cells stack in two columns on mobile; export grids stack below 1100px.
- Independent static review found no important or blocking issues.
- The extended PDF test run exposed an intermittent failure in the existing concurrency test `test_render_does_not_start_next_browser_while_previous_pdf_settles`. Neither `services/pdf_renderer.py` nor its test file was modified; this is outside the visual refresh. No database or real email/export operations were performed.
