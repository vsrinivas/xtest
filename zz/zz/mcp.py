"""MCP client hub supporting stdio and streamable-http (httpx) servers."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from typing import Any

import httpx

MCP_PROTOCOL_VERSION = "2025-06-18"


class MCPStdio:
    def __init__(self, name: str, spec: dict, debug: bool = False):
        self.name = name
        self.debug = debug
        env = dict(os.environ)
        env.update(spec.get("env") or {})
        self.p = subprocess.Popen(
            [spec["command"], *spec.get("args", [])],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if debug else subprocess.DEVNULL,
            env=env,
            cwd=spec.get("cwd"),
            text=True,
            bufsize=1,
        )
        self._id = 0
        self._pending: dict[int, dict] = {}
        self._cv = threading.Condition()
        self._write_lock = threading.Lock()
        self._closed = False
        threading.Thread(target=self._reader, daemon=True).start()
        if debug and self.p.stderr is not None:
            threading.Thread(target=self._err_reader, daemon=True).start()

    def _err_reader(self) -> None:
        assert self.p.stderr is not None
        for line in self.p.stderr:
            print(f"[zz:mcp:{self.name}] {line.rstrip()}", file=sys.stderr)

    def _reader(self) -> None:
        assert self.p.stdout is not None
        for line in self.p.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if "method" in msg and "id" in msg:
                result = {"roots": []} if msg["method"] == "roots/list" else None
                reply: dict[str, Any] = {"jsonrpc": "2.0", "id": msg["id"]}
                if result is not None:
                    reply["result"] = result
                else:
                    reply["error"] = {"code": -32601, "message": "not supported"}
                self._send(reply)
            elif "id" in msg:
                with self._cv:
                    self._pending[msg["id"]] = msg
                    self._cv.notify_all()
        with self._cv:
            self._closed = True
            self._cv.notify_all()

    def _send(self, obj: dict) -> None:
        assert self.p.stdin is not None
        with self._write_lock:
            self.p.stdin.write(json.dumps(obj) + "\n")
            self.p.stdin.flush()

    def request(self, method: str, params: dict | None = None, timeout: float = 120.0) -> dict:
        with self._cv:
            self._id += 1
            rid = self._id
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        end = time.time() + timeout
        with self._cv:
            while rid not in self._pending:
                if self._closed:
                    raise RuntimeError(f"MCP {self.name} closed while waiting for {method}")
                left = end - time.time()
                if left <= 0:
                    raise TimeoutError(f"MCP {self.name} {method} timed out")
                self._cv.wait(left)
            msg = self._pending.pop(rid)
        if "error" in msg:
            raise RuntimeError(f"MCP error: {msg['error']}")
        return msg.get("result") or {}

    def notify(self, method: str, params: dict | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def close(self) -> None:
        for stream in (self.p.stdin, self.p.stdout, self.p.stderr):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
        try:
            self.p.terminate()
            self.p.wait(timeout=2.0)
        except Exception:
            try:
                self.p.kill()
                self.p.wait(timeout=1.0)
            except Exception:
                pass


class MCPHttp:
    """Streamable-HTTP MCP client using httpx."""

    def __init__(self, name: str, spec: dict, debug: bool = False):
        self.name = name
        self.debug = debug
        self.url = spec["url"]
        self.extra_headers = dict(spec.get("headers") or {})
        self.session_id: str | None = None
        self._id = 0
        self._lock = threading.Lock()
        self._client = httpx.Client(timeout=httpx.Timeout(connect=10.0, read=300.0, write=30.0, pool=10.0))

    def _headers(self) -> dict[str, str]:
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **self.extra_headers,
        }
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        return h

    def _parse_response(self, resp: httpx.Response, rid: int) -> dict:
        sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
        if sid:
            self.session_id = sid
        ctype = resp.headers.get("Content-Type") or ""
        if "text/event-stream" in ctype:
            last_msg: dict | None = None
            for raw in resp.iter_lines():
                line = raw.strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if not payload or payload == "[DONE]":
                    continue
                msg = json.loads(payload)
                if isinstance(msg, dict) and msg.get("id") == rid:
                    last_msg = msg
                    break
                if isinstance(msg, dict) and "result" in msg or "error" in msg:
                    last_msg = msg
            if last_msg is None:
                raise RuntimeError(f"MCP {self.name} SSE stream ended with no JSON-RPC response")
            msg = last_msg
        else:
            body = resp.read().decode(errors="replace")
            if not body.strip():
                return {}
            msg = json.loads(body)
        if "error" in msg:
            raise RuntimeError(f"MCP error: {msg['error']}")
        return msg.get("result") or {}

    def request(self, method: str, params: dict | None = None, timeout: float = 120.0) -> dict:
        with self._lock:
            self._id += 1
            rid = self._id
        payload = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}
        if self.debug:
            print(f"[zz:mcp:{self.name}] -> {method}", file=sys.stderr)
        with self._client.stream("POST", self.url, headers=self._headers(), json=payload, timeout=timeout) as resp:
            if resp.status_code >= 400:
                detail = resp.read().decode(errors="replace")[:500]
                raise RuntimeError(f"MCP {self.name} HTTP {resp.status_code}: {detail}")
            return self._parse_response(resp, rid)

    def notify(self, method: str, params: dict | None = None) -> None:
        payload = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        try:
            r = self._client.post(self.url, headers=self._headers(), json=payload, timeout=15.0)
            sid = r.headers.get("Mcp-Session-Id") or r.headers.get("mcp-session-id")
            if sid:
                self.session_id = sid
        except Exception as e:
            if self.debug:
                print(f"[zz:mcp:{self.name}] notify {method} failed: {e}", file=sys.stderr)

    def close(self) -> None:
        if self.session_id:
            try:
                self._client.delete(self.url, headers=self._headers(), timeout=5.0)
            except Exception:
                pass
        self._client.close()


class MCPHub:
    def __init__(
        self,
        servers: dict,
        enabled: list[str] | None = None,
        strict: bool = False,
        debug: bool = False,
    ):
        self.servers = dict(servers or {})
        self.debug = debug
        self.clients: dict[str, MCPStdio | MCPHttp] = {}
        self.tools: dict[str, tuple[MCPStdio | MCPHttp, str, dict]] = {}  # oai_name -> (client, tool_name, server_spec)
        self.specs: list[dict] = []
        self.errors: dict[str, str] = {}
        self.enabled_names: list[str] = (
            list(enabled)
            if enabled is not None
            else [k for k, v in self.servers.items() if isinstance(v, dict) and not v.get("disabled")]
        )
        for name in self.enabled_names:
            self.connect(name, strict=strict)

    def connect(self, name: str, strict: bool = False) -> bool:
        if name not in self.servers:
            msg = f"MCP server {name!r} not in config"
            self.errors[name] = msg
            if strict:
                raise RuntimeError(msg)
            print(f"[zz] warning: {msg}", file=sys.stderr)
            return False

        self.disconnect(name)
        spec = self.servers[name]
        try:
            client: MCPStdio | MCPHttp = (
                MCPHttp(name, spec, debug=self.debug)
                if spec.get("url")
                else MCPStdio(name, spec, debug=self.debug)
            )
            client.request(
                "initialize",
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "zz", "version": "0.1.0"},
                },
                timeout=20.0,
            )
            client.notify("notifications/initialized")
            allow = spec.get("tools")
            listed = client.request("tools/list", timeout=20.0).get("tools", [])
            count = 0
            for t in listed:
                if allow and t["name"] not in allow:
                    continue
                oai = re.sub(r"[^A-Za-z0-9_-]", "_", f"{name}__{t['name']}")[:64]
                self.tools[oai] = (client, t["name"], spec)
                schema = t.get("inputSchema") or {"type": "object", "properties": {}}
                self.specs.append(
                    {
                        "type": "function",
                        "function": {
                            "name": oai,
                            "description": (t.get("description") or "")[:1024],
                            "parameters": schema,
                        },
                    }
                )
                count += 1
            self.clients[name] = client
            self.errors.pop(name, None)
            if self.debug:
                print(f"[zz:mcp] connected {name} ({count} tools)", file=sys.stderr)
            return True
        except Exception as e:
            self.errors[name] = str(e)
            if strict:
                raise RuntimeError(f"MCP {name}: {e}") from e
            print(f"[zz] warning: MCP {name} unavailable ({e})", file=sys.stderr)
            return False

    def disconnect(self, name: str) -> None:
        old = self.clients.pop(name, None)
        if old is not None:
            old.close()
        drop = [k for k, v in self.tools.items() if v[0] is old]
        for k in drop:
            self.tools.pop(k, None)
        self.specs = [s for s in self.specs if s["function"]["name"] not in drop]

    def needs_confirm(self, oai_name: str) -> bool:
        _, _, spec = self.tools[oai_name]
        return bool(spec.get("confirm", False))

    def call(self, oai_name: str, args: dict) -> str:
        c, tname, _ = self.tools[oai_name]
        res = c.request("tools/call", {"name": tname, "arguments": args}, timeout=300.0)
        parts: list[str] = []
        for item in res.get("content", []):
            if item.get("type") == "text":
                parts.append(item.get("text") or "")
            else:
                parts.append(json.dumps(item)[:2000])
        if res.get("structuredContent") and not parts:
            parts.append(json.dumps(res["structuredContent"]))
        return ("ERROR: " if res.get("isError") else "") + "\n".join(parts)

    def status_lines(self) -> list[str]:
        if not self.servers and not self.enabled_names:
            return ["(no MCP servers configured)"]
        out: list[str] = []
        names = sorted(set(self.servers) | set(self.enabled_names))
        for name in names:
            if name in self.clients:
                n_tools = sum(1 for v in self.tools.values() if v[0] is self.clients[name])
                kind = "http" if self.servers.get(name, {}).get("url") else "stdio"
                out.append(f"  {name} ({kind}): connected ({n_tools} tools)")
            elif name in self.errors:
                out.append(f"  {name}: error ({self.errors[name]})")
            else:
                out.append(f"  {name}: disabled")
        return out

    def close(self) -> None:
        for c in list(self.clients.values()):
            c.close()
        self.clients.clear()
