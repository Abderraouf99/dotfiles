---
name: ui-a11y-audit
description: >-
  Interactive, read-only UI accessibility audit workflow that launches and interacts with
  live Web apps (in a real browser via CDP/BiDi) or live Flutter apps (via Flutter DevTools
  / Dart VM Service) to compute a deterministic 0-100 WCAG 2.1/2.2 POUR accessibility score.
  Use when asked to audit UI accessibility, score a web or Flutter app's accessibility, or
  inspect live browser/Flutter semantics trees.
---

# Interactive UI Accessibility Audit (Web & Flutter)

Use this procedure to inspect a live UI, exercise its interactive states, and compute a **0–100 WCAG 2.1/2.2 POUR Accessibility Score** without modifying source code.

For the complete scoring formula, WCAG criterion mapping, and false-positive guardrails, read [references/wcag-scoring-rubric.md](references/wcag-scoring-rubric.md).

## Hard Rules

1. **Strictly read-only**: Never edit, create, delete, or format files in the user's project.
2. **Audit the live UI, not just static source**: Launch or connect to the running app, interact with key controls/states (tabs, dialogs, menus, navigation, keyboard Tab/Focus traversal, dark/light themes, 320px reflow), and ground every finding in live runtime evidence.
3. **Always clean up**: Before finishing, close every browser session (`web_stop_session`) and stop every launched dev server or Flutter process (`flutter_stop_app`).

## Step-by-Step Workflow

### 1. Detect Project & Environment
- Call `a11y_detect_project` (MCP server `ui-a11y-auditor_a11y`) on the workspace root (unless the user directly supplied a live URL or Flutter VM Service URI).
- Choose the audit track:
  - **Web App** (Vite, Next.js, React, Vue, Svelte, Angular, static HTML, or live URL) -> **Track A**
  - **Flutter App** (`pubspec.yaml` with `sdk: flutter`, or VM Service / DevTools URI) -> **Track B**
  - **Hybrid** -> Ask the user or audit both tracks and report separate + combined scores.

### 2A. Web App Track (Live Browser Evaluation)
1. **Start the app** (if a URL isn't already running): Call `web_start_app(workspace_root=...)` and note `app_session_id` and `url`.
2. **Open in browser**: Call `web_open_page(url=...)` (auto-selects Chromium CDP or Firefox WebDriver BiDi).
   - *Fallback*: If no local browser binary is installed, delegate opening and interacting with `url` to the built-in `browser` subagent (fetching `a11y_get_web_audit_script` for evaluation rules) and score findings with `a11y_compute_score`.
3. **Audit initial view**: Call `web_audit_page(browser_session_id=..., include_keyboard_walk=true, include_reflow_check=true)`.
4. **Interact & re-audit key UI states**:
   - Inspect `interactive_elements` from `web_audit_page` (or call `web_interact(action="list_interactive")`).
   - Use `web_interact` (`click`, `type`, `press_key`, `navigate`, `set_viewport`) to exercise primary flows: open navigation menus/dialogs/modals, switch tabs, test form validation states, and visit key routes.
   - Re-run `web_audit_page` on each distinct interactive state to catch modal focus traps, missing dialog roles, dynamically injected contrast failures, and unlabeled form errors.
5. **Aggregate & clean up**:
   - Deduplicate findings across states and call `a11y_compute_score(findings=..., platform="web")` for the overall multi-state score.
   - Call `web_stop_session(browser_session_id=..., app_session_id=...)`.

### 2B. Flutter App Track (Live Flutter DevTools / VM Service Evaluation)
1. **Launch or connect**:
   - If the user provided a VM Service / DevTools URI, call `flutter_connect_devtools(vm_service_uri=...)`.
   - Otherwise call `flutter_detect_devices(project_root=...)`, select the best available desktop/simulator device (prefer `macos`/`linux`/`windows` for desktop apps, or ask if ambiguous), and call `flutter_launch_app(project_root=..., device=...)`.
   - Note: `flutter_launch_app` connects directly to the Dart VM Service (the protocol powering Flutter DevTools) and automatically activates live `SemanticsBinding` without touching project files.
2. **Audit initial screen**:
   - Call `flutter_audit_accessibility(flutter_session_id=..., platform_target=...)` (`desktop`, `ios`, or `android`).
   - Optionally inspect full node details with `flutter_get_semantics_tree` and widget creation hierarchy with `flutter_get_widget_tree`.
3. **Interact & re-audit key UI states**:
   - Use `flutter_interact` to:
     - Tap primary navigation items, buttons, dialogs, and menus (`action="tap"`, passing `node_id` or `label`).
     - Step keyboard focus (`action="next_focus"` several times) to verify focus traversal order.
     - Test theme contrast/layout in alternate brightness (`action="toggle_brightness"`, `brightness="dark"` / `"light"`) if the app supports multiple themes.
   - Re-run `flutter_audit_accessibility` after meaningful UI state transitions.
4. **Pinpoint source locations (read-only)**:
   - Use `read_file` (or read-only `rg`) on flagged widget labels/types to attach clickable `file://` source links and contrast checks on theme color definitions (since Flutter's semantics tree doesn't compute pixel contrast ratios directly).
5. **Aggregate & clean up**:
   - Combine verified findings across all audited screens/states via `a11y_compute_score(findings=..., platform="flutter")`.
   - Always call `flutter_stop_app(flutter_session_id=...)`.

### 3. Deliver the Accessibility Score Report

Present:
1. **Scorecard**: Overall **Score (0–100)**, **Grade (`A+`–`F`)**, **WCAG 2.1/2.2 Conformance Rating**, and **POUR Principle Breakdown** (`Perceivable`, `Operable`, `Understandable`, `Robust`).
2. **Audited Coverage**: Platform/browser or Flutter device, interactive states tested (dialogs, tabs, routes, keyboard walk, reflow, theme modes).
3. **Prioritized Issues** (`Critical`, `Serious`, `Moderate`, `Minor`): Each with WCAG SC, live selector / `SemanticsNode#ID` + dimensions, clickable source link when resolved, evidence, and read-only fix guidance.
4. **Top Quick Wins**: Top 3–5 changes that yield the highest accessibility score gain.
