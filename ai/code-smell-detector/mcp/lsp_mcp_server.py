#!/usr/bin/env python3
"""Language-agnostic LSP bridge exposed as a zero-dependency MCP server.

Runs over stdio (MCP JSON-RPC 2.0) and dynamically spawns and manages
standard Language Server Protocol (LSP) servers per (workspace_root, language).
Compatible with Python 3.9+ standard library only.
"""

from __future__ import annotations

import fnmatch
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


SYMBOL_KIND_NAMES: Dict[int, str] = {
    1: "File",
    2: "Module",
    3: "Namespace",
    4: "Package",
    5: "Class",
    6: "Method",
    7: "Property",
    8: "Field",
    9: "Constructor",
    10: "Enum",
    11: "Interface",
    12: "Function",
    13: "Variable",
    14: "Constant",
    15: "String",
    16: "Number",
    17: "Boolean",
    18: "Array",
    19: "Object",
    20: "Key",
    21: "Null",
    22: "EnumMember",
    23: "Struct",
    24: "Event",
    25: "Operator",
    26: "TypeParameter",
}

DIAGNOSTIC_SEVERITY_NAMES: Dict[int, str] = {
    1: "Error",
    2: "Warning",
    3: "Information",
    4: "Hint",
}

DIAGNOSTIC_TAG_NAMES: Dict[int, str] = {
    1: "Unnecessary",
    2: "Deprecated",
}

CONTAINER_SYMBOL_KINDS = {5, 10, 11, 23}  # Class, Enum, Interface, Struct
CALLABLE_SYMBOL_KINDS = {6, 9, 12}        # Method, Constructor, Function
FIELD_SYMBOL_KINDS = {7, 8, 13, 14, 22}   # Property, Field, Variable, Constant, EnumMember

DEFAULT_IGNORED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".dart_tool",
    "build",
    "dist",
    "out",
    "target",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".idea",
    ".vscode",
    ".next",
    ".nuxt",
    "vendor",
    "Pods",
    ".gradle",
    "coverage",
    ".cache",
}


def build_enriched_path() -> str:
    existing = os.environ.get("PATH", "")
    parts = [p for p in existing.split(os.pathsep) if p]
    home = str(Path.home())
    candidates = [
        "/opt/homebrew/bin",
        "/opt/homebrew/sbin",
        "/opt/homebrew/opt/llvm/bin",
        "/usr/local/bin",
        "/usr/local/go/bin",
        os.path.join(home, ".local", "bin"),
        os.path.join(home, ".cargo", "bin"),
        os.path.join(home, ".pyenv", "shims"),
        os.path.join(home, "go", "bin"),
        os.path.join(home, ".pub-cache", "bin"),
        os.path.join(home, ".dotnet", "tools"),
        os.path.join(home, ".rbenv", "shims"),
        os.path.join(home, ".asdf", "shims"),
        os.path.join(home, ".mise", "shims"),
        os.path.join(home, ".ghcup", "bin"),
        os.path.join(home, ".opam", "default", "bin"),
        os.path.join(home, "fvm", "default", "bin"),
        os.path.join(home, "flutter", "bin"),
        os.path.join(home, "development", "flutter", "bin"),
    ]
    for c in candidates:
        if c not in parts and os.path.isdir(c):
            parts.append(c)
    return os.pathsep.join(parts)


ENRICHED_PATH = build_enriched_path()


def which_executable(binary: str) -> Optional[str]:
    if os.path.isabs(binary) and os.access(binary, os.X_OK):
        return binary
    return shutil.which(binary, path=ENRICHED_PATH)


def path_to_uri(path: str) -> str:
    return Path(path).resolve().as_uri()


def uri_to_path(uri: str) -> str:
    if not uri.startswith("file://"):
        return uri
    parsed = urllib.parse.urlparse(uri)
    path = urllib.parse.unquote(parsed.path)
    if os.name == "nt" and path.startswith("/") and len(path) > 2 and path[2] == ":":
        path = path[1:]
    return path


def read_file_lines(path: str) -> List[str]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read().splitlines()
    except OSError:
        return []


def get_line_snippet(path: str, line_1based: int) -> str:
    lines = read_file_lines(path)
    idx = line_1based - 1
    if 0 <= idx < len(lines):
        return lines[idx].strip()[:180]
    return ""


def resolve_position_0based(
    file_path: str,
    line_1based: int,
    character_1based: Optional[int] = None,
    symbol_name: Optional[str] = None,
) -> Tuple[int, int]:
    """Convert 1-based user coordinates (or symbol_name on a line) to 0-based LSP coords."""
    line_idx = max(0, line_1based - 1)
    if symbol_name:
        lines = read_file_lines(file_path)
        if 0 <= line_idx < len(lines):
            text = lines[line_idx]
            match = re.search(rf"\b{re.escape(symbol_name)}\b", text)
            if match:
                return line_idx, match.start()
            pos = text.find(symbol_name)
            if pos >= 0:
                return line_idx, pos
    col_idx = max(0, (character_1based or 1) - 1)
    return line_idx, col_idx


