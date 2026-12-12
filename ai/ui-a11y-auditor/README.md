# UI Accessibility Auditor Plugin

A strictly **read-only** Antigravity plugin for interactive live UI accessibility auditing and **0–100 WCAG 2.1/2.2 POUR scoring**, supporting both **Web apps** (live browser interaction via Chromium CDP or Firefox WebDriver BiDi) and **Flutter apps** (live Flutter DevTools / Dart VM Service Semantics & Widget Inspector analysis).

## What's Included

- **Agent (`ui-a11y-auditor`)**: Selectable as a primary session agent (`mainAgent: true`) or delegatable subagent (`subagent: true`). Strictly read-only — it launches, interacts with, and scores live UIs without modifying project files.
- **Skill (`ui-a11y-audit`)**: On-demand audit runbook and WCAG 2.1/2.2 scoring rubric (`skills/ui-a11y-audit/references/wcag-scoring-rubric.md`).
- **MCP Server (`ui-a11y-auditor_a11y`)**: Zero-dependency Python 3.9+ stdlib MCP server (`mcp/a11y_mcp_server.py`) providing:
  - **Web Engine**: Dev server launcher (`web_start_app`) + real browser driver auto-selecting **Chromium CDP** (Chrome, Chromium, Brave, Edge, Arc, Playwright Chromium) or **Firefox WebDriver BiDi**, evaluating computed contrast ratios, ARIA validity, form labels, landmarks, headings, target sizes, live Tab keyboard traversal & focus rings, and 320px reflow.
  - **Flutter Engine**: Direct **Flutter DevTools / Dart VM Service** client (`flutter_launch_app` / `flutter_connect_devtools`) that activates live `SemanticsBinding` without editing code, parses `ext.flutter.debugDumpSemanticsTreeInTraversalOrder`, inspects `ext.flutter.inspector.getRootWidgetSummaryTree`, dispatches live `SemanticsAction` interactions & `FocusManager` traversal, toggles dark/light brightness, and flags RenderFlex overflows.
  - **Unified Scoring Engine**: Deterministic 0–100 WCAG 2.1/2.2 POUR score (`Perceivable` 30%, `Operable` 30%, `Understandable` 20%, `Robust` 20%).

## Configuration

- Set `A11Y_BROWSER_BIN` if you want to pin a specific browser executable for Web audits.
- Flutter binary is auto-discovered from `PATH` as well as `~/bin/flutter/bin`, `~/flutter/bin`, `~/development/flutter/bin`, and `~/fvm/default/bin`.

## MCP Tools Exposed (`ui-a11y-auditor_a11y`)

| Tool | Purpose |
| --- | --- |
| `a11y_detect_project` | Detect Web vs. Flutter project type, browsers, and Flutter SDK |
| `web_start_app` / `web_stop_session` | Start/stop local web dev server or static HTTP server & browser |
| `web_open_page` | Open URL in Chromium (CDP) or Firefox (WebDriver BiDi) |
| `web_audit_page` | Full live WCAG audit (contrast, ARIA, keyboard Tab walk, 320px reflow) |
| `web_interact` | Click, type, press keys, focus, scroll, navigate, resize viewport |
| `flutter_detect_devices` | List available Flutter target devices |
| `flutter_launch_app` / `flutter_connect_devtools` | Launch Flutter app or attach to existing VM Service / DevTools URI |
| `flutter_audit_accessibility` | Live DevTools Semantics + Widget Inspector audit & 0–100 score |
| `flutter_get_semantics_tree` / `flutter_get_widget_tree` | Inspect live parsed Semantics Tree and Widget Inspector summary tree |
| `flutter_interact` | Tap/scroll/focus SemanticsNodes, step keyboard focus, toggle dark/light theme |
| `flutter_stop_app` | Stop launched Flutter app and disconnect DevTools VM Service |
| `a11y_compute_score` | Aggregate multi-screen / multi-state WCAG 0–100 score |
| `a11y_get_web_audit_script` | Standalone JS evaluator for fallback browser-subagent audits |
