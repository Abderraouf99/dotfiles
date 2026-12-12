"""Flutter DevTools / Dart VM Service Live Accessibility Driver.

Zero third-party dependencies (Python 3.9+ stdlib only). Connects directly to a
running Flutter app's Dart VM Service (the same protocol used by Flutter DevTools),
activates semantics on the fly without modifying user code, inspects the live
Semantics Tree & Widget Inspector Tree, dispatches UI interactions, and evaluates
a deterministic WCAG 2.1/2.2 Accessibility Score.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from scoring import compute_accessibility_score
from ws_client import JsonRpcWebSocketClient


def build_flutter_path() -> str:
    existing = os.environ.get("PATH", "")
    parts = [p for p in existing.split(os.pathsep) if p]
    home = str(Path.home())
    candidates = [
        os.path.join(home, "bin", "flutter", "bin"),
        os.path.join(home, "flutter", "bin"),
        os.path.join(home, "development", "flutter", "bin"),
        os.path.join(home, "fvm", "default", "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
    ]
    for c in candidates:
        if c not in parts and os.path.isdir(c):
            parts.insert(0, c)
    return os.pathsep.join(parts)


FLUTTER_PATH = build_flutter_path()


def find_flutter_bin() -> Optional[str]:
    return shutil.which("flutter", path=FLUTTER_PATH)


def normalize_vm_service_ws_uri(uri: str) -> str:
    """Convert http(s)://... or ws(s)://... Dart VM Service / DevTools URI to ws://.../ws."""
    u = uri.strip()
    # Handle Flutter DevTools URLs like http://127.0.0.1:9100/?uri=http://127.0.0.1:54321/abc=/
    parsed = urllib.parse.urlparse(u)
    qs = urllib.parse.parse_qs(parsed.query)
    if "uri" in qs and qs["uri"]:
        u = qs["uri"][0].strip()
        parsed = urllib.parse.urlparse(u)

    scheme = parsed.scheme.lower()
    ws_scheme = "wss" if scheme in ("https", "wss") else "ws"
    path = parsed.path or "/"
    if not path.endswith("/ws"):
        path = path.rstrip("/") + "/ws"
    return urllib.parse.urlunparse((ws_scheme, parsed.netloc, path, "", "", ""))


def detect_flutter_devices(project_root: Optional[str] = None) -> Dict[str, Any]:
    flutter = find_flutter_bin()
    if not flutter:
        return {"flutter_available": False, "error": "Flutter binary not found in PATH.", "devices": []}
    env = dict(os.environ)
    env["PATH"] = FLUTTER_PATH
    cwd = project_root if project_root and os.path.isdir(project_root) else None
    proc = subprocess.run(
        [flutter, "devices", "--machine"],
        capture_output=True,
        text=True,
        env=env,
        cwd=cwd,
        timeout=25,
    )
    if proc.returncode != 0:
        return {"flutter_available": True, "flutter_bin": flutter, "error": proc.stderr.strip(), "devices": []}
    try:
        devices = json.loads(proc.stdout)
    except json.JSONDecodeError:
        devices = []
    compact = [
        {
            "id": d.get("id"),
            "name": d.get("name"),
            "targetPlatform": d.get("targetPlatform"),
            "emulator": d.get("emulator", False),
            "sdk": d.get("sdk"),
        }
        for d in (devices if isinstance(devices, list) else [])
    ]
    return {"flutter_available": True, "flutter_bin": flutter, "devices": compact}