class LSPConfigRegistry:
    """Loads default and user/workspace-overridden language server definitions."""

    def __init__(self, plugin_config_path: Path) -> None:
        self.plugin_config_path = plugin_config_path
        self.base_languages: Dict[str, Dict[str, Any]] = self._load_json(plugin_config_path).get("languages", {})
        user_override = Path.home() / ".gemini" / "config" / "lsp_servers.json"
        if user_override.is_file():
            self._merge_languages(self.base_languages, self._load_json(user_override).get("languages", {}))
        env_override = os.environ.get("CODE_SMELL_LSP_CONFIG")
        if env_override and Path(env_override).is_file():
            self._merge_languages(self.base_languages, self._load_json(Path(env_override)).get("languages", {}))

    @staticmethod
    def _load_json(path: Path) -> Dict[str, Any]:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    @staticmethod
    def _merge_languages(target: Dict[str, Dict[str, Any]], override: Dict[str, Dict[str, Any]]) -> None:
        for lang, spec in override.items():
            if isinstance(spec, dict):
                merged = dict(target.get(lang, {}))
                merged.update(spec)
                target[lang] = merged

    def get_languages(self, workspace_root: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
        langs = {k: dict(v) for k, v in self.base_languages.items()}
        if workspace_root:
            ws_override = Path(workspace_root) / ".lsp_servers.json"
            if ws_override.is_file():
                self._merge_languages(langs, self._load_json(ws_override).get("languages", {}))
        return langs

    def detect_language_for_file(self, file_path: str, workspace_root: Optional[str] = None) -> Optional[str]:
        ext = Path(file_path).suffix.lower()
        if not ext:
            return None
        for lang, spec in self.get_languages(workspace_root).items():
            if ext in [e.lower() for e in spec.get("extensions", [])]:
                return lang
        return None

    def resolve_server_command(self, language: str, workspace_root: Optional[str] = None) -> Tuple[Optional[List[str]], str]:
        langs = self.get_languages(workspace_root)
        spec = langs.get(language)
        if not spec:
            return None, f"Unsupported language '{language}'. Add it to ~/.gemini/config/lsp_servers.json or <workspace>/.lsp_servers.json."
        for cmd in spec.get("servers", []):
            if not cmd:
                continue
            exe = which_executable(cmd[0])
            if exe:
                return [exe] + list(cmd[1:]), ""
        hint = spec.get("installHint", f"Install a Language Server for {language}.")
        tried = ", ".join(c[0] for c in spec.get("servers", []) if c)
        return None, f"No LSP server binary found for '{language}' (tried: {tried}). {hint}"

    def detect_workspace_root(self, file_path: str, language: Optional[str] = None) -> str:
        p = Path(file_path).resolve()
        start = p.parent if p.is_file() or not p.exists() else p
        langs = self.get_languages()
        markers: List[str] = []
        if language and language in langs:
            markers.extend(langs[language].get("rootMarkers", []))
        for parent in [start] + list(start.parents):
            for marker in markers:
                if "*" in marker:
                    try:
                        if any(fnmatch.fnmatch(entry.name, marker) for entry in parent.iterdir()):
                            return str(parent)
                    except OSError:
                        pass
                elif (parent / marker).exists():
                    return str(parent)
        for parent in [start] + list(start.parents):
            if (parent / ".git").exists():
                return str(parent)
        return str(start)


class LSPClient:
    """Manages a single LSP subprocess speaking JSON-RPC over Content-Length stdio."""

    def __init__(self, command: List[str], workspace_root: str, language_id: str) -> None:
        self.command = command
        self.workspace_root = str(Path(workspace_root).resolve())
        self.workspace_uri = path_to_uri(self.workspace_root)
        self.language_id = language_id

        env = dict(os.environ)
        env["PATH"] = ENRICHED_PATH
        self.proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=self.workspace_root,
            env=env,
        )

        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: Dict[int, queue.Queue] = {}
        self._next_id = 1

        self._open_docs: Dict[str, Tuple[int, float]] = {}  # uri -> (version, mtime)
        self._diagnostics: Dict[str, List[Dict[str, Any]]] = {}
        self._diag_event = threading.Event()
        self._stderr_tail: List[str] = []
        self._closed = False
        self.capabilities: Dict[str, Any] = {}

        self._reader_thread = threading.Thread(target=self._read_loop, daemon=True)
        self._reader_thread.start()
        self._stderr_thread = threading.Thread(target=self._stderr_loop, daemon=True)
        self._stderr_thread.start()

        self._initialize()

    def is_alive(self) -> bool:
        return not self._closed and self.proc.poll() is None

    def _stderr_loop(self) -> None:
        assert self.proc.stderr is not None
        try:
            for raw in self.proc.stderr:
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line:
                    self._stderr_tail.append(line)
                    if len(self._stderr_tail) > 40:
                        self._stderr_tail.pop(0)
        except Exception:
            pass

    def _send_raw(self, payload: Dict[str, Any]) -> None:
        if self._closed or self.proc.stdin is None:
            raise RuntimeError("LSP process is not running.")
        body = json.dumps(payload).encode("utf-8")
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        with self._write_lock:
            self.proc.stdin.write(header + body)
            self.proc.stdin.flush()

    def _read_loop(self) -> None:
        assert self.proc.stdout is not None
        stream = self.proc.stdout
        try:
            while not self._closed:
                headers: Dict[str, str] = {}
                while True:
                    line = stream.readline()
                    if not line:
                        self._fail_all_pending("LSP server closed stdout unexpectedly.")
                        return
                    line_str = line.decode("ascii", errors="replace").strip()
                    if not line_str:
                        break
                    if ":" in line_str:
                        k, v = line_str.split(":", 1)
                        headers[k.strip().lower()] = v.strip()

                length_str = headers.get("content-length")
                if not length_str:
                    continue
                length = int(length_str)
                body = b""
                while len(body) < length:
                    chunk = stream.read(length - len(body))
                    if not chunk:
                        self._fail_all_pending("LSP server stream truncated.")
                        return
                    body += chunk

                try:
                    msg = json.loads(body.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    continue
                self._handle_message(msg)
        except Exception as exc:
            self._fail_all_pending(f"LSP reader error: {exc}")

    def _fail_all_pending(self, reason: str) -> None:
        time.sleep(0.05)
        tail = " | ".join(self._stderr_tail[-5:])
        full_reason = f"{reason} (stderr: {tail})" if tail else reason
        with self._pending_lock:
            for q in self._pending.values():
                q.put({"error": {"code": -32000, "message": full_reason}})
            self._pending.clear()

    def _handle_message(self, msg: Dict[str, Any]) -> None:
        msg_id = msg.get("id")
        method = msg.get("method")

        # Response to one of our requests
        if msg_id is not None and method is None:
            with self._pending_lock:
                q = self._pending.pop(msg_id, None)
            if q is not None:
                q.put(msg)
            return

        # Server-initiated request: reply cleanly so servers don't block
        if msg_id is not None and method is not None:
            result: Any = None
            if method == "workspace/configuration":
                items = msg.get("params", {}).get("items", [])
                result = [{} for _ in items]
            elif method == "workspace/workspaceFolders":
                result = [{"uri": self.workspace_uri, "name": Path(self.workspace_root).name}]
            elif method in (
                "client/registerCapability",
                "client/unregisterCapability",
                "window/workDoneProgress/create",
            ):
                result = None
            try:
                self._send_raw({"jsonrpc": "2.0", "id": msg_id, "result": result})
            except Exception:
                pass
            return

        # Server notification
        if method == "textDocument/publishDiagnostics":
            params = msg.get("params") or {}
            uri = params.get("uri")
            if uri:
                self._diagnostics[uri] = params.get("diagnostics", [])
                self._diag_event.set()

    def request(self, method: str, params: Any, timeout: float = 25.0) -> Any:
        retry_delays = (0.3, 0.5, 0.7, 1.0, 1.5, 2.0)
        attempt = 0
        while True:
            if not self.is_alive():
                tail = "\n".join(self._stderr_tail[-10:])
                raise RuntimeError(f"LSP server '{self.command[0]}' exited (code {self.proc.returncode}). {tail}")
            with self._pending_lock:
                req_id = self._next_id
                self._next_id += 1
                q: queue.Queue = queue.Queue()
                self._pending[req_id] = q

            self._send_raw({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            try:
                resp = q.get(timeout=timeout)
            except queue.Empty:
                with self._pending_lock:
                    self._pending.pop(req_id, None)
                raise TimeoutError(f"LSP request '{method}' timed out after {timeout}s.")

            if "error" in resp and resp["error"] is not None:
                err = resp["error"]
                code = err.get("code")
                msg = str(err.get("message", ""))
                msg_lower = msg.lower()
                transient = (
                    method != "initialize"
                    and (
                        code in (-32801, -32802, -32007)
                        or "not being analyzed" in msg_lower
                        or "still indexing" in msg_lower
                        or "content modified" in msg_lower
                        or "not yet initialized" in msg_lower
                    )
                )
                if transient and attempt < len(retry_delays):
                    time.sleep(retry_delays[attempt])
                    attempt += 1
                    continue
                raise RuntimeError(f"LSP error ({code}): {msg}")
            return resp.get("result")

    def notify(self, method: str, params: Any) -> None:
        if not self.is_alive():
            return
        self._send_raw({"jsonrpc": "2.0", "method": method, "params": params})

    def _initialize(self) -> None:
        init_params = {
            "processId": os.getpid(),
            "clientInfo": {"name": "code-smell-detector-mcp", "version": "1.0.0"},
            "rootPath": self.workspace_root,
            "rootUri": self.workspace_uri,
            "workspaceFolders": [
                {"uri": self.workspace_uri, "name": Path(self.workspace_root).name}
            ],
            "capabilities": {
                "workspace": {
                    "workspaceFolders": True,
                    "symbol": {
                        "dynamicRegistration": False,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                    },
                    "configuration": True,
                },
                "textDocument": {
                    "synchronization": {"dynamicRegistration": False, "didSave": True},
                    "documentSymbol": {
                        "dynamicRegistration": False,
                        "hierarchicalDocumentSymbolSupport": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                    },
                    "references": {"dynamicRegistration": False},
                    "definition": {"dynamicRegistration": False, "linkSupport": True},
                    "typeDefinition": {"dynamicRegistration": False, "linkSupport": True},
                    "implementation": {"dynamicRegistration": False, "linkSupport": True},
                    "hover": {
                        "dynamicRegistration": False,
                        "contentFormat": ["markdown", "plaintext"],
                    },
                    "callHierarchy": {"dynamicRegistration": False},
                    "typeHierarchy": {"dynamicRegistration": False},
                    "publishDiagnostics": {
                        "relatedInformation": True,
                        "tagSupport": {"valueSet": [1, 2]},
                    },
                },
                "window": {"workDoneProgress": True},
            },
        }
        result = self.request("initialize", init_params, timeout=30.0)
        if isinstance(result, dict):
            self.capabilities = result.get("capabilities") or {}
        self.notify("initialized", {})

    def ensure_document_open(self, file_path: str, language_id: Optional[str] = None) -> str:
        resolved = str(Path(file_path).resolve())
        uri = path_to_uri(resolved)
        try:
            mtime = os.path.getmtime(resolved)
            with open(resolved, "r", encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError as exc:
            raise FileNotFoundError(f"Cannot read file '{resolved}': {exc}")

        if uri in self._open_docs:
            prev_ver, prev_mtime = self._open_docs[uri]
            if prev_mtime == mtime:
                return uri
            new_ver = prev_ver + 1
            self.notify(
                "textDocument/didChange",
                {
                    "textDocument": {"uri": uri, "version": new_ver},
                    "contentChanges": [{"text": text}],
                },
            )
            self._open_docs[uri] = (new_ver, mtime)
            return uri

        self.notify(
            "textDocument/didOpen",
            {
                "textDocument": {
                    "uri": uri,
                    "languageId": language_id or self.language_id,
                    "version": 1,
                    "text": text,
                }
            },
        )
        self._open_docs[uri] = (1, mtime)
        return uri

    def get_diagnostics(self, uri: str, wait_seconds: float = 1.5) -> List[Dict[str, Any]]:
        if uri not in self._diagnostics and wait_seconds > 0:
            deadline = time.time() + wait_seconds
            while uri not in self._diagnostics and time.time() < deadline:
                self._diag_event.clear()
                self._diag_event.wait(timeout=min(0.25, max(0.05, deadline - time.time())))
        return list(self._diagnostics.get(uri, []))

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self.proc.poll() is None:
                self.notify("exit", None)
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
        except Exception:
            pass


class LSPManager:
    """Pools live LSPClient sessions keyed by (workspace_root, language)."""

    def __init__(self, registry: LSPConfigRegistry) -> None:
        self.registry = registry
        self._lock = threading.Lock()
        self._clients: Dict[Tuple[str, str], LSPClient] = {}

    def get_client(
        self,
        file_path: Optional[str] = None,
        workspace_root: Optional[str] = None,
        language: Optional[str] = None,
    ) -> Tuple[LSPClient, str, str]:
        lang = language
        if not lang and file_path:
            lang = self.registry.detect_language_for_file(file_path, workspace_root)
        if not lang:
            raise ValueError(
                "Could not determine programming language. Provide a recognized file path or pass `language` explicitly."
            )

        ws = workspace_root
        if ws:
            ws = str(Path(ws).resolve())
        elif file_path:
            ws = self.registry.detect_workspace_root(file_path, lang)
        else:
            raise ValueError("Provide either `file_path` or `workspace_root`.")

        key = (ws, lang)
        with self._lock:
            client = self._clients.get(key)
            if client is not None and client.is_alive():
                return client, ws, lang
            if client is not None:
                client.shutdown()
                self._clients.pop(key, None)

            cmd, err = self.registry.resolve_server_command(lang, ws)
            if not cmd:
                raise RuntimeError(err)

            client = LSPClient(cmd, ws, lang)
            self._clients[key] = client
            return client, ws, lang

    def active_sessions(self) -> List[Dict[str, Any]]:
        with self._lock:
            out = []
            for (ws, lang), client in self._clients.items():
                out.append(
                    {
                        "workspace_root": ws,
                        "language": lang,
                        "command": client.command,
                        "alive": client.is_alive(),
                    }
                )
            return out

    def shutdown_all(self) -> None:
        with self._lock:
            for client in self._clients.values():
                client.shutdown()
            self._clients.clear()


def normalize_range(rng: Optional[Dict[str, Any]]) -> Dict[str, int]:
    if not rng:
        return {"start_line": 1, "start_col": 1, "end_line": 1, "end_col": 1, "span_lines": 1}
    s = rng.get("start", {})
    e = rng.get("end", {})
    sl = int(s.get("line", 0)) + 1
    sc = int(s.get("character", 0)) + 1
    el = int(e.get("line", sl - 1)) + 1
    ec = int(e.get("character", 0)) + 1
    return {
        "start_line": sl,
        "start_col": sc,
        "end_line": el,
        "end_col": ec,
        "span_lines": max(1, el - sl + 1),
    }


def normalize_locations(result: Any, max_results: int = 100) -> List[Dict[str, Any]]:
    if not result:
        return []
    items = result if isinstance(result, list) else [result]
    normalized: List[Dict[str, Any]] = []
    for item in items[:max_results]:
        if not isinstance(item, dict):
            continue
        if "targetUri" in item:
            uri = item["targetUri"]
            rng = item.get("targetSelectionRange") or item.get("targetRange")
        else:
            uri = item.get("uri", "")
            rng = item.get("range")
        if not uri:
            continue
        fpath = uri_to_path(uri)
        nr = normalize_range(rng)
        normalized.append(
            {
                "file": fpath,
                "line": nr["start_line"],
                "col": nr["start_col"],
                "end_line": nr["end_line"],
                "snippet": get_line_snippet(fpath, nr["start_line"]),
            }
        )
    return normalized


def format_document_symbol_node(node: Dict[str, Any], depth: int = 0) -> Dict[str, Any]:
    kind_id = int(node.get("kind", 0))
    rng = normalize_range(node.get("range"))
    sel = normalize_range(node.get("selectionRange") or node.get("range"))
    children_raw = node.get("children") or []
    children = [format_document_symbol_node(c, depth + 1) for c in children_raw]

    method_count = sum(1 for c in children_raw if int(c.get("kind", 0)) in CALLABLE_SYMBOL_KINDS)
    field_count = sum(1 for c in children_raw if int(c.get("kind", 0)) in FIELD_SYMBOL_KINDS)

    entry: Dict[str, Any] = {
        "name": node.get("name", ""),
        "kind": SYMBOL_KIND_NAMES.get(kind_id, str(kind_id)),
        "detail": node.get("detail", ""),
        "start_line": rng["start_line"],
        "end_line": rng["end_line"],
        "span_lines": rng["span_lines"],
        "selection_line": sel["start_line"],
        "selection_col": sel["start_col"],
    }
    if kind_id in CONTAINER_SYMBOL_KINDS:
        entry["method_count"] = method_count
        entry["field_count"] = field_count
    if children:
        entry["children"] = children
    return entry


def normalize_document_symbols(raw: Any) -> List[Dict[str, Any]]:
    if not raw or not isinstance(raw, list):
        return []
    first = raw[0]
    if isinstance(first, dict) and "range" in first:
        return [format_document_symbol_node(n) for n in raw]
    # Flat SymbolInformation[] fallback
    out: List[Dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        kind_id = int(item.get("kind", 0))
        loc = item.get("location") or {}
        rng = normalize_range(loc.get("range"))
        out.append(
            {
                "name": item.get("name", ""),
                "kind": SYMBOL_KIND_NAMES.get(kind_id, str(kind_id)),
                "container": item.get("containerName", ""),
                "start_line": rng["start_line"],
                "end_line": rng["end_line"],
                "span_lines": rng["span_lines"],
                "selection_line": rng["start_line"],
                "selection_col": rng["start_col"],
            }
        )
    return out


def extract_hover_text(hover_result: Any) -> str:
    if not hover_result or not isinstance(hover_result, dict):
        return ""
    contents = hover_result.get("contents")
    if isinstance(contents, str):
        return contents
    if isinstance(contents, dict):
        return str(contents.get("value", ""))
    if isinstance(contents, list):
        parts = []
        for item in contents:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(str(item.get("value", "")))
        return "\n".join(p for p in parts if p)
    return ""


def iter_source_files(root: Path, extensions: set, max_files: int) -> List[Path]:
    found: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if d not in DEFAULT_IGNORED_DIRS and not d.startswith(".")
        )
        for fname in sorted(filenames):
            if Path(fname).suffix.lower() in extensions:
                found.append(Path(dirpath) / fname)
                if len(found) >= max_files:
                    return found
    return found


class CodeSmellLSPServer:
    """MCP server implementation exposing language-agnostic LSP navigation & metrics tools."""

    def __init__(self) -> None:
        config_path = Path(__file__).resolve().parent / "lsp_servers.json"
        self.registry = LSPConfigRegistry(config_path)
        self.manager = LSPManager(self.registry)

    def tool_definitions(self) -> List[Dict[str, Any]]:
        return [
            {
                "name": "lsp_detect_environment",
                "description": (
                    "Detect programming languages in a workspace, check which LSP servers are installed "
                    "on this machine, and list active LSP sessions."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "workspace_root": {
                            "type": "string",
                            "description": "Absolute path to the workspace or project directory.",
                        }
                    },
                    "required": ["workspace_root"],
                },
            },
            {
                "name": "lsp_document_symbols",
                "description": (
                    "Get the hierarchical LSP symbol outline of a source file (classes, structs, interfaces, "
                    "methods, functions, fields) with 1-based line ranges, span_lines, and member counts. "
                    "Use for structural inspection (Large Class, Long Method, Data Class, Lazy Class)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "file_path": {"type": "string", "description": "Absolute path to the source file."},
                        "workspace_root": {"type": "string", "description": "Optional explicit workspace root."},
                    },
                    "required": ["file_path"],
                },
            },
            {
                "name": "lsp_workspace_symbols",
                "description": (
                    "Search for symbols across the entire workspace via LSP workspace/symbol. "
                    "Useful for finding duplicate concepts, Alternative Classes with Different Interfaces, "
                    "Parallel Inheritance Hierarchies, or locating definitions quickly."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "workspace_root": {"type": "string", "description": "Absolute path to the workspace root."},
                        "query": {"type": "string", "description": "Symbol search query string."},
                        "language": {
                            "type": "string",
                            "description": "Language ID (e.g., dart, python, typescript, rust, go, cpp). Optional if file_path is given.",
                        },
                        "file_path": {
                            "type": "string",
                            "description": "Optional sample file path in the workspace to auto-detect the language.",
                        },
                        "max_results": {"type": "integer", "description": "Maximum results to return (default 50)."},
                    },
                    "required": ["workspace_root", "query"],
                },
            },
            {
                "name": "lsp_references",
                "description": (
                    "Find all semantic references to the symbol at a 1-based line/column (or symbol_name on that line). "
                    "Returns grouped counts (total, in-file, cross-file) and locations. Essential for detecting "
                    "Dead Code, Speculative Generality, Shotgun Surgery, Feature Envy, and Inappropriate Intimacy."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "file_path": {"type": "string", "description": "Absolute path to the source file."},
                        "line": {"type": "integer", "description": "1-based line number."},
                        "character": {"type": "integer", "description": "1-based column number (optional if symbol_name is given)."},
                        "symbol_name": {"type": "string", "description": "Optional exact symbol name on `line` to auto-locate its column."},
                        "include_declaration": {"type": "boolean", "description": "Include the declaration itself (default false)."},
                        "max_results": {"type": "integer", "description": "Max reference locations to return (default 80)."},
                        "workspace_root": {"type": "string", "description": "Optional explicit workspace root."},
                    },
                    "required": ["file_path", "line"],
                },
            },
            {
                "name": "lsp_definition",
                "description": (
                    "Navigate from a symbol usage to its definition, type definition, or concrete implementations "
                    "via LSP. Essential for tracing Message Chains, Middle Man, Refused Bequest, and abstractions."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "file_path": {"type": "string", "description": "Absolute path to the source file."},
                        "line": {"type": "integer", "description": "1-based line number."},
                        "character": {"type": "integer", "description": "1-based column number (optional if symbol_name is given)."},
                        "symbol_name": {"type": "string", "description": "Optional symbol name on `line` to auto-locate column."},
                        "kind": {
                            "type": "string",
                            "enum": ["definition", "type_definition", "implementation"],
                            "description": "Navigation kind (default: definition).",
                        },
                        "workspace_root": {"type": "string", "description": "Optional explicit workspace root."},
                    },
                    "required": ["file_path", "line"],
                },
            },
            {
                "name": "lsp_hover",
                "description": (
                    "Get inferred type signature and documentation for the symbol at a 1-based line/column "
                    "(or symbol_name on that line). Useful for spotting Primitive Obsession, Long Parameter List, "
                    "Data Clumps, and chained return types."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "file_path": {"type": "string", "description": "Absolute path to the source file."},
                        "line": {"type": "integer", "description": "1-based line number."},
                        "character": {"type": "integer", "description": "1-based column number (optional if symbol_name is given)."},
                        "symbol_name": {"type": "string", "description": "Optional symbol name on `line` to auto-locate column."},
                        "workspace_root": {"type": "string", "description": "Optional explicit workspace root."},
                    },
                    "required": ["file_path", "line"],
                },
            },
            {
                "name": "lsp_call_hierarchy",
                "description": (
                    "Query LSP incoming callers and/or outgoing callees for a function or method. "
                    "Ideal for confirming Feature Envy, Middle Man, Shotgun Surgery, Divergent Change, and Dead Code."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "file_path": {"type": "string", "description": "Absolute path to the source file."},
                        "line": {"type": "integer", "description": "1-based line number of the callable."},
                        "character": {"type": "integer", "description": "1-based column number (optional if symbol_name is given)."},
                        "symbol_name": {"type": "string", "description": "Optional function/method name on `line`."},
                        "direction": {
                            "type": "string",
                            "enum": ["both", "incoming", "outgoing"],
                            "description": "Which call graph direction to inspect (default: both).",
                        },
                        "workspace_root": {"type": "string", "description": "Optional explicit workspace root."},
                    },
                    "required": ["file_path", "line"],
                },
            },
            {
                "name": "lsp_type_hierarchy",
                "description": (
                    "Query LSP supertypes and/or subtypes for a class, interface, trait, or struct. "
                    "Ideal for detecting Refused Bequest, Parallel Inheritance Hierarchies, Lazy Class, and Speculative Generality."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "file_path": {"type": "string", "description": "Absolute path to the source file."},
                        "line": {"type": "integer", "description": "1-based line number of the type."},
                        "character": {"type": "integer", "description": "1-based column number (optional if symbol_name is given)."},
                        "symbol_name": {"type": "string", "description": "Optional type name on `line`."},
                        "direction": {
                            "type": "string",
                            "enum": ["both", "supertypes", "subtypes"],
                            "description": "Which hierarchy direction to inspect (default: both).",
                        },
                        "workspace_root": {"type": "string", "description": "Optional explicit workspace root."},
                    },
                    "required": ["file_path", "line"],
                },
            },
            {
                "name": "lsp_diagnostics",
                "description": (
                    "Retrieve LSP diagnostics (warnings, errors, unnecessary/unused/deprecated tags) for a file. "
                    "Directly surfaces Dead Code, unused parameters/fields, and deprecated API calls."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "file_path": {"type": "string", "description": "Absolute path to the source file."},
                        "wait_seconds": {
                            "type": "number",
                            "description": "Seconds to wait for initial diagnostics if not yet published (default 2.0).",
                        },
                        "workspace_root": {"type": "string", "description": "Optional explicit workspace root."},
                    },
                    "required": ["file_path"],
                },
            },
            {
                "name": "lsp_file_metrics_scan",
                "description": (
                    "Batch-scan a directory or workspace via LSP documentSymbol to rank structural hotspots: "
                    "largest classes/types, longest functions/methods, candidate Data Classes (fields >> methods), "
                    "and candidate Lazy Classes (tiny single-member types). Use to triage a codebase fast."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "workspace_root": {"type": "string", "description": "Absolute path to the workspace root."},
                        "directory": {
                            "type": "string",
                            "description": "Optional subdirectory to scan (defaults to workspace_root).",
                        },
                        "language": {
                            "type": "string",
                            "description": "Optional language filter (auto-detects all supported languages if omitted).",
                        },
                        "max_files": {"type": "integer", "description": "Max source files to scan per language (default 60)."},
                        "top_n": {"type": "integer", "description": "Number of top hotspots per category (default 15)."},
                    },
                    "required": ["workspace_root"],
                },
            },
        ]

    def call_tool(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        handlers = {
            "lsp_detect_environment": self._tool_detect_environment,
            "lsp_document_symbols": self._tool_document_symbols,
            "lsp_workspace_symbols": self._tool_workspace_symbols,
            "lsp_references": self._tool_references,
            "lsp_definition": self._tool_definition,
            "lsp_hover": self._tool_hover,
            "lsp_call_hierarchy": self._tool_call_hierarchy,
            "lsp_type_hierarchy": self._tool_type_hierarchy,
            "lsp_diagnostics": self._tool_diagnostics,
            "lsp_file_metrics_scan": self._tool_file_metrics_scan,
        }
        handler = handlers.get(name)
        if not handler:
            raise ValueError(f"Unknown tool: {name}")
        return handler(args or {})

    def _tool_detect_environment(self, args: Dict[str, Any]) -> Dict[str, Any]:
        ws = str(Path(args["workspace_root"]).resolve())
        if not os.path.isdir(ws):
            raise FileNotFoundError(f"Directory not found: {ws}")

        langs = self.registry.get_languages(ws)
        ext_to_lang: Dict[str, str] = {}
        for lang, spec in langs.items():
            for ext in spec.get("extensions", []):
                ext_to_lang[ext.lower()] = lang

        counts: Dict[str, int] = {}
        scanned = 0
        for dirpath, dirnames, filenames in os.walk(ws):
            dirnames[:] = [d for d in dirnames if d not in DEFAULT_IGNORED_DIRS and not d.startswith(".")]
            for fname in filenames:
                ext = Path(fname).suffix.lower()
                if ext in ext_to_lang:
                    lang = ext_to_lang[ext]
                    counts[lang] = counts.get(lang, 0) + 1
                scanned += 1
                if scanned >= 15000:
                    break
            if scanned >= 15000:
                break

        detected = []
        for lang, file_count in sorted(counts.items(), key=lambda kv: -kv[1]):
            cmd, err = self.registry.resolve_server_command(lang, ws)
            detected.append(
                {
                    "language": lang,
                    "file_count": file_count,
                    "lsp_available": cmd is not None,
                    "server_command": cmd,
                    "note": err if not cmd else "Ready",
                }
            )

        return {
            "workspace_root": ws,
            "detected_languages": detected,
            "active_sessions": self.manager.active_sessions(),
        }

    def _tool_document_symbols(self, args: Dict[str, Any]) -> Dict[str, Any]:
        file_path = str(Path(args["file_path"]).resolve())
        client, ws, lang = self.manager.get_client(file_path=file_path, workspace_root=args.get("workspace_root"))
        uri = client.ensure_document_open(file_path, lang)
        raw = client.request("textDocument/documentSymbol", {"textDocument": {"uri": uri}})
        symbols = normalize_document_symbols(raw)
        total_lines = len(read_file_lines(file_path))
        return {
            "file": file_path,
            "language": lang,
            "workspace_root": ws,
            "total_lines": total_lines,
            "symbols": symbols,
        }

    def _tool_workspace_symbols(self, args: Dict[str, Any]) -> Dict[str, Any]:
        ws = str(Path(args["workspace_root"]).resolve())
        query = str(args["query"])
        max_results = int(args.get("max_results", 50))
        language = args.get("language")
        file_path = args.get("file_path")

        if not language and not file_path:
            env = self._tool_detect_environment({"workspace_root": ws})
            avail = [d["language"] for d in env["detected_languages"] if d["lsp_available"]]
            if not avail:
                raise RuntimeError("No available LSP server detected in workspace. Run lsp_detect_environment for details.")
            language = avail[0]

        client, resolved_ws, lang = self.manager.get_client(
            file_path=file_path, workspace_root=ws, language=language
        )
        raw = client.request("workspace/symbol", {"query": query}) or []
        results = []
        for item in raw[:max_results]:
            if not isinstance(item, dict):
                continue
            loc = item.get("location") or {}
            uri = loc.get("uri", "")
            fpath = uri_to_path(uri) if uri else ""
            nr = normalize_range(loc.get("range"))
            kind_id = int(item.get("kind", 0))
            results.append(
                {
                    "name": item.get("name", ""),
                    "kind": SYMBOL_KIND_NAMES.get(kind_id, str(kind_id)),
                    "container": item.get("containerName", ""),
                    "file": fpath,
                    "line": nr["start_line"],
                    "col": nr["start_col"],
                }
            )
        return {
            "workspace_root": resolved_ws,
            "language": lang,
            "query": query,
            "total_returned": len(results),
            "symbols": results,
        }

    def _tool_references(self, args: Dict[str, Any]) -> Dict[str, Any]:
        file_path = str(Path(args["file_path"]).resolve())
        line_1 = int(args["line"])
        char_1 = args.get("character")
        symbol_name = args.get("symbol_name")
        include_decl = bool(args.get("include_declaration", False))
        max_results = int(args.get("max_results", 80))

        client, ws, lang = self.manager.get_client(file_path=file_path, workspace_root=args.get("workspace_root"))
        uri = client.ensure_document_open(file_path, lang)
        line_0, char_0 = resolve_position_0based(file_path, line_1, char_1, symbol_name)

        raw = client.request(
            "textDocument/references",
            {
                "textDocument": {"uri": uri},
                "position": {"line": line_0, "character": char_0},
                "context": {"includeDeclaration": include_decl},
            },
        )
        all_locs = normalize_locations(raw, max_results=500)
        in_file = [loc for loc in all_locs if loc["file"] == file_path]
        cross_file = [loc for loc in all_locs if loc["file"] != file_path]
        distinct_files = sorted({loc["file"] for loc in all_locs})

        return {
            "file": file_path,
            "position": {"line": line_0 + 1, "col": char_0 + 1},
            "language": lang,
            "total_references": len(all_locs),
            "in_file_references": len(in_file),
            "cross_file_references": len(cross_file),
            "distinct_file_count": len(distinct_files),
            "references": all_locs[:max_results],
            "truncated": len(all_locs) > max_results,
        }

    def _tool_definition(self, args: Dict[str, Any]) -> Dict[str, Any]:
        file_path = str(Path(args["file_path"]).resolve())
        line_1 = int(args["line"])
        char_1 = args.get("character")
        symbol_name = args.get("symbol_name")
        kind = args.get("kind", "definition")

        method_map = {
            "definition": "textDocument/definition",
            "type_definition": "textDocument/typeDefinition",
            "implementation": "textDocument/implementation",
        }
        method = method_map.get(kind, "textDocument/definition")

        client, ws, lang = self.manager.get_client(file_path=file_path, workspace_root=args.get("workspace_root"))
        uri = client.ensure_document_open(file_path, lang)
        line_0, char_0 = resolve_position_0based(file_path, line_1, char_1, symbol_name)

        raw = client.request(
            method,
            {
                "textDocument": {"uri": uri},
                "position": {"line": line_0, "character": char_0},
            },
        )
        locs = normalize_locations(raw, max_results=50)
        return {
            "file": file_path,
            "position": {"line": line_0 + 1, "col": char_0 + 1},
            "kind": kind,
            "language": lang,
            "targets": locs,
        }

    def _tool_hover(self, args: Dict[str, Any]) -> Dict[str, Any]:
        file_path = str(Path(args["file_path"]).resolve())
        line_1 = int(args["line"])
        char_1 = args.get("character")
        symbol_name = args.get("symbol_name")

        client, ws, lang = self.manager.get_client(file_path=file_path, workspace_root=args.get("workspace_root"))
        uri = client.ensure_document_open(file_path, lang)
        line_0, char_0 = resolve_position_0based(file_path, line_1, char_1, symbol_name)

        raw = client.request(
            "textDocument/hover",
            {
                "textDocument": {"uri": uri},
                "position": {"line": line_0, "character": char_0},
            },
        )
        return {
            "file": file_path,
            "position": {"line": line_0 + 1, "col": char_0 + 1},
            "language": lang,
            "hover": extract_hover_text(raw),
        }

    def _tool_call_hierarchy(self, args: Dict[str, Any]) -> Dict[str, Any]:
        file_path = str(Path(args["file_path"]).resolve())
        line_1 = int(args["line"])
        char_1 = args.get("character")
        symbol_name = args.get("symbol_name")
        direction = args.get("direction", "both")

        client, ws, lang = self.manager.get_client(file_path=file_path, workspace_root=args.get("workspace_root"))
        uri = client.ensure_document_open(file_path, lang)
        line_0, char_0 = resolve_position_0based(file_path, line_1, char_1, symbol_name)

        items = client.request(
            "textDocument/prepareCallHierarchy",
            {
                "textDocument": {"uri": uri},
                "position": {"line": line_0, "character": char_0},
            },
        )
        if not items:
            return {
                "file": file_path,
                "position": {"line": line_0 + 1, "col": char_0 + 1},
                "language": lang,
                "item": None,
                "incoming": [],
                "outgoing": [],
                "note": "No call hierarchy item found at this position (or server does not support callHierarchy for this symbol).",
            }

        target = items[0]
        target_summary = self._summarize_hierarchy_item(target)
        incoming_out: List[Dict[str, Any]] = []
        outgoing_out: List[Dict[str, Any]] = []

        if direction in ("both", "incoming"):
            inc = client.request("callHierarchy/incomingCalls", {"item": target}) or []
            for entry in inc[:60]:
                caller = self._summarize_hierarchy_item(entry.get("from", {}))
                caller["call_lines"] = [
                    int(r.get("start", {}).get("line", 0)) + 1 for r in (entry.get("fromRanges") or [])
                ]
                incoming_out.append(caller)

        if direction in ("both", "outgoing"):
            outg = client.request("callHierarchy/outgoingCalls", {"item": target}) or []
            for entry in outg[:60]:
                callee = self._summarize_hierarchy_item(entry.get("to", {}))
                callee["call_lines"] = [
                    int(r.get("start", {}).get("line", 0)) + 1 for r in (entry.get("fromRanges") or [])
                ]
                outgoing_out.append(callee)

        return {
            "language": lang,
            "item": target_summary,
            "incoming_count": len(incoming_out),
            "outgoing_count": len(outgoing_out),
            "incoming": incoming_out,
            "outgoing": outgoing_out,
        }

    def _tool_type_hierarchy(self, args: Dict[str, Any]) -> Dict[str, Any]:
        file_path = str(Path(args["file_path"]).resolve())
        line_1 = int(args["line"])
        char_1 = args.get("character")
        symbol_name = args.get("symbol_name")
        direction = args.get("direction", "both")

        client, ws, lang = self.manager.get_client(file_path=file_path, workspace_root=args.get("workspace_root"))
        uri = client.ensure_document_open(file_path, lang)
        line_0, char_0 = resolve_position_0based(file_path, line_1, char_1, symbol_name)

        items = client.request(
            "textDocument/prepareTypeHierarchy",
            {
                "textDocument": {"uri": uri},
                "position": {"line": line_0, "character": char_0},
            },
        )
        if not items:
            return {
                "file": file_path,
                "position": {"line": line_0 + 1, "col": char_0 + 1},
                "language": lang,
                "item": None,
                "supertypes": [],
                "subtypes": [],
                "note": "No type hierarchy item found at this position (or server does not support typeHierarchy).",
            }

        target = items[0]
        supertypes: List[Dict[str, Any]] = []
        subtypes: List[Dict[str, Any]] = []

        if direction in ("both", "supertypes"):
            raw_sup = client.request("typeHierarchy/supertypes", {"item": target}) or []
            supertypes = [self._summarize_hierarchy_item(i) for i in raw_sup[:50]]

        if direction in ("both", "subtypes"):
            raw_sub = client.request("typeHierarchy/subtypes", {"item": target}) or []
            subtypes = [self._summarize_hierarchy_item(i) for i in raw_sub[:50]]

        return {
            "language": lang,
            "item": self._summarize_hierarchy_item(target),
            "supertypes": supertypes,
            "subtypes": subtypes,
        }

    @staticmethod
    def _summarize_hierarchy_item(item: Dict[str, Any]) -> Dict[str, Any]:
        uri = item.get("uri", "")
        nr = normalize_range(item.get("selectionRange") or item.get("range"))
        kind_id = int(item.get("kind", 0))
        return {
            "name": item.get("name", ""),
            "kind": SYMBOL_KIND_NAMES.get(kind_id, str(kind_id)),
            "detail": item.get("detail", ""),
            "file": uri_to_path(uri) if uri else "",
            "line": nr["start_line"],
            "col": nr["start_col"],
        }

    def _tool_diagnostics(self, args: Dict[str, Any]) -> Dict[str, Any]:
        file_path = str(Path(args["file_path"]).resolve())
        wait_seconds = float(args.get("wait_seconds", 2.0))

        client, ws, lang = self.manager.get_client(file_path=file_path, workspace_root=args.get("workspace_root"))
        uri = client.ensure_document_open(file_path, lang)

        # Try pull diagnostics first if server advertises diagnosticProvider
        raw_diags: Optional[List[Dict[str, Any]]] = None
        if client.capabilities.get("diagnosticProvider"):
            try:
                res = client.request("textDocument/diagnostic", {"textDocument": {"uri": uri}}, timeout=10.0)
                if isinstance(res, dict) and isinstance(res.get("items"), list):
                    raw_diags = res["items"]
            except Exception:
                raw_diags = None

        if raw_diags is None:
            raw_diags = client.get_diagnostics(uri, wait_seconds=wait_seconds)

        formatted = []
        for d in raw_diags:
            nr = normalize_range(d.get("range"))
            sev = DIAGNOSTIC_SEVERITY_NAMES.get(int(d.get("severity", 0)), "Unknown")
            tags = [DIAGNOSTIC_TAG_NAMES.get(int(t), str(t)) for t in (d.get("tags") or [])]
            formatted.append(
                {
                    "severity": sev,
                    "line": nr["start_line"],
                    "col": nr["start_col"],
                    "end_line": nr["end_line"],
                    "code": d.get("code"),
                    "source": d.get("source", ""),
                    "tags": tags,
                    "message": d.get("message", ""),
                }
            )

        return {
            "file": file_path,
            "language": lang,
            "diagnostic_count": len(formatted),
            "diagnostics": formatted,
        }

    def _tool_file_metrics_scan(self, args: Dict[str, Any]) -> Dict[str, Any]:
        ws = str(Path(args["workspace_root"]).resolve())
        scan_dir = Path(args.get("directory") or ws).resolve()
        if not scan_dir.is_dir():
            raise FileNotFoundError(f"Directory not found: {scan_dir}")

        lang_filter = args.get("language")
        max_files = int(args.get("max_files", 60))
        top_n = int(args.get("top_n", 15))

        langs = self.registry.get_languages(ws)
        target_langs = [lang_filter] if lang_filter else list(langs.keys())

        large_containers: List[Dict[str, Any]] = []
        long_callables: List[Dict[str, Any]] = []
        data_class_candidates: List[Dict[str, Any]] = []
        lazy_class_candidates: List[Dict[str, Any]] = []
        scanned_languages: Dict[str, Any] = {}

        def walk_symbols(fpath: str, lang: str, nodes: List[Dict[str, Any]], container_name: str = "") -> None:
            for node in nodes:
                kind = node.get("kind", "")
                name = node.get("name", "")
                span = int(node.get("span_lines", 1))
                qual = f"{container_name}.{name}" if container_name else name

                if kind in ("Class", "Struct", "Interface", "Enum"):
                    mc = int(node.get("method_count", 0))
                    fc = int(node.get("field_count", 0))
                    entry = {
                        "name": qual,
                        "kind": kind,
                        "file": fpath,
                        "language": lang,
                        "start_line": node["start_line"],
                        "end_line": node["end_line"],
                        "span_lines": span,
                        "method_count": mc,
                        "field_count": fc,
                    }
                    large_containers.append(entry)
                    if fc >= 3 and mc <= 1:
                        data_class_candidates.append(entry)
                    if span <= 25 and (mc + fc) <= 2 and kind == "Class":
                        lazy_class_candidates.append(entry)

                if kind in ("Method", "Function", "Constructor"):
                    long_callables.append(
                        {
                            "name": qual,
                            "kind": kind,
                            "file": fpath,
                            "language": lang,
                            "start_line": node["start_line"],
                            "end_line": node["end_line"],
                            "span_lines": span,
                        }
                    )

                children = node.get("children") or []
                if children:
                    walk_symbols(fpath, lang, children, qual if kind in ("Class", "Struct", "Interface", "Enum") else container_name)

        for lang in target_langs:
            spec = langs.get(lang)
            if not spec:
                continue
            exts = {e.lower() for e in spec.get("extensions", [])}
            files = iter_source_files(scan_dir, exts, max_files=max_files)
            if not files:
                continue

            cmd, err = self.registry.resolve_server_command(lang, ws)
            if not cmd:
                scanned_languages[lang] = {"files_found": len(files), "scanned": 0, "skipped_reason": err}
                continue

            client, _, _ = self.manager.get_client(workspace_root=ws, language=lang)
            ok = 0
            errors = 0
            for f in files:
                try:
                    uri = client.ensure_document_open(str(f), lang)
                    raw = client.request("textDocument/documentSymbol", {"textDocument": {"uri": uri}}, timeout=15.0)
                    syms = normalize_document_symbols(raw)
                    walk_symbols(str(f), lang, syms)
                    ok += 1
                except Exception:
                    errors += 1
            scanned_languages[lang] = {"files_found": len(files), "scanned": ok, "errors": errors}

        large_containers.sort(key=lambda x: (-x["span_lines"], -(x["method_count"] + x["field_count"])))
        long_callables.sort(key=lambda x: -x["span_lines"])
        data_class_candidates.sort(key=lambda x: (-x["field_count"], x["method_count"]))
        lazy_class_candidates.sort(key=lambda x: (x["span_lines"], x["method_count"] + x["field_count"]))

        return {
            "workspace_root": ws,
            "scan_directory": str(scan_dir),
            "languages": scanned_languages,
            "largest_types": large_containers[:top_n],
            "longest_callables": long_callables[:top_n],
            "data_class_candidates": data_class_candidates[:top_n],
            "lazy_class_candidates": lazy_class_candidates[:top_n],
        }


def run_mcp_stdio(server: CodeSmellLSPServer) -> None:
    """Serve MCP JSON-RPC 2.0 over stdin/stdout (supports newline-delimited JSON)."""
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
                                "name": "code-smell-detector-lsp",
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
                                "content": [
                                    {
                                        "type": "text",
                                        "text": json.dumps(data, indent=2),
                                    }
                                ],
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
                                "content": [
                                    {
                                        "type": "text",
                                        "text": json.dumps({"error": str(exc)}, indent=2),
                                    }
                                ],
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
        server.manager.shutdown_all()


if __name__ == "__main__":
    run_mcp_stdio(CodeSmellLSPServer())
