# WCAG 2.1/2.2 POUR Scoring Rubric (Web & Flutter)

Unified reference for the **0–100 Accessibility Score** computed by `ui-a11y-auditor_a11y` across both live Web apps and live Flutter apps.

---

## 1. Scoring Formula

The overall score is a weighted average of the 4 WCAG POUR principles:

| Principle | Weight | What It Covers |
| --- | --- | --- |
| **Perceivable** | 30% | Color contrast (`4.5:1` normal / `3.0:1` large text), non-text alt/labels, media captions, zoom/text-scaling & 320px reflow without horizontal overflow or `RenderFlex` clipping |
| **Operable** | 30% | Keyboard reachability, no keyboard focus traps, visible focus indicators, touch/click target sizes (`24x24` desktop AA / `44x44` iOS / `48x48` Android), headings, landmarks, descriptive links |
| **Understandable** | 20% | Document language (`<html lang>`), programmatic form labels (not placeholder-only), clear non-redundant labels/tooltips, predictable input/error guidance |
| **Robust** | 20% | Accessible names on all interactive controls, valid ARIA roles & IDREFs, no focusable elements inside `aria-hidden="true"`, semantic control roles (`button`, `link`, `textField`, `header`, `liveRegion`), healthy AX/Semantics tree |

### Diminishing-Returns Rule Penalties (Per Principle, Starting from 100)

| Severity | First Instance | Each Additional Instance (Same Rule) | Cap Per Rule |
| --- | --- | --- | --- |
| **Critical** | `-25` | `-3.0` | `-45` |
| **Serious** | `-15` | `-2.0` | `-30` |
| **Moderate** | `-8` | `-1.0` | `-18` |
| **Minor** | `-3` | `-0.5` | `-8` |

- `Principle Score = max(0, round(100 - sum(rule_penalties_in_principle)))`
- `Overall Score = round(0.30 * Perceivable + 0.30 * Operable + 0.20 * Understandable + 0.20 * Robust)`
- **Conformance Gate**: Any **Critical** WCAG Level A blocker caps the conformance rating at *"Fails WCAG 2.1/2.2 Level A"* (grade capped at `D`/`F`) regardless of score in other principles.

### Grades & Conformance Tiers
- **95–100 (`A+`)**: Strong WCAG 2.1/2.2 AA (0 critical, 0 serious)
- **90–94 (`A`)**: Good WCAG 2.1/2.2 AA (0 critical)
- **80–89 (`B`)**: Mostly Conformant (minor AA gaps)
- **65–79 (`C`)**: Partially Conformant (moderate A/AA violations)
- **50–64 (`D`)**: Needs Significant Work
- **0–49 (`F`)**: Poor / Severe Accessibility Barriers

---

## 2. Web vs. Flutter Live Audit Mapping

| WCAG Criterion | Web Live Signal (CDP / BiDi) | Flutter DevTools / VM Service Signal |
| --- | --- | --- |
| **1.1.1 Non-text Content (A)** | `<img>` missing `alt`, filename `alt`, `<svg role="img">` unnamed | `Image` / icon controls without `semanticLabel`, `tooltip`, or `ExcludeSemantics` |
| **1.4.3 Contrast (Minimum) (AA)** | Computed foreground over alpha-composited ancestor background (`>= 4.5:1` / `>= 3.0:1`) | Theme/source color tokens cross-checked in light & dark mode (`toggle_brightness`) |
| **1.4.4 Resize Text / 1.4.10 Reflow (AA)** | `meta[name="viewport"]` zoom lock + 320px CSS viewport horizontal overflow | `RenderFlex overflowed` runtime errors, fixed-height text clipping, `TextScaler.noScaling` |
| **2.1.1 Keyboard / 2.1.2 No Trap (A)** | Real `Tab` key walk detecting traps and clickable non-interactive `<div>`/`<span>` | `isFocusable` nodes in Semantics Tree + `FocusManager` `next_focus` traversal |
| **2.4.3 Focus Order / 2.4.7 Focus Visible (AA)** | Positive `tabindex > 0`; computed `outline` / `box-shadow` change on `:focus` | Traversal order in `debugDumpSemanticsTreeInTraversalOrder` + `FocusNode` handling |
| **2.4.6 Headings & Labels (AA)** | `<h1>` presence, heading level skips (`h1`->`h3`), empty headings | `isHeader` landmarks (`Semantics(header: true)`), redundant label+tooltip or `"Foo button"` |
| **2.5.8 Target Size (AA)** | Interactive element rect `< 24x24px` (exempting inline paragraph links) | Interactive `SemanticsNode` rect `< 24x24dp` (desktop), `< 44x44pt` (iOS), `< 48x48dp` (Android) |
| **3.1.1 Language / 3.3.2 Labels (A)** | `<html lang>` BCP-47 tag; `<input>`/`<select>`/`<textarea>` programmatic label | `textDirection` on Semantics tree; `isTextField` nodes with `label`/`hint` |
| **4.1.2 Name, Role, Value (A)** | Unnamed buttons/links/iframes, invalid ARIA roles, broken IDREFs, `aria-hidden` focusables | Unlabeled interactive `SemanticsNode`, tappable node missing control role (`isButton`/`isLink`/etc.) |

---

## 3. False-Positive Guardrails

Before finalizing the score and report:
- **Decorative images/icons**: Ignore `alt=""`, `role="presentation"`, `aria-hidden="true"` (when not containing focusables), or Flutter `ExcludeSemantics` on purely decorative visuals.
- **Inline prose links**: Do not penalize `<a href>` inside body paragraphs for 24×24px target size (explicit WCAG 2.2 SC 2.5.8 inline exception).
- **Desktop vs. Mobile target sizes**: Use `24x24` for desktop Web/Flutter apps, `44x44` for iOS, and `48x48` for Android.
- **Transient loading skeletons**: Wait for initial content to settle before auditing; avoid scoring splash/loading spinners as final screens.
- **Always clean up**: Stop every started dev server, browser, and Flutter debug process before returning the final report.
