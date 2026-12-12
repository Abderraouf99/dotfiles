"""Minimal, zero-dependency RFC 6455 WebSocket client (Python 3.9+ stdlib only).

Used to speak JSON-RPC directly with Chrome DevTools Protocol (CDP),
Firefox WebDriver BiDi, and the Dart/Flutter VM Service.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import ssl
import struct
import threading
import urllib.parse
from typing import Any, Dict, List, Optional


class WebSocketError(RuntimeError):
    pass


class SimpleWebSocket:
    """Thread-safe RFC 6455 text-frame WebSocket client over stdlib sockets."""

    def __init__(self, url: str, timeout: float = 15.0) -> None:
        self.url = url
        self.timeout = timeout
        self._send_lock = threading.Lock()
        self._recv_lock = threading.Lock()
        self._closed = False

        parsed = urllib.parse.urlparse(url)
        scheme = parsed.scheme.lower()
        if scheme not in ("ws", "wss"):
            raise WebSocketError(f"Unsupported WebSocket scheme: {scheme}")

        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if scheme == "wss" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query

        raw_sock = socket.create_connection((host, port), timeout=timeout)
        if scheme == "wss":
            ctx = ssl.create_default_context()
            self._sock: socket.socket = ctx.wrap_socket(raw_sock, server_hostname=host)
        else:
            self._sock = raw_sock
        self._sock.settimeout(timeout)

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_header = f"{host}:{port}" if parsed.port else host
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"\r\n"
        )
        self._sock.sendall(handshake.encode("ascii"))

        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise WebSocketError("Connection closed during WebSocket handshake.")
            buf += chunk

        header_part, leftover = buf.split(b"\r\n\r\n", 1)
        self._buf = bytearray(leftover)

        lines = header_part.decode("iso-8859-1", errors="replace").split("\r\n")
        if not lines or "101" not in lines[0]:
            raise WebSocketError(f"WebSocket handshake failed: {lines[0] if lines else 'empty response'}")

        expected_accept = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        headers: Dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        if headers.get("sec-websocket-accept") != expected_accept:
            raise WebSocketError("Invalid Sec-WebSocket-Accept header in handshake.")

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise WebSocketError("WebSocket closed unexpectedly.")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._closed:
            raise WebSocketError("WebSocket is closed.")
        mask_key = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | opcode])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        with self._send_lock:
            self._sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def send_json(self, obj: Dict[str, Any]) -> None:
        self.send_text(json.dumps(obj, separators=(",", ":")))

    def recv_text(self, timeout: Optional[float] = None) -> str:
        with self._recv_lock:
            if timeout is not None:
                self._sock.settimeout(timeout)
            else:
                self._sock.settimeout(self.timeout)

            fragments: List[bytes] = []
            while True:
                b1, b2 = self._read_exact(2)
                fin = (b1 & 0x80) != 0
                opcode = b1 & 0x0F
                masked = (b2 & 0x80) != 0
                length = b2 & 0x7F
                if length == 126:
                    length = struct.unpack("!H", self._read_exact(2))[0]
                elif length == 127:
                    length = struct.unpack("!Q", self._read_exact(8))[0]
                mask_key = self._read_exact(4) if masked else b""
                payload = self._read_exact(length) if length else b""
                if masked:
                    payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))

                if opcode == 0x8:  # close
                    self.close()
                    raise WebSocketError("WebSocket closed by remote peer.")
                if opcode == 0x9:  # ping
                    self._send_frame(0xA, payload)
                    continue
                if opcode == 0xA:  # pong
                    continue

                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._sock.close()
        except Exception:
            pass


class JsonRpcWebSocketClient:
    """Request/response JSON-RPC multiplexer over SimpleWebSocket (for CDP, BiDi, VM Service)."""

    def __init__(self, url: str, timeout: float = 20.0) -> None:
        self.ws = SimpleWebSocket(url, timeout=timeout)
        self._next_id = 1
        self._lock = threading.Lock()
        self.events: List[Dict[str, Any]] = []

    def call(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 20.0) -> Any:
        with self._lock:
            req_id = self._next_id
            self._next_id += 1
            payload: Dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
            if params is not None:
                payload["params"] = params
            self.ws.send_json(payload)

            while True:
                raw = self.ws.recv_text(timeout=timeout)
                msg = json.loads(raw)
                if msg.get("id") == req_id:
                    if "error" in msg and msg["error"] is not None:
                        err = msg["error"]
                        if isinstance(err, dict):
                            err_msg = err.get("message") or json.dumps(err)
                            data = err.get("data")
                            if data:
                                err_msg = f"{err_msg} ({str(data)[:240]})"
                            raise WebSocketError(f"RPC '{method}' failed: {err_msg}")
                        raise WebSocketError(f"RPC '{method}' failed: {err}")
                    return msg.get("result")
                # Buffer asynchronous events (e.g., Flutter runtime errors, console events)
                self.events.append(msg)
                if len(self.events) > 200:
                    self.events.pop(0)

    def drain_events(self) -> List[Dict[str, Any]]:
        out = list(self.events)
        self.events.clear()
        return out

    def close(self) -> None:
        self.ws.close()
