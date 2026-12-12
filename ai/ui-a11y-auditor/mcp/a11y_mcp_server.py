#!/usr/bin/env python3
"""UI Accessibility Auditor MCP Server (Web CDP/BiDi + Flutter DevTools/VM Service).

Zero third-party dependencies (Python 3.9+ standard library only).
Runs over MCP JSON-RPC 2.0 stdio and manages:
  - Project auto-detection (Web vs. Flutter)
  - Web dev server lifecycle + Chromium CDP / Firefox WebDriver BiDi live audits
  - Flutter app launch / DevTools VM Service attachment + live Semantics & Widget Inspector audits
  - Unified deterministic WCAG 2.1/2.2 POUR 0-100 scoring
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Ensure sibling modules under mcp/ are importable regardless of cwd
sys.path.insert(0, str(Path(__file__).resolve().parent))

from flutter_driver import (
    FlutterDevToolsSession,
    detect_flutter_devices,
    find_flutter_bin,
    launch_flutter_app_session,
)
from scoring import compute_accessibility_score
from web_driver import (
    WEB_A11Y_AUDIT_JS,
    BaseBrowserSession,
    detect_installed_browsers,
    find_free_port,
    open_browser_session,
    run_full_web_audit,
)


def build_enriched_path() -> str:
    existing = os.environ.get("PATH", "")
    parts = [p for p in existing.split(os.pathsep) if p]
    home = str(Path.home())
    candidates = [
        os.path.join(home, "bin", "flutter", "bin"),
        os.path.join(home, "flutter", "bin"),
        os.path.join(home, "development", "flutter", "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        os.path.join(home, ".local", "bin"),
        os.path.join(home, ".bun", "bin"),
        os.path.join(home, ".deno", "bin"),
    ]
    for c in candidates:
        if c not in parts and os.path.isdir(c):
            parts.insert(0, c)
    return os.pathsep.join(parts)


ENRICHED_PATH = build_enriched_path()


class WebAppProcess:
    """Manages a locally started web dev server or static HTTP server."""

    def __init__(self, proc: subprocess.Popen, url: str, command: List[str], cwd: str) -> None:
        self.proc = proc
        self.url = url
        self.command = command
        self.cwd = cwd
        self.logs: List[str] = []
        threading.Thread(target=self._drain, args=(proc.stdout,), daemon=True).start()
        threading.Thread(target=self._drain, args=(proc.stderr,), daemon=True).start()

    def _drain(self, stream: Any) -> None:
        if stream is None:
            return
        try:
            for raw in stream:
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line:
                    self.logs.append(line)
                    if len(self.logs) > 150:
                        self.logs.pop(0)
        except Exception:
            pass

    def stop(self) -> None:
        if self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=4)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass


def detect_web_framework(root: Path) -> Dict[str, Any]:
    pkg_path = root / "package.json"
    info: Dict[str, Any] = {
        "is_web": False,
        "framework": None,
        "package_manager": None,
        "scripts": {},
        "suggested_command": None,
        "default_port": None,
    }
    if pkg_path.is_file():
        try:
            pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pkg = {}
        deps = {}
        deps.update(pkg.get("dependencies") or {})
        deps.update(pkg.get("devDependencies") or {})
        scripts = pkg.get("scripts") or {}
        info["scripts"] = scripts

        if (root / "pnpm-lock.yaml").exists():
            pm = "pnpm"
        elif (root / "yarn.lock").exists():
            pm = "yarn"
        elif (root / "bun.lockb").exists() or (root / "bun.lock").exists():
            pm = "bun"
        else:
            pm = "npm"
        info["package_manager"] = pm

        fw_checks = [
            ("next", "Next.js", 3000),
            ("vite", "Vite", 5173),
            ("@angular/core", "Angular", 4200),
            ("@sveltejs/kit", "SvelteKit", 5173),
            ("svelte", "Svelte", 5173),
            ("nuxt", "Nuxt", 3000),
            ("astro", "Astro", 4321),
            ("react-scripts", "Create React App", 3000),
            ("react", "React", 5173),
            ("vue", "Vue", 5173),
        ]
        for dep_key, fw_name, port in fw_checks:
            if dep_key in deps:
                info["is_web"] = True
                info["framework"] = fw_name
                info["default_port"] = port
                break

        for script_name in ("dev", "start", "serve", "preview"):
            if script_name in scripts:
                info["is_web"] = True
                run_prefix = f"{pm} run {script_name}" if pm == "npm" else f"{pm} {script_name}"
                info["suggested_command"] = run_prefix
                if not info["default_port"]:
                    info["default_port"] = 3000
                break

    if not info["is_web"] and (root / "index.html").is_file():
        info["is_web"] = True
        info["framework"] = "Static HTML"
        info["suggested_command"] = "static"
        info["default_port"] = 8080

    return info


def detect_flutter_project(root: Path) -> Dict[str, Any]:
    pubspec = root / "pubspec.yaml"
    if not pubspec.is_file():
        return {"is_flutter": False}
    try:
        text = pubspec.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {"is_flutter": False}
    is_flutter = bool(re.search(r"^\s*sdk:\s*flutter\b", text, re.MULTILINE))
    platforms = [
        p for p in ("macos", "linux", "windows", "web", "ios", "android") if (root / p).is_dir()
    ]
    return {
        "is_flutter": is_flutter,
        "platforms": platforms,
        "flutter_bin": find_flutter_bin(),
    }


def wait_for_http_ready(url: str, timeout: float = 30.0, proc: Optional[subprocess.Popen] = None) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc is not None and proc.poll() is not None:
            return False
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                if resp.status < 500:
                    return True
        except urllib.error.HTTPError as e:
            if e.code < 500:
                return True
        except Exception:
            pass
        time.sleep(0.4)
    return False


class UIA11yMCPServer:
    """MCP server coordinating Web and Flutter live accessibility sessions."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seq = 0
        self._web_apps: Dict[str, WebAppProcess] = {}
        self._browsers: Dict[str, BaseBrowserSession] = {}
        self._flutter_sessions: Dict[str, FlutterDevToolsSession] = {}

    def _next_id(self, prefix: str) -> str:
        with self._lock:
            self._seq += 1
            return f"{prefix}-{self._seq}"

    def shutdown_all(self) -> None:
        with self._lock:
            for b in list(self._browsers.values()):
                b.close()
            self._browsers.clear()
            for a in list(self._web_apps.values()):
                a.stop()
            self._web_apps.clear()
            for f in list(self._flutter_sessions.values()):
                f.close()
            self._flutter_sessions.clear()

    def tool_definitions(self) -> List[Dict[str, Any]]:
        return [
            {
                "name": "a11y_detect_project",
                "description": (
                    "Inspect a workspace directory to detect whether it is a Web app, Flutter app, or both; "
                    "reports detected frameworks, dev commands, available browsers (Chromium CDP / Firefox BiDi), "
                    "Flutter SDK availability, and active audit sessions."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "workspace_root": {"type": "string", "description": "Absolute path to the project directory."}
                    },
                    "required": ["workspace_root"],
                },
            },
            {
                "name": "web_start_app",
                "description": (
                    "Start a local web application dev server (or built-in static HTTP server for plain HTML) "
                    "in the background and wait until its URL is reachable. Returns `app_session_id` and `url`."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "workspace_root": {"type": "string", "description": "Absolute path to the web project root."},
                        "command": {
                            "type": "string",
                            "description": "Optional explicit start command (e.g. 'npm run dev'). Use 'static' for Python static HTTP server; auto-detected if omitted.",
                        },
                        "port": {"type": "integer", "description": "Optional expected port number."},
                        "url": {"type": "string", "description": "Optional full URL to poll for readiness (defaults to http://127.0.0.1:<port>)."},
                        "timeout_seconds": {"type": "number", "description": "Seconds to wait for server readiness (default 35)."},
                    },
                    "required": ["workspace_root"],
                },
            },
            {
                "name": "web_open_page",
                "description": (
                    "Launch a real browser session (auto-selecting Chromium CDP or Firefox WebDriver BiDi) and "
                    "navigate to a URL. Returns `browser_session_id` for auditing and interaction."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "url": {"type": "string", "description": "Target URL to open (e.g. http://localhost:5173)."},
                        "browser": {"type": "string", "description": "Optional preferred browser ('chrome', 'chromium', 'firefox', 'cdp', 'bidi')."},
                        "headless": {"type": "boolean", "description": "Run headless (default true)."},
                        "viewport_width": {"type": "integer", "description": "Initial viewport width in CSS px (default 1280)."},
                        "viewport_height": {"type": "integer", "description": "Initial viewport height in CSS px (default 800)."},
                    },
                    "required": ["url"],
                },
            },
            {
                "name": "web_audit_page",
                "description": (
                    "Run a comprehensive live WCAG 2.1/2.2 A/AA accessibility audit on the current browser page: "
                    "computed color contrast, images/SVGs/media, form labels, landmarks, headings, ARIA validity, "
                    "target sizes, interactive Tab keyboard traversal & focus visibility, 320px reflow check, and "
                    "Chromium AX tree summary. Returns a deterministic 0-100 Accessibility Score and detailed findings."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "browser_session_id": {"type": "string", "description": "Session ID returned by web_open_page."},
                        "include_keyboard_walk": {"type": "boolean", "description": "Dispatch real Tab key presses to verify focus traps and focus rings (default true)."},
                        "include_reflow_check": {"type": "boolean", "description": "Test 320px viewport width for horizontal reflow overflow (default true)."},
                    },
                    "required": ["browser_session_id"],
                },
            },
            {
                "name": "web_interact",
                "description": (
                    "Interact with the live web UI so you can audit dialogs, menus, tabs, forms, and sub-routes. "
                    "Supports click, type, press_key, focus, scroll, navigate, set_viewport, and list_interactive."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "browser_session_id": {"type": "string", "description": "Active browser session ID."},
                        "action": {
                            "type": "string",
                            "enum": ["click", "type", "press_key", "focus", "scroll", "navigate", "set_viewport", "list_interactive"],
                            "description": "UI interaction to execute.",
                        },
                        "selector": {"type": "string", "description": "CSS selector (for click, type, focus)."},
                        "text": {"type": "string", "description": "Text to type (for type) or visible text fallback to click."},
                        "key": {"type": "string", "description": "Key name for press_key (e.g. Tab, Enter, Escape, Space, ArrowDown)."},
                        "url": {"type": "string", "description": "Destination URL for navigate."},
                        "viewport_width": {"type": "integer", "description": "Viewport width for set_viewport."},
                        "viewport_height": {"type": "integer", "description": "Viewport height for set_viewport."},
                        "scroll_y": {"type": "integer", "description": "Pixels to scroll vertically for scroll (default 500)."},
                    },
                    "required": ["browser_session_id", "action"],
                },
            },
            {
                "name": "web_stop_session",
                "description": "Close a browser session and/or stop a started web dev server cleanly.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "browser_session_id": {"type": "string", "description": "Optional browser session ID to close."},
                        "app_session_id": {"type": "string", "description": "Optional web app server session ID to stop."},
                    },
                },
            },
            {
                "name": "flutter_detect_devices",
                "description": "List available Flutter target devices (macOS, Linux, Windows, iOS/Android simulators, Chrome).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_root": {"type": "string", "description": "Optional Flutter project root."}
                    },
                },
            },
            {
                "name": "flutter_launch_app",
                "description": (
                    "Launch a Flutter app in debug mode via `flutter run --machine`, connect to its Dart VM Service "
                    "(Flutter DevTools protocol), enable live semantics without modifying code, and return `flutter_session_id`."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_root": {"type": "string", "description": "Absolute path to the Flutter project root."},
                        "device": {"type": "string", "description": "Flutter device ID (e.g. 'macos', 'linux', 'windows', 'chrome')."},
                        "target": {"type": "string", "description": "Optional entrypoint Dart file (default lib/main.dart)."},
                        "timeout_seconds": {"type": "number", "description": "Launch timeout in seconds (default 90)."},
                    },
                    "required": ["project_root"],
                },
            },
            {
                "name": "flutter_connect_devtools",
                "description": (
                    "Connect directly to an already-running Flutter app's VM Service or DevTools URI "
                    "(e.g. http://127.0.0.1:PORT/TOKEN/ or ws://.../ws) to audit its live UI."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "vm_service_uri": {"type": "string", "description": "Dart VM Service or Flutter DevTools URI."},
                        "device": {"type": "string", "description": "Optional device label (e.g. macos, ios, android)."},
                    },
                    "required": ["vm_service_uri"],
                },
            },
            {
                "name": "flutter_audit_accessibility",
                "description": (
                    "Run a live Flutter DevTools accessibility audit over VM Service: activates SemanticsBinding, "
                    "dumps & parses the full Semantics Tree, inspects the DevTools Widget Inspector tree, checks "
                    "unlabeled interactive nodes, target sizes, missing semantic roles, redundant labels, focusability, "
                    "headings, and RenderFlex overflow errors, and returns a 0-100 WCAG Accessibility Score."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "flutter_session_id": {"type": "string", "description": "Session ID from flutter_launch_app or flutter_connect_devtools."},
                        "platform_target": {
                            "type": "string",
                            "enum": ["desktop", "ios", "android"],
                            "description": "Target platform for tap target thresholds: desktop=24dp, ios=44pt, android=48dp (default desktop).",
                        },
                    },
                    "required": ["flutter_session_id"],
                },
            },
            {
                "name": "flutter_get_semantics_tree",
                "description": "Fetch the parsed live Flutter DevTools Semantics Tree (node IDs, rects, labels, flags, actions).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "flutter_session_id": {"type": "string", "description": "Active Flutter session ID."},
                        "order": {
                            "type": "string",
                            "enum": ["traversal", "hit_test"],
                            "description": "Tree traversal order (default traversal).",
                        },
                        "include_raw": {"type": "boolean", "description": "Include raw Flutter dump text (default false)."},
                    },
                    "required": ["flutter_session_id"],
                },
            },
            {
                "name": "flutter_get_widget_tree",
                "description": "Fetch the live Flutter DevTools Widget Inspector summary tree.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "flutter_session_id": {"type": "string", "description": "Active Flutter session ID."},
                        "summary_only": {"type": "boolean", "description": "Return user-code summary tree only (default true)."},
                    },
                    "required": ["flutter_session_id"],
                },
            },
            {
                "name": "flutter_interact",
                "description": (
                    "Interact with the live Flutter UI via DevTools / VM Service without editing code: "
                    "dispatch SemanticsActions (tap, long_press, focus, scroll_up/down, increase/decrease), "
                    "step keyboard focus (next_focus, previous_focus), or toggle light/dark brightness."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "flutter_session_id": {"type": "string", "description": "Active Flutter session ID."},
                        "action": {
                            "type": "string",
                            "enum": [
                                "tap",
                                "long_press",
                                "focus",
                                "scroll_up",
                                "scroll_down",
                                "scroll_left",
                                "scroll_right",
                                "increase",
                                "decrease",
                                "next_focus",
                                "previous_focus",
                                "toggle_brightness",
                                "set_platform",
                            ],
                            "description": "Live UI interaction to perform.",
                        },
                        "node_id": {"type": "integer", "description": "Target SemanticsNode ID (from flutter_get_semantics_tree or flutter_audit_accessibility)."},
                        "label": {"type": "string", "description": "Alternative substring match against SemanticsNode label/tooltip/hint."},
                        "brightness": {"type": "string", "enum": ["light", "dark"], "description": "Theme brightness for toggle_brightness."},
                        "platform": {"type": "string", "description": "Target platform for set_platform (e.g. iOS, android, macOS)."},
                    },
                    "required": ["flutter_session_id", "action"],
                },
            },
            {
                "name": "flutter_stop_app",
                "description": "Stop a launched Flutter app and close its VM Service DevTools connection.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "flutter_session_id": {"type": "string", "description": "Active Flutter session ID."}
                    },
                    "required": ["flutter_session_id"],
                },
            },
            {
                "name": "a11y_compute_score",
                "description": (
                    "Compute or aggregate a deterministic 0-100 WCAG 2.1/2.2 POUR Accessibility Score across "
                    "multiple audited pages/screens or manually collected findings."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "findings": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "rule_id": {"type": "string"},
                                    "principle": {"type": "string", "enum": ["perceivable", "operable", "understandable", "robust"]},
                                    "severity": {"type": "string", "enum": ["critical", "serious", "moderate", "minor"]},
                                    "wcag": {"type": "string"},
                                    "message": {"type": "string"},
                                    "count": {"type": "integer"},
                                },
                                "required": ["rule_id", "principle", "severity", "message"],
                            },
                            "description": "List of accessibility findings to score.",
                        },
                        "passed_checks": {"type": "integer", "description": "Count of passed checks."},
                        "platform": {"type": "string", "description": "Platform label (e.g. web, flutter)."},
                    },
                    "required": ["findings"],
                },
            },
            {
                "name": "a11y_get_web_audit_script",
                "description": (
                    "Return the standalone browser WCAG 2.1/2.2 audit JavaScript snippet for fallback execution "
                    "inside Antigravity's built-in browser subagent when no local Chromium/Firefox binary is present."
                ),
                "inputSchema": {"type": "object", "properties": {}},
            },
        ]

    def call_tool(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        handlers = {
            "a11y_detect_project": self._tool_detect_project,
            "web_start_app": self._tool_web_start_app,
            "web_open_page": self._tool_web_open_page,
            "web_audit_page": self._tool_web_audit_page,
            "web_interact": self._tool_web_interact,
            "web_stop_session": self._tool_web_stop_session,
            "flutter_detect_devices": self._tool_flutter_detect_devices,
            "flutter_launch_app": self._tool_flutter_launch_app,
            "flutter_connect_devtools": self._tool_flutter_connect_devtools,
            "flutter_audit_accessibility": self._tool_flutter_audit_accessibility,
            "flutter_get_semantics_tree": self._tool_flutter_get_semantics_tree,
            "flutter_get_widget_tree": self._tool_flutter_get_widget_tree,
            "flutter_interact": self._tool_flutter_interact,
            "flutter_stop_app": self._tool_flutter_stop_app,
            "a11y_compute_score": self._tool_compute_score,
            "a11y_get_web_audit_script": self._tool_get_web_audit_script,
        }
        fn = handlers.get(name)
        if not fn:
            raise ValueError(f"Unknown tool: {name}")
        return fn(args or {})

    def _tool_detect_project(self, args: Dict[str, Any]) -> Dict[str, Any]:
        root = Path(args["workspace_root"]).resolve()
        if not root.is_dir():
            raise FileNotFoundError(f"Directory not found: {root}")
        flutter_info = detect_flutter_project(root)
        web_info = detect_web_framework(root)
        browsers = detect_installed_browsers()

        if flutter_info.get("is_flutter") and web_info.get("is_web"):
            recommended = "hybrid (Flutter + Web)"
        elif flutter_info.get("is_flutter"):
            recommended = "flutter"
        elif web_info.get("is_web"):
            recommended = "web"
        else:
            recommended = "unknown"

        return {
            "workspace_root": str(root),
            "recommended_mode": recommended,
            "flutter": flutter_info,
            "web": web_info,
            "installed_browsers": browsers,
            "active_sessions": {
                "web_apps": list(self._web_apps.keys()),
                "browsers": list(self._browsers.keys()),
                "flutter": list(self._flutter_sessions.keys()),
            },
        }

    def _tool_web_start_app(self, args: Dict[str, Any]) -> Dict[str, Any]:
        root = Path(args["workspace_root"]).resolve()
        if not root.is_dir():
            raise FileNotFoundError(f"Directory not found: {root}")

        detected = detect_web_framework(root)
        cmd_str = args.get("command") or detected.get("suggested_command")
        if not cmd_str:
            raise RuntimeError("Could not infer web dev server command. Pass `command` explicitly (or 'static' for HTML).")

        port = int(args.get("port") or 0)
        if cmd_str == "static":
            port = port or find_free_port()
            cmd = [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"]
            url = args.get("url") or f"http://127.0.0.1:{port}/"
        else:
            port = port or int(detected.get("default_port") or 3000)
            cmd = shlex.split(cmd_str)
            url = args.get("url") or f"http://127.0.0.1:{port}/"

        env = dict(os.environ)
        env["PATH"] = ENRICHED_PATH
        env["BROWSER"] = "none"
        env["CI"] = "true"
        proc = subprocess.Popen(
            cmd,
            cwd=str(root),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        app_proc = WebAppProcess(proc, url, cmd, str(root))
        timeout = float(args.get("timeout_seconds", 35.0))

        # Poll requested URL; also watch stdout for actual dev server URL (e.g. Vite choosing 5174)
        deadline = time.time() + timeout
        ready = False
        url_re = re.compile(r"https?://(?:localhost|127\.0\.0\.1|\[::1\]):(\d+)[^\s\"']*")
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            for line in list(app_proc.logs)[-10:]:
                m = url_re.search(line)
                if m:
                    candidate = m.group(0).rstrip(".,;)")
                    if wait_for_http_ready(candidate, timeout=1.2, proc=proc):
                        url = candidate
                        app_proc.url = url
                        ready = True
                        break
            if ready:
                break
            if wait_for_http_ready(url, timeout=1.0, proc=proc):
                ready = True
                break

        if not ready:
            tail = " | ".join(app_proc.logs[-10:])
            app_proc.stop()
            raise RuntimeError(f"Web app failed to become reachable at {url}. Logs: {tail}")

        sid = self._next_id("webapp")
        self._web_apps[sid] = app_proc
        return {"app_session_id": sid, "url": url, "command": cmd, "pid": proc.pid}

    def _tool_web_open_page(self, args: Dict[str, Any]) -> Dict[str, Any]:
        url = str(args["url"])
        session = open_browser_session(
            browser=args.get("browser"),
            headless=bool(args.get("headless", True)),
            width=int(args.get("viewport_width", 1280)),
            height=int(args.get("viewport_height", 800)),
        )
        try:
            nav = session.navigate(url)
        except Exception:
            session.close()
            raise
        sid = self._next_id("browser")
        self._browsers[sid] = session
        return {
            "browser_session_id": sid,
            "browser": session.browser_name,
            "protocol": session.protocol,
            "url": nav.get("url") if isinstance(nav, dict) else url,
            "title": nav.get("title") if isinstance(nav, dict) else "",
        }

    def _get_browser(self, sid: str) -> BaseBrowserSession:
        sess = self._browsers.get(sid)
        if not sess:
            raise KeyError(f"Unknown browser_session_id: {sid}")
        return sess

    def _tool_web_audit_page(self, args: Dict[str, Any]) -> Dict[str, Any]:
        sess = self._get_browser(str(args["browser_session_id"]))
        return run_full_web_audit(
            sess,
            include_keyboard_walk=bool(args.get("include_keyboard_walk", True)),
            include_reflow_check=bool(args.get("include_reflow_check", True)),
        )

    def _tool_web_interact(self, args: Dict[str, Any]) -> Dict[str, Any]:
        sess = self._get_browser(str(args["browser_session_id"]))
        action = str(args["action"])

        if action == "navigate":
            nav = sess.navigate(str(args["url"]))
            return {"action": "navigate", "page": nav}

        if action == "set_viewport":
            w = int(args.get("viewport_width", 1280))
            h = int(args.get("viewport_height", 800))
            sess.set_viewport(w, h)
            time.sleep(0.2)
            return {"action": "set_viewport", "width": w, "height": h}

        if action == "press_key":
            key = str(args.get("key", "Tab"))
            sess.press_key(key)
            time.sleep(0.2)
            active = sess.eval_json(
                "JSON.stringify({tag: document.activeElement?.tagName, id: document.activeElement?.id, text: (document.activeElement?.innerText || '').trim().slice(0, 60)})"
            )
            return {"action": "press_key", "key": key, "active_element": active}

        if action == "scroll":
            dy = int(args.get("scroll_y", 500))
            pos = sess.eval_json(f"JSON.stringify((window.scrollBy(0, {dy}), {{scrollY: window.scrollY}}))")
            return {"action": "scroll", "delta_y": dy, "position": pos}

        if action == "list_interactive":
            res = sess.eval_json(
                r"""(() => {
                  const sel = 'a[href], button, input:not([type="hidden"]), select, textarea, [role="button"], [role="tab"], [role="menuitem"], [role="link"], summary';
                  const items = Array.from(document.querySelectorAll(sel)).filter(el => {
                    const r = el.getBoundingClientRect();
                    const s = getComputedStyle(el);
                    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
                  }).slice(0, 50).map((el, i) => ({
                    index: i,
                    tag: el.tagName.toLowerCase(),
                    id: el.id || '',
                    role: el.getAttribute('role') || '',
                    label: (el.getAttribute('aria-label') || el.innerText || el.value || '').trim().slice(0, 70),
                  }));
                  return JSON.stringify(items);
                })()"""
            )
            return {"action": "list_interactive", "count": len(res or []), "elements": res}

        if action == "click":
            sel = json.dumps(args.get("selector") or "")
            txt = json.dumps(args.get("text") or "")
            res = sess.eval_json(
                f"""(() => {{
                  let el = {sel} ? document.querySelector({sel}) : null;
                  if (!el && {txt}) {{
                    const want = {txt}.toLowerCase();
                    const all = Array.from(document.querySelectorAll('a, button, [role="button"], [role="tab"], [role="menuitem"], summary, label'));
                    el = all.find(e => ((e.innerText || e.getAttribute('aria-label') || '').trim().toLowerCase()).includes(want));
                  }}
                  if (!el) return JSON.stringify({{clicked: false, error: 'Element not found'}});
                  el.scrollIntoView({{block: 'center'}});
                  el.click();
                  return JSON.stringify({{clicked: true, tag: el.tagName.toLowerCase(), text: (el.innerText || el.getAttribute('aria-label') || '').trim().slice(0, 60)}});
                }})()"""
            )
            time.sleep(0.35)
            return {"action": "click", "result": res}

        if action == "type":
            sel = json.dumps(args.get("selector") or "")
            txt = json.dumps(args.get("text") or "")
            res = sess.eval_json(
                f"""(() => {{
                  const el = {sel} ? document.querySelector({sel}) : document.activeElement;
                  if (!el) return JSON.stringify({{typed: false, error: 'Element not found'}});
                  el.focus();
                  el.value = {txt};
                  el.dispatchEvent(new Event('input', {{bubbles: true}}));
                  el.dispatchEvent(new Event('change', {{bubbles: true}}));
                  return JSON.stringify({{typed: true, tag: el.tagName.toLowerCase(), id: el.id || ''}});
                }})()"""
            )
            time.sleep(0.2)
            return {"action": "type", "result": res}

        if action == "focus":
            sel = json.dumps(args.get("selector") or "")
            res = sess.eval_json(
                f"""(() => {{
                  const el = document.querySelector({sel});
                  if (!el) return JSON.stringify({{focused: false, error: 'Element not found'}});
                  el.focus();
                  return JSON.stringify({{focused: document.activeElement === el, tag: el.tagName.toLowerCase()}});
                }})()"""
            )
            return {"action": "focus", "result": res}

        raise ValueError(f"Unsupported web_interact action: {action}")

    def _tool_web_stop_session(self, args: Dict[str, Any]) -> Dict[str, Any]:
        stopped = {"browser_closed": False, "app_stopped": False}
        bsid = args.get("browser_session_id")
        if bsid and bsid in self._browsers:
            self._browsers.pop(bsid).close()
            stopped["browser_closed"] = True
        asid = args.get("app_session_id")
        if asid and asid in self._web_apps:
            self._web_apps.pop(asid).stop()
            stopped["app_stopped"] = True
        return stopped

    def _tool_flutter_detect_devices(self, args: Dict[str, Any]) -> Dict[str, Any]:
        return detect_flutter_devices(args.get("project_root"))

    def _tool_flutter_launch_app(self, args: Dict[str, Any]) -> Dict[str, Any]:
        sess = launch_flutter_app_session(
            project_root=str(args["project_root"]),
            device=args.get("device"),
            target=args.get("target"),
            timeout_seconds=float(args.get("timeout_seconds", 90.0)),
        )
        sem = sess.ensure_semantics_enabled()
        sid = self._next_id("flutter")
        self._flutter_sessions[sid] = sess
        return {
            "flutter_session_id": sid,
            "vm_service_uri": sess.raw_uri,
            "ws_uri": sess.ws_uri,
            "device": sess.device,
            "isolate_id": sess.isolate_id,
            "semantics_enabled": sem.get("semantics_enabled"),
            "available_devtools_extensions_count": len(sess.extensions),
        }

    def _tool_flutter_connect_devtools(self, args: Dict[str, Any]) -> Dict[str, Any]:
        sess = FlutterDevToolsSession(
            vm_service_uri=str(args["vm_service_uri"]),
            device=args.get("device"),
        )
        sem = sess.ensure_semantics_enabled()
        sid = self._next_id("flutter")
        self._flutter_sessions[sid] = sess
        return {
            "flutter_session_id": sid,
            "vm_service_uri": sess.raw_uri,
            "ws_uri": sess.ws_uri,
            "isolate_id": sess.isolate_id,
            "semantics_enabled": sem.get("semantics_enabled"),
            "available_devtools_extensions_count": len(sess.extensions),
        }

    def _get_flutter(self, sid: str) -> FlutterDevToolsSession:
        sess = self._flutter_sessions.get(sid)
        if not sess:
            raise KeyError(f"Unknown flutter_session_id: {sid}")
        return sess

    def _tool_flutter_audit_accessibility(self, args: Dict[str, Any]) -> Dict[str, Any]:
        sess = self._get_flutter(str(args["flutter_session_id"]))
        return sess.audit_accessibility(platform_target=str(args.get("platform_target", "desktop")))

    def _tool_flutter_get_semantics_tree(self, args: Dict[str, Any]) -> Dict[str, Any]:
        sess = self._get_flutter(str(args["flutter_session_id"]))
        raw, nodes = sess.dump_semantics_tree(order=str(args.get("order", "traversal")))
        out: Dict[str, Any] = {"node_count": len(nodes), "nodes": nodes}
        if args.get("include_raw"):
            out["raw"] = raw
        return out

    def _tool_flutter_get_widget_tree(self, args: Dict[str, Any]) -> Dict[str, Any]:
        sess = self._get_flutter(str(args["flutter_session_id"]))
        tree = sess.get_widget_summary_tree(summary_only=bool(args.get("summary_only", True)))
        return {"widget_tree": tree}

    def _tool_flutter_interact(self, args: Dict[str, Any]) -> Dict[str, Any]:
        sess = self._get_flutter(str(args["flutter_session_id"]))
        return sess.interact(
            action=str(args["action"]),
            node_id=args.get("node_id"),
            label=args.get("label"),
            brightness=args.get("brightness"),
            platform=args.get("platform"),
        )

    def _tool_flutter_stop_app(self, args: Dict[str, Any]) -> Dict[str, Any]:
        sid = str(args["flutter_session_id"])
        sess = self._flutter_sessions.pop(sid, None)
        if not sess:
            return {"stopped": False, "note": f"Session {sid} not found."}
        sess.close()
        return {"stopped": True, "flutter_session_id": sid}

    def _tool_compute_score(self, args: Dict[str, Any]) -> Dict[str, Any]:
        return compute_accessibility_score(
            findings=list(args.get("findings") or []),
            passed_checks=int(args.get("passed_checks", 0)),
            platform=str(args.get("platform", "multi-screen")),
        )

    def _tool_get_web_audit_script(self, _args: Dict[str, Any]) -> Dict[str, Any]:
        return {"script": WEB_A11Y_AUDIT_JS}


def run_mcp_stdio(server: UIA11yMCPServer) -> None:
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    use_content_length = False

    def send(msg: Dict[str, Any]) -> None:
        raw = json.dumps(msg, separators=(",", ":")).encode("utf-8")
        if use_content_length:
            header = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
            stdout.write(header + raw)
        else:
            stdout.write(raw + b"\n")
        stdout.flush()

    def read_message() -> Optional[Dict[str, Any]]:
        nonlocal use_content_length
        while True:
            line = stdin.readline()
            if not line:
                return None
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.lower().startswith(b"content-length:"):
                use_content_length = True
                length = int(stripped.split(b":", 1)[1].strip())
                while True:
                    hdr = stdin.readline()
                    if not hdr or hdr.strip() == b"":
                        break
                body = stdin.read(length)
                return json.loads(body.decode("utf-8"))
            return json.loads(stripped.decode("utf-8"))

    try:
        while True:
            try:
                req = read_message()
            except json.JSONDecodeError:
                continue
            if req is None:
                break

            req_id = req.get("id")
            method = req.get("method", "")
            params = req.get("params") or {}

            if method == "notifications/initialized":
                continue

            if method == "initialize":
                proto = params.get("protocolVersion") or "2024-11-05"
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": proto,
                            "capabilities": {"tools": {}},
                            "serverInfo": {
                                "name": "ui-a11y-auditor-mcp",
                                "version": "1.0.0",
                            },
                        },
                    }
                )
            elif method == "ping":
                if req_id is not None:
                    send({"jsonrpc": "2.0", "id": req_id, "result": {}})
            elif method == "tools/list":
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"tools": server.tool_definitions()},
                    }
                )
            elif method == "tools/call":
                tool_name = params.get("name", "")
                tool_args = params.get("arguments") or {}
                try:
                    data = server.call_tool(tool_name, tool_args)
                    send(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "content": [{"type": "text", "text": json.dumps(data, indent=2)}],
                                "isError": False,
                            },
                        }
                    )
                except Exception as exc:
                    send(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "content": [{"type": "text", "text": json.dumps({"error": str(exc)}, indent=2)}],
                                "isError": True,
                            },
                        }
                    )
            elif req_id is not None:
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Method not found: {method}"},
                    }
                )
    finally:
        server.shutdown_all()


if __name__ == "__main__":
    run_mcp_stdio(UIA11yMCPServer())