def parse_semantics_tree_dump(dump: str) -> List[Dict[str, Any]]:
    """Parse Flutter's `debugDumpSemanticsTreeInTraversalOrder` textual output into structured nodes."""
    nodes: List[Dict[str, Any]] = []
    if not dump or "Semantics not generated" in dump:
        return nodes

    lines = dump.splitlines()
    current: Optional[Dict[str, Any]] = None
    pending_text_field: Optional[str] = None
    stack: List[Tuple[int, int]] = []  # (indent_depth, node_id)

    node_re = re.compile(r"SemanticsNode#(\d+)(?:\((.*)\))?\s*$")
    rect_re = re.compile(r"Rect\.fromLTRB\(\s*([-\d.]+)\s*,\s*([-\d.]+)\s*,\s*([-\d.]+)\s*,\s*([-\d.]+)\s*\)")

    def finalize_node(n: Optional[Dict[str, Any]]) -> None:
        if n is not None:
            nodes.append(n)

    for raw_line in lines:
        m = node_re.search(raw_line)
        if m:
            finalize_node(current)
            pending_text_field = None
            node_id = int(m.group(1))
            header_args = m.group(2) or ""
            prefix = raw_line[: m.start()]
            depth = len(prefix)

            while stack and stack[-1][0] >= depth:
                stack.pop()
            parent_id = stack[-1][1] if stack else None
            stack.append((depth, node_id))

            rect_info = None
            rm = rect_re.search(header_args)
            if rm:
                l, t, r, b = float(rm.group(1)), float(rm.group(2)), float(rm.group(3)), float(rm.group(4))
                rect_info = {
                    "left": round(l, 1),
                    "top": round(t, 1),
                    "right": round(r, 1),
                    "bottom": round(b, 1),
                    "width": round(max(0.0, r - l), 1),
                    "height": round(max(0.0, b - t), 1),
                }

            current = {
                "id": node_id,
                "parent_id": parent_id,
                "depth": depth,
                "merged_into_parent": "merged into parent" in header_args,
                "invisible": "invisible" in header_args,
                "rect": rect_info,
                "actions": [],
                "flags": [],
                "label": "",
                "tooltip": "",
                "value": "",
                "hint": "",
                "text_direction": "",
                "raw_props": [],
            }
            continue

        if current is None:
            continue

        # Strip tree-drawing glyphs (│, ├, └, ─, spaces)
        cleaned = re.sub(r"^[\s│├└─╷┴┬┼]+", "", raw_line).strip()
        if not cleaned:
            pending_text_field = None
            continue

        if pending_text_field and cleaned.startswith('"'):
            val = cleaned.strip('"')
            existing = current[pending_text_field]
            current[pending_text_field] = (existing + " " + val).strip() if existing else val
            continue
        pending_text_field = None

        if "merged into parent" in cleaned:
            current["merged_into_parent"] = True
        if cleaned == "invisible" or "invisible" in cleaned.split(","):
            current["invisible"] = True

        if cleaned.startswith("actions:"):
            acts = [a.strip() for a in cleaned[len("actions:") :].split(",") if a.strip()]
            current["actions"].extend(acts)
        elif cleaned.startswith("flags:"):
            flgs = [f.strip() for f in cleaned[len("flags:") :].split(",") if f.strip()]
            current["flags"].extend(flgs)
        elif cleaned.startswith("label:"):
            val = cleaned[len("label:") :].strip().strip('"')
            if val:
                current["label"] = (current["label"] + " " + val).strip() if current["label"] else val
            else:
                pending_text_field = "label"
        elif cleaned.startswith("tooltip:"):
            val = cleaned[len("tooltip:") :].strip().strip('"')
            if val:
                current["tooltip"] = (current["tooltip"] + " " + val).strip() if current["tooltip"] else val
            else:
                pending_text_field = "tooltip"
        elif cleaned.startswith("value:"):
            val = cleaned[len("value:") :].strip().strip('"')
            if val:
                current["value"] = (current["value"] + " " + val).strip() if current["value"] else val
            else:
                pending_text_field = "value"
        elif cleaned.startswith("hint:"):
            val = cleaned[len("hint:") :].strip().strip('"')
            if val:
                current["hint"] = (current["hint"] + " " + val).strip() if current["hint"] else val
            else:
                pending_text_field = "hint"
        elif cleaned.startswith("textDirection:"):
            current["text_direction"] = cleaned[len("textDirection:") :].strip()
        elif cleaned.startswith("Rect.fromLTRB"):
            rm = rect_re.search(cleaned)
            if rm and not current["rect"]:
                l, t, r, b = float(rm.group(1)), float(rm.group(2)), float(rm.group(3)), float(rm.group(4))
                current["rect"] = {
                    "left": round(l, 1),
                    "top": round(t, 1),
                    "right": round(r, 1),
                    "bottom": round(b, 1),
                    "width": round(max(0.0, r - l), 1),
                    "height": round(max(0.0, b - t), 1),
                }
        else:
            current["raw_props"].append(cleaned[:140])

    finalize_node(current)
    return nodes


class FlutterDevToolsSession:
    """Manages a live connection to a Flutter app's Dart VM Service (DevTools protocol)."""

    def __init__(
        self,
        vm_service_uri: str,
        proc: Optional[subprocess.Popen] = None,
        app_id: Optional[str] = None,
        project_root: Optional[str] = None,
        device: Optional[str] = None,
        log_buffer: Optional[List[str]] = None,
    ) -> None:
        self.raw_uri = vm_service_uri
        self.ws_uri = normalize_vm_service_ws_uri(vm_service_uri)
        self.proc = proc
        self.app_id = app_id
        self.project_root = project_root
        self.device = device
        self.log_buffer = log_buffer if log_buffer is not None else []

        self.rpc = JsonRpcWebSocketClient(self.ws_uri, timeout=20.0)
        self.isolate_id = self._find_main_isolate()
        self.extensions: List[str] = []
        self.libraries: Dict[str, str] = {}
        self._refresh_isolate_metadata()

    def _find_main_isolate(self) -> str:
        vm = self.rpc.call("getVM")
        isolates = (vm or {}).get("isolates") or []
        if not isolates:
            raise RuntimeError("No running Dart isolates found on VM Service.")
        for iso in isolates:
            if iso.get("name") == "main":
                return str(iso["id"])
        return str(isolates[0]["id"])

    def _refresh_isolate_metadata(self) -> None:
        iso = self.rpc.call("getIsolate", {"isolateId": self.isolate_id}) or {}
        self.extensions = list(iso.get("extensionRPCs") or [])
        self.libraries = {}
        for lib in iso.get("libraries") or []:
            uri = lib.get("uri")
            lid = lib.get("id")
            if uri and lid:
                self.libraries[str(uri)] = str(lid)

    def call_ext(self, method: str, params: Optional[Dict[str, Any]] = None) -> Any:
        p = dict(params or {})
        p["isolateId"] = self.isolate_id
        return self.rpc.call(method, p, timeout=20.0)

    def evaluate_in_library(self, library_uri_suffix: str, expression: str) -> Any:
        target_id = None
        for uri, lid in self.libraries.items():
            if uri.endswith(library_uri_suffix):
                target_id = lid
                break
        if not target_id:
            self._refresh_isolate_metadata()
            for uri, lid in self.libraries.items():
                if uri.endswith(library_uri_suffix):
                    target_id = lid
                    break
        if not target_id:
            raise RuntimeError(f"Flutter library '{library_uri_suffix}' not loaded in isolate.")
        res = self.rpc.call(
            "evaluate",
            {
                "isolateId": self.isolate_id,
                "targetId": target_id,
                "expression": expression,
            },
            timeout=15.0,
        )
        if isinstance(res, dict) and res.get("type") == "@Error":
            raise RuntimeError(f"VM evaluate error: {res.get('message')}")
        return res

    def ensure_semantics_enabled(self) -> Dict[str, Any]:
        """Turn on Flutter's live Semantics Tree via SemanticsBinding.instance.ensureSemantics()."""
        already = self.evaluate_in_library(
            "package:flutter/src/semantics/binding.dart",
            "SemanticsBinding.instance.semanticsEnabled",
        )
        if isinstance(already, dict) and already.get("valueAsString") == "true":
            return {"semantics_enabled": True, "already_enabled": True}

        # Ensure semantics and force a frame + pipeline semantics flush so the tree populates immediately
        self.evaluate_in_library(
            "package:flutter/src/semantics/binding.dart",
            "SemanticsBinding.instance.ensureSemantics().toString()",
        )
        try:
            self.evaluate_in_library(
                "package:flutter/src/rendering/binding.dart",
                "(() { RendererBinding.instance.scheduleForcedFrame(); RendererBinding.instance.rootPipelineOwner.flushSemantics(); return 'flushed'; })()",
            )
        except Exception:
            try:
                self.evaluate_in_library(
                    "package:flutter/src/scheduler/binding.dart",
                    "SchedulerBinding.instance.scheduleForcedFrame()",
                )
            except Exception:
                pass
        time.sleep(0.5)
        after = self.evaluate_in_library(
            "package:flutter/src/semantics/binding.dart",
            "SemanticsBinding.instance.semanticsEnabled",
        )
        enabled = isinstance(after, dict) and after.get("valueAsString") == "true"
        return {"semantics_enabled": enabled, "already_enabled": False}

    def dump_semantics_tree(self, order: str = "traversal") -> Tuple[str, List[Dict[str, Any]]]:
        self.ensure_semantics_enabled()
        ext = (
            "ext.flutter.debugDumpSemanticsTreeInInverseHitTestOrder"
            if order == "hit_test"
            else "ext.flutter.debugDumpSemanticsTreeInTraversalOrder"
        )
        raw = ""
        nodes: List[Dict[str, Any]] = []
        for attempt in range(6):
            res = self.call_ext(ext)
            raw = str((res or {}).get("data", ""))
            nodes = parse_semantics_tree_dump(raw)
            if len(nodes) > 1:
                break
            if attempt < 5:
                try:
                    self.evaluate_in_library(
                        "package:flutter/src/rendering/binding.dart",
                        "(() { RendererBinding.instance.scheduleForcedFrame(); RendererBinding.instance.rootPipelineOwner.flushSemantics(); return 'flushed'; })()",
                    )
                except Exception:
                    pass
                time.sleep(0.45)
        return raw, nodes

    def get_widget_summary_tree(self, summary_only: bool = True) -> Dict[str, Any]:
        group = f"a11y-audit-{int(time.time() * 1000)}"
        try:
            method = (
                "ext.flutter.inspector.getRootWidgetSummaryTree"
                if summary_only
                else "ext.flutter.inspector.getRootWidgetTree"
            )
            if method not in self.extensions:
                self._refresh_isolate_metadata()
            res = self.call_ext(method, {"objectGroup": group, "isSummaryTree": "true" if summary_only else "false"})
            return (res or {}).get("result") or res or {}
        finally:
            try:
                self.call_ext("ext.flutter.inspector.disposeGroup", {"objectGroup": group})
            except Exception:
                pass

    def interact(
        self,
        action: str,
        node_id: Optional[int] = None,
        label: Optional[str] = None,
        brightness: Optional[str] = None,
        platform: Optional[str] = None,
    ) -> Dict[str, Any]:
        action_low = action.strip().lower()

        if action_low == "toggle_brightness":
            target = brightness or "dark"
            val = "Brightness.dark" if "dark" in target.lower() else "Brightness.light"
            res = self.call_ext("ext.flutter.brightnessOverride", {"value": val})
            time.sleep(0.3)
            return {"action": "toggle_brightness", "brightness": val, "result": res}

        if action_low == "set_platform":
            target = platform or "iOS"
            res = self.call_ext("ext.flutter.platformOverride", {"value": target})
            time.sleep(0.3)
            return {"action": "set_platform", "platform": target, "result": res}

        if action_low in ("next_focus", "previous_focus"):
            method = "nextFocus()" if action_low == "next_focus" else "previousFocus()"
            expr = (
                f"(() {{ "
                f"final fm = FocusManager.instance; "
                f"final cur = fm.primaryFocus; "
                f"bool moved = false; "
                f"if (cur != null && cur.enclosingScope != null) {{ "
                f"  moved = cur.{method}; "
                f"}} else {{ "
                f"  final desc = fm.rootScope.traversalDescendants.toList(); "
                f"  if (desc.isNotEmpty) {{ desc.first.requestFocus(); moved = true; }} "
                f"}} "
                f"final now = fm.primaryFocus; "
                f"return '${{moved}}|${{now?.debugLabel ?? \"\"}}|${{now?.rect.toString() ?? \"\"}}'; "
                f"}})()"
            )
            res = self.evaluate_in_library("package:flutter/src/widgets/focus_manager.dart", expr)
            time.sleep(0.2)
            return {"action": action_low, "focus_result": (res or {}).get("valueAsString", str(res))}

        # Semantics action on a node by ID or label
        action_map = {
            "tap": "SemanticsAction.tap",
            "long_press": "SemanticsAction.longPress",
            "scroll_up": "SemanticsAction.scrollUp",
            "scroll_down": "SemanticsAction.scrollDown",
            "scroll_left": "SemanticsAction.scrollLeft",
            "scroll_right": "SemanticsAction.scrollRight",
            "increase": "SemanticsAction.increase",
            "decrease": "SemanticsAction.decrease",
            "focus": "SemanticsAction.focus",
            "did_gain_accessibility_focus": "SemanticsAction.didGainAccessibilityFocus",
        }
        sem_action = action_map.get(action_low)
        if not sem_action:
            raise ValueError(f"Unsupported Flutter interaction action: {action}")

        resolved_id = node_id
        if resolved_id is None and label:
            _, nodes = self.dump_semantics_tree()
            lbl_low = label.lower()
            for n in nodes:
                hay = f"{n.get('label', '')} {n.get('tooltip', '')} {n.get('hint', '')}".lower()
                if lbl_low in hay:
                    resolved_id = int(n["id"])
                    break
        if resolved_id is None:
            raise ValueError("Provide `node_id` or a matching `label` for semantics interaction.")

        expr = (
            f"(() {{ "
            f"for (final v in RendererBinding.instance.renderViews) {{ "
            f"  final owner = v.owner?.semanticsOwner; "
            f"  if (owner != null) {{ "
            f"    owner.performAction({int(resolved_id)}, {sem_action}); "
            f"    return 'dispatched:{sem_action}@{int(resolved_id)}'; "
            f"  }} "
            f"}} "
            f"return 'no_semantics_owner'; "
            f"}})()"
        )
        res = self.evaluate_in_library("package:flutter/src/rendering/binding.dart", expr)
        time.sleep(0.4)
        return {
            "action": action_low,
            "node_id": resolved_id,
            "result": (res or {}).get("valueAsString", str(res)),
        }

    def audit_accessibility(self, platform_target: str = "desktop") -> Dict[str, Any]:
        """Run a full live Flutter DevTools Semantics + Widget Inspector accessibility audit."""
        sem_status = self.ensure_semantics_enabled()
        raw_sem, nodes = self.dump_semantics_tree("traversal")

        widget_tree: Dict[str, Any] = {}
        try:
            widget_tree = self.get_widget_summary_tree(summary_only=True)
        except Exception as exc:
            widget_tree = {"error": str(exc)}

        findings: List[Dict[str, Any]] = []
        passed = 0

        # Minimum tap/click target threshold by platform
        pt = platform_target.lower()
        if "android" in pt:
            min_target = 48.0
            target_wcag = "2.5.8 Target Size / Android 48x48dp (AA)"
        elif "ios" in pt or "mobile" in pt:
            min_target = 44.0
            target_wcag = "2.5.8 Target Size / iOS 44x44pt (AA)"
        else:
            min_target = 24.0
            target_wcag = "2.5.8 Target Size (Minimum 24x24dp) (AA)"

        interactive_actions = {"tap", "longPress", "increase", "decrease", "setText", "scrollLeft", "scrollRight", "scrollUp", "scrollDown"}
        interactive_flags = {"isButton", "isLink", "isTextField", "isSlider", "hasCheckedState", "hasToggledState", "isToggled"}

        if not nodes:
            findings.append(
                {
                    "rule_id": "flutter-empty-semantics-tree",
                    "principle": "robust",
                    "severity": "critical",
                    "wcag": "4.1.2 Name, Role, Value (A)",
                    "message": "Flutter Semantics Tree is empty or could not be generated.",
                    "details": {"semantics_status": sem_status, "raw_preview": raw_sem[:240]},
                }
            )
        else:
            passed += 1

        interactive_nodes: List[Dict[str, Any]] = []
        focusable_count = 0
        header_count = 0
        labeled_text_count = 0
        unlabeled_interactive = 0
        undersized_targets = 0
        redundant_labels = 0
        missing_role_tappables = 0

        for n in nodes:
            if n.get("invisible") or n.get("merged_into_parent"):
                continue
            acts = set(n.get("actions") or [])
            flgs = set(n.get("flags") or [])
            label = (n.get("label") or "").strip()
            tooltip = (n.get("tooltip") or "").strip()
            hint = (n.get("hint") or "").strip()
            value = (n.get("value") or "").strip()
            accessible_name = label or tooltip or value or hint
            rect = n.get("rect")

            if "isFocusable" in flgs or "isFocused" in flgs:
                focusable_count += 1
            if "isHeader" in flgs:
                header_count += 1
            if accessible_name:
                labeled_text_count += 1

            is_interactive = bool(acts & interactive_actions) or bool(flgs & interactive_flags)
            if not is_interactive:
                continue

            interactive_nodes.append(
                {
                    "id": n["id"],
                    "label": accessible_name[:80],
                    "actions": sorted(acts),
                    "flags": sorted(flgs),
                    "rect": rect,
                }
            )

            # 1. Unlabeled interactive control (WCAG 4.1.2 / 1.1.1)
            if not accessible_name and not (acts <= {"scrollUp", "scrollDown", "scrollLeft", "scrollRight"}):
                unlabeled_interactive += 1
                if unlabeled_interactive <= 15:
                    findings.append(
                        {
                            "rule_id": "flutter-unlabeled-interactive",
                            "principle": "robust",
                            "severity": "critical",
                            "wcag": "4.1.2 Name, Role, Value (A)",
                            "message": f"Interactive SemanticsNode#{n['id']} (actions={sorted(acts)}, flags={sorted(flgs)}) has no accessible label, tooltip, or hint.",
                            "details": {"node_id": n["id"], "rect": rect, "actions": sorted(acts), "flags": sorted(flgs)},
                        }
                    )

            # 2. Target Size Check (WCAG 2.5.8 / Mobile Tap Targets)
            if rect and ("tap" in acts or "longPress" in acts or "isButton" in flgs or "isLink" in flgs):
                w, h = float(rect["width"]), float(rect["height"])
                if w > 0 and h > 0 and (w < min_target or h < min_target):
                    undersized_targets += 1
                    if undersized_targets <= 15:
                        sev = "serious" if (w < 20 or h < 20) else "moderate"
                        findings.append(
                            {
                                "rule_id": "flutter-target-size",
                                "principle": "operable",
                                "severity": sev,
                                "wcag": target_wcag,
                                "message": f"Interactive SemanticsNode#{n['id']} ('{accessible_name[:40]}') has size {w}x{h}dp (below {min_target:.0f}x{min_target:.0f}dp minimum).",
                                "details": {"node_id": n["id"], "label": accessible_name[:60], "rect": rect, "minimum": min_target},
                            }
                        )

            # 3. Missing button/link/control role on tappable node
            if "tap" in acts and not (flgs & {"isButton", "isLink", "isTextField", "hasCheckedState", "hasToggledState", "isSlider"}):
                missing_role_tappables += 1
                if missing_role_tappables <= 10:
                    findings.append(
                        {
                            "rule_id": "flutter-missing-semantic-role",
                            "principle": "robust",
                            "severity": "moderate",
                            "wcag": "4.1.2 Name, Role, Value (A)",
                            "message": f"Tappable SemanticsNode#{n['id']} ('{accessible_name[:40]}') lacks a semantic control role (e.g., button, link, textField, checkbox).",
                            "details": {"node_id": n["id"], "label": accessible_name[:60], "flags": sorted(flgs)},
                        }
                    )

            # 4. Redundant role word in label or duplicated label+tooltip
            if label and tooltip and label.lower() == tooltip.lower():
                redundant_labels += 1
                if redundant_labels <= 8:
                    findings.append(
                        {
                            "rule_id": "flutter-redundant-label-tooltip",
                            "principle": "understandable",
                            "severity": "minor",
                            "wcag": "2.4.6 Headings and Labels (AA)",
                            "message": f"SemanticsNode#{n['id']} repeats the exact same text in both label and tooltip ('{label[:40]}'), causing duplicate screen-reader announcements.",
                            "details": {"node_id": n["id"], "label": label[:60]},
                        }
                    )
            if "isButton" in flgs and label.lower().endswith(" button"):
                findings.append(
                    {
                        "rule_id": "flutter-redundant-role-in-label",
                        "principle": "understandable",
                        "severity": "minor",
                        "wcag": "2.4.6 Headings and Labels (AA)",
                        "message": f"Button SemanticsNode#{n['id']} label '{label[:40]}' includes the word 'button' while isButton is already set.",
                        "details": {"node_id": n["id"], "label": label[:60]},
                    }
                )

        if interactive_nodes and unlabeled_interactive == 0:
            passed += 1
        if interactive_nodes and undersized_targets == 0:
            passed += 1

        # 5. Focusability check
        if len(interactive_nodes) >= 3 and focusable_count == 0:
            findings.append(
                {
                    "rule_id": "flutter-no-focusable-nodes",
                    "principle": "operable",
                    "severity": "serious",
                    "wcag": "2.1.1 Keyboard (A)",
                    "message": f"Found {len(interactive_nodes)} interactive semantics nodes but 0 focusable nodes for keyboard/switch traversal.",
                }
            )
        elif focusable_count > 0:
            passed += 1

        # 6. Heading landmarks on rich screens
        if labeled_text_count >= 10 and header_count == 0:
            findings.append(
                {
                    "rule_id": "flutter-missing-headers",
                    "principle": "operable",
                    "severity": "minor",
                    "wcag": "2.4.6 Headings and Labels (AA)",
                    "message": f"Screen exposes {labeled_text_count} labeled semantics nodes but 0 header landmarks (Semantics(header: true)).",
                }
            )
        elif header_count > 0:
            passed += 1

        # 7. Check Widget Inspector Tree for raw GestureDetector / Image / TextScaler issues
        widget_stats = {"total_widgets": 0, "gesture_detectors": 0, "images": 0, "semantics_widgets": 0}

        def walk_widget(w: Any) -> None:
            if not isinstance(w, dict):
                return
            widget_stats["total_widgets"] += 1
            desc = str(w.get("description") or "")
            if desc.startswith("GestureDetector"):
                widget_stats["gesture_detectors"] += 1
            elif desc.startswith("Image") or desc.startswith("RawImage"):
                widget_stats["images"] += 1
            elif desc.startswith("Semantics") or desc.startswith("MergeSemantics") or desc.startswith("ExcludeSemantics"):
                widget_stats["semantics_widgets"] += 1
            for child in w.get("children") or []:
                walk_widget(child)

        if isinstance(widget_tree, dict) and "error" not in widget_tree:
            walk_widget(widget_tree)
            passed += 1

        # 8. Check captured Flutter runtime logs for layout overflows (WCAG 1.4.4 / 1.4.10)
        overflow_logs = [line for line in self.log_buffer if "overflowed by" in line.lower() or "renderflex overflowed" in line.lower()]
        if overflow_logs:
            findings.append(
                {
                    "rule_id": "flutter-layout-overflow",
                    "principle": "perceivable",
                    "severity": "serious",
                    "wcag": "1.4.10 Reflow / 1.4.4 Resize Text (AA)",
                    "message": f"Detected {len(overflow_logs)} RenderFlex layout overflow error(s) in Flutter runtime logs.",
                    "details": {"sample_errors": overflow_logs[:5]},
                }
            )
        else:
            passed += 1

        score = compute_accessibility_score(findings, passed_checks=passed, platform=f"flutter ({self.device or platform_target})")
        return {
            "vm_service_uri": self.raw_uri,
            "device": self.device,
            "platform_target": platform_target,
            "score": score,
            "semantics_summary": {
                "semantics_enabled": sem_status.get("semantics_enabled"),
                "total_nodes": len(nodes),
                "interactive_nodes": len(interactive_nodes),
                "focusable_nodes": focusable_count,
                "header_nodes": header_count,
            },
            "widget_inspector_summary": widget_stats,
            "findings": findings,
            "interactive_nodes": interactive_nodes[:40],
        }

    def close(self) -> None:
        try:
            self.rpc.close()
        except Exception:
            pass
        if self.proc is not None and self.proc.poll() is None:
            try:
                if self.proc.stdin and self.app_id:
                    stop_cmd = json.dumps([{"id": 99, "method": "app.stop", "params": {"appId": self.app_id}}]) + "\n"
                    self.proc.stdin.write(stop_cmd.encode("utf-8"))
                    self.proc.stdin.flush()
                    self.proc.wait(timeout=4)
            except Exception:
                pass
            if self.proc.poll() is None:
                try:
                    self.proc.terminate()
                    self.proc.wait(timeout=3)
                except Exception:
                    try:
                        self.proc.kill()
                    except Exception:
                        pass


def launch_flutter_app_session(
    project_root: str,
    device: Optional[str] = None,
    target: Optional[str] = None,
    timeout_seconds: float = 90.0,
) -> FlutterDevToolsSession:
    """Launch a Flutter app in debug mode via `flutter run --machine` and connect to its VM Service."""
    flutter = find_flutter_bin()
    if not flutter:
        raise RuntimeError("Flutter binary not found in PATH.")

    root = str(Path(project_root).resolve())
    if not os.path.isfile(os.path.join(root, "pubspec.yaml")):
        raise FileNotFoundError(f"No pubspec.yaml found in '{root}'.")

    cmd = [flutter, "run", "--machine"]
    if device:
        cmd.extend(["-d", device])
    if target:
        cmd.extend(["-t", target])

    env = dict(os.environ)
    env["PATH"] = FLUTTER_PATH
    proc = subprocess.Popen(
        cmd,
        cwd=root,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )

    log_buffer: List[str] = []
    state: Dict[str, Any] = {"ws_uri": None, "app_id": None, "started": False, "error": None}
    ready_ev = threading.Event()

    def read_stdout() -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            if line.startswith("[") and line.endswith("]"):
                try:
                    events = json.loads(line)
                    for ev in events:
                        ev_name = ev.get("event")
                        params = ev.get("params") or {}
                        if ev_name == "app.start":
                            state["app_id"] = params.get("appId")
                        elif ev_name == "app.debugPort":
                            state["ws_uri"] = params.get("wsUri") or params.get("baseUri")
                        elif ev_name == "app.started":
                            state["started"] = True
                            if state["ws_uri"]:
                                ready_ev.set()
                        elif ev_name == "app.log":
                            msg = str(params.get("log", ""))
                            if msg:
                                log_buffer.append(msg)
                                if len(log_buffer) > 200:
                                    log_buffer.pop(0)
                        elif ev_name == "app.stop":
                            if not ready_ev.is_set():
                                state["error"] = str(params.get("error") or "Flutter app stopped before starting.")
                                ready_ev.set()
                except json.JSONDecodeError:
                    log_buffer.append(line)
            else:
                log_buffer.append(line)

    def read_stderr() -> None:
        assert proc.stderr is not None
        for raw in proc.stderr:
            line = raw.decode("utf-8", errors="replace").strip()
            if line:
                log_buffer.append(line)
                if len(log_buffer) > 200:
                    log_buffer.pop(0)

    threading.Thread(target=read_stdout, daemon=True).start()
    threading.Thread(target=read_stderr, daemon=True).start()

    ready_ev.wait(timeout=timeout_seconds)
    if state["error"] or not state["ws_uri"]:
        try:
            proc.terminate()
        except Exception:
            pass
        tail = " | ".join(log_buffer[-8:])
        raise RuntimeError(f"Failed to launch Flutter app: {state['error'] or 'Timed out waiting for VM Service URI'}. Logs: {tail}")

    return FlutterDevToolsSession(
        vm_service_uri=str(state["ws_uri"]),
        proc=proc,
        app_id=state["app_id"],
        project_root=root,
        device=device,
        log_buffer=log_buffer,
    )
