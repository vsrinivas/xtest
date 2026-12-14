#!/usr/bin/env python3
"""
kernel_mcp.py — Curated MCP wrapper unifying OpenGrok + semcode for Linux kernel navigation.

Designed for local LLM harnesses (e.g. llama.cpp webui + gemma-4-31b):
  - Exposes 6 clean, non-overlapping tools (hides semcode's v* vector tools)
  - Routes whole-tree grep / error strings / file reads to OpenGrok REST API
  - Routes C definitions, callgraphs, commits, and lore to semcode-mcp (stdio)
  - Deterministically rewrites file:line -> OpenGrok xref links and Message-IDs -> lore.kernel.org links

Usage:
  # Streamable HTTP (for llama.cpp webui):
  python3 kernel_mcp.py --transport streamable-http --host 127.0.0.1 --port 8765 \
      --opengrok-url https://opengrok.net --opengrok-project linux --insecure \
      --semcode-cmd semcode-mcp --semcode-cwd /path/to/linux

  # Stdio (for CLI MCP clients):
  python3 kernel_mcp.py --transport stdio --opengrok-url https://opengrok.net --insecure
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import html
import json
import logging
import os
import re
import shlex
import ssl
import urllib.error
import urllib.parse
import urllib.request
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any, Literal

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
import uvicorn

logging.basicConfig(
    level=os.environ.get("KERNEL_MCP_LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("kernel_mcp")


@dataclass
class Config:
    opengrok_url: str = os.environ.get("OPENGROK_URL", "https://opengrok.net").rstrip("/")
    opengrok_project: str = os.environ.get("OPENGROK_PROJECT", "linux")
    opengrok_verify_ssl: bool = os.environ.get("OPENGROK_VERIFY_SSL", "false").lower() not in (
        "0",
        "false",
        "no",
    )
    opengrok_token: str = os.environ.get("OPENGROK_TOKEN", "")
    semcode_cmd: str = os.environ.get("SEMCODE_CMD", "semcode-mcp")
    semcode_args: list[str] = field(
        default_factory=lambda: shlex.split(os.environ.get("SEMCODE_ARGS", ""))
    )
    semcode_cwd: str | None = os.environ.get("SEMCODE_CWD") or None
    lore_base_url: str = os.environ.get("LORE_BASE_URL", "https://lore.kernel.org/r").rstrip("/")
    auth_token: str = os.environ.get("KERNEL_MCP_TOKEN", "")


CFG = Config()


# ---------------------------------------------------------------------------
# Link formatting & rewriting
# ---------------------------------------------------------------------------

_HTML_TAG_RE = re.compile(r"<[^>]+>")

# Matches existing Markdown links, URLs, or kernel-relative file:line / file:start-end references.
# Existing links/URLs are matched first so they are preserved untouched.
_CODE_LINK_OR_PATH_RE = re.compile(
    r"(?P<existing>\[[^\]]*\]\([^)]*\)|https?://\S+)"
    r"|(?P<path>(?<![A-Za-z0-9_./-])"
    r"(?:(?:arch|block|certs|crypto|Documentation|drivers|fs|include|init|io_uring|"
    r"ipc|kernel|lib|mm|net|rust|samples|scripts|security|sound|tools|usr|virt)"
    r"/[A-Za-z0-9_./-]+\.[A-Za-z0-9_]+"
    r"|[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.(?:c|h|S|s|rs|cc|cpp|hpp|dts|dtsi|py|sh|pl)"
    r")):(?P<start>\d+)(?:-(?P<end>\d+))?\b"
)

# Matches Message-ID headers in lore output (skipping if already linked)
_MSG_ID_HEADER_RE = re.compile(r"(Message-ID:\s*)<([^>\s]+@[^>\s]+)>", re.IGNORECASE)

# Matches commit SHAs in semcode find_commit output (e.g. "Commit: abcdef012345..." or "commit abcdef012345...")
_COMMIT_SHA_RE = re.compile(
    r"(?P<existing>\[[^\]]*\]\([^)]*\)|https?://\S+)"
    r"|(?P<prefix>\bcommit:?\s+)(?P<sha>[0-9a-f]{12,40})\b",
    re.IGNORECASE,
)

_LINK_NUDGE = (
    "\n\n[Note: Preserve the exact Markdown links above when citing files, commits, or "
    "emails in your final answer.]"
)


def _with_link_nudge(text: str) -> str:
    if "](http://" in text or "](https://" in text:
        return text + _LINK_NUDGE
    return text


def rewrite_commit_links(text: str) -> str:
    """Turn commit SHAs in find_commit output into clickable git.kernel.org/linus/<sha> links."""

    def _repl(m: re.Match[str]) -> str:
        if m.group("existing"):
            return m.group("existing")
        sha = m.group("sha")
        short = sha[:12]
        return f"{m.group('prefix')}[{short}](https://git.kernel.org/linus/{sha})"

    return _COMMIT_SHA_RE.sub(_repl, text)


def opengrok_xref_url(path: str, line: int | str | None = None, project: str | None = None) -> str:
    proj = (project or CFG.opengrok_project).strip("/")
    rel = path.lstrip("/")
    # OpenGrok search keys start with "/<project>/..."
    if rel.startswith(f"{proj}/"):
        rel = rel[len(proj) + 1 :]
    quoted = urllib.parse.quote(rel, safe="/")
    base = f"{CFG.opengrok_url}/xref/{proj}/{quoted}"
    if line is not None and str(line).strip():
        return f"{base}#{line}"
    return base


def rewrite_code_links(text: str, project: str | None = None) -> str:
    """Turn file:line or file:start-end references in semcode output into OpenGrok Markdown links."""

    def _repl(m: re.Match[str]) -> str:
        if m.group("existing"):
            return m.group("existing")
        path, start, end = m.group("path"), m.group("start"), m.group("end")
        label = f"{path}:{start}-{end}" if end else f"{path}:{start}"
        url = opengrok_xref_url(path, start, project=project)
        return f"[{label}]({url})"

    return _CODE_LINK_OR_PATH_RE.sub(_repl, text)


def rewrite_lore_links(text: str) -> str:
    """Attach clickable lore.kernel.org/r/<msg-id> links to Message-IDs in lore output."""

    def _repl(m: re.Match[str]) -> str:
        prefix, msg_id = m.group(1), m.group(2)
        url = f"{CFG.lore_base_url}/{urllib.parse.quote(msg_id, safe='@._+-')}"
        return f"{prefix}[<{msg_id}>]({url})"

    return _MSG_ID_HEADER_RE.sub(_repl, text)


# ---------------------------------------------------------------------------
# OpenGrok REST client (stdlib urllib, zero extra deps)
# ---------------------------------------------------------------------------


def _ssl_context() -> ssl.SSLContext | None:
    if not CFG.opengrok_url.startswith("https://"):
        return None
    if CFG.opengrok_verify_ssl:
        return ssl.create_default_context()
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _http_get_sync(url: str, timeout: float = 20.0) -> bytes:
    headers = {"User-Agent": "kernel-mcp/0.1"}
    if CFG.opengrok_token:
        headers["Authorization"] = f"Bearer {CFG.opengrok_token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
        return resp.read()


async def opengrok_search(
    query: str,
    mode: Literal["full", "symbol", "def", "path"] = "full",
    path: str = "",
    file_type: str = "",
    project: str = "",
    limit: int = 25,
) -> str:
    proj = project or CFG.opengrok_project
    params: dict[str, Any] = {
        mode: query,
        "maxresults": max(1, min(limit, 100)),
    }
    if proj:
        params["projects"] = proj
    if path and mode != "path":
        params["path"] = path
    if file_type:
        params["type"] = file_type

    url = f"{CFG.opengrok_url}/api/v1/search?{urllib.parse.urlencode(params)}"
    try:
        raw = await asyncio.to_thread(_http_get_sync, url)
    except urllib.error.HTTPError as e:
        return f"OpenGrok HTTP error {e.code}: {e.reason} (url={url})"
    except Exception as e:
        return f"OpenGrok request failed: {e}"

    data = json.loads(raw.decode("utf-8", errors="replace"))
    results: dict[str, list[dict[str, Any]]] = data.get("results") or {}
    total = data.get("resultCount", len(results))
    elapsed_ms = data.get("time", "?")

    if not results:
        return f"No OpenGrok matches for {mode}={query!r} in project={proj!r} ({elapsed_ms}ms)."

    lines: list[str] = [
        f"OpenGrok: {total} matching file(s) for `{query}` (mode={mode}, project={proj}, {elapsed_ms}ms):"
    ]
    shown = 0
    for full_path, hits in results.items():
        # full_path looks like "/linux/arch/arm/mach-imx/avic.c"
        rel = full_path.lstrip("/")
        hit_proj = proj
        if "/" in rel:
            first, rest = rel.split("/", 1)
            if first == proj or not proj:
                hit_proj, rel = first, rest
        for h in hits:
            if shown >= limit:
                break
            ln = str(h.get("lineNumber") or "").strip()
            snippet = html.unescape(_HTML_TAG_RE.sub("", str(h.get("line") or ""))).strip()
            tag = h.get("tag")
            href = opengrok_xref_url(rel, ln or None, project=hit_proj)
            label = f"{rel}:{ln}" if ln else rel
            tag_str = f" [{tag}]" if tag else ""
            lines.append(f"- [{label}]({href}){tag_str} `{snippet}`")
            shown += 1
        if shown >= limit:
            break

    return "\n".join(lines)


async def opengrok_read_file(
    path: str,
    start_line: int = 1,
    end_line: int = 120,
    project: str = "",
) -> str:
    proj = (project or CFG.opengrok_project).strip("/")
    rel = path.lstrip("/")
    if rel.startswith(f"{proj}/"):
        rel = rel[len(proj) + 1 :]
    quoted = urllib.parse.quote(rel, safe="/")
    url = f"{CFG.opengrok_url}/raw/{proj}/{quoted}"

    try:
        raw = await asyncio.to_thread(_http_get_sync, url)
    except urllib.error.HTTPError as e:
        return f"OpenGrok HTTP error {e.code} reading {rel}: {e.reason}"
    except Exception as e:
        return f"OpenGrok request failed reading {rel}: {e}"

    text = raw.decode("utf-8", errors="replace")
    all_lines = text.splitlines()
    total = len(all_lines)
    start = max(1, start_line)
    # Cap slice size so local models don't blow context
    end = min(total, max(start, end_line), start + 299)
    href = opengrok_xref_url(rel, start, project=proj)

    header = f"[{rel}:{start}-{end}]({href}) (of {total} lines)"
    body = "\n".join(f"{i:5d} | {all_lines[i - 1]}" for i in range(start, end + 1))
    return f"{header}\n```c\n{body}\n```"


# ---------------------------------------------------------------------------
# semcode-mcp stdio bridge (lazy connect + schema-aware tool dispatch)
# ---------------------------------------------------------------------------


class SemcodeBridge:
    """Manages a persistent stdio ClientSession to semcode-mcp inside one dedicated worker task.

    Using a single worker task ensures anyio cancel scopes / task groups created by
    stdio_client and ClientSession are always entered and exited in the same task.
    """

    def __init__(self) -> None:
        self._queue: asyncio.Queue[tuple[list[str], dict[str, Any], asyncio.Future[str]]] | None = (
            None
        )
        self._worker_task: asyncio.Task[None] | None = None
        self._tools: dict[str, dict[str, Any]] = {}

    def _ensure_worker(self) -> asyncio.Queue[tuple[list[str], dict[str, Any], asyncio.Future[str]]]:
        if self._queue is None:
            self._queue = asyncio.Queue()
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._worker_loop(), name="semcode-mcp-worker")
        return self._queue

    async def _worker_loop(self) -> None:
        assert self._queue is not None
        params = StdioServerParameters(
            command=CFG.semcode_cmd,
            args=CFG.semcode_args,
            cwd=CFG.semcode_cwd,
        )
        while True:
            # Wait for the first request before spawning semcode-mcp (lazy start)
            first_item = await self._queue.get()
            try:
                async with stdio_client(params) as (read_stream, write_stream):
                    async with ClientSession(read_stream, write_stream) as session:
                        await session.initialize()
                        listed = await session.list_tools()
                        self._tools = {
                            t.name: (
                                getattr(t, "input_schema", None)
                                or getattr(t, "inputSchema", None)
                                or {}
                            )
                            for t in listed.tools
                            if not t.name.startswith("v")  # intentionally drop vgrep/vlore/vcommit
                        }
                        log.info(
                            "Connected to %s; exposed non-vector tools: %s",
                            CFG.semcode_cmd,
                            {
                                k: sorted((v.get("properties") or {}).keys())
                                for k, v in sorted(self._tools.items())
                            },
                        )

                        pending = first_item
                        while True:
                            candidates, wanted_args, fut = pending
                            try:
                                result_text = await self._dispatch(session, candidates, wanted_args)
                                if not fut.done():
                                    fut.set_result(result_text)
                            except Exception as e:
                                log.exception("semcode-mcp tool call failed; reconnecting")
                                if not fut.done():
                                    fut.set_result(f"semcode-mcp call failed: {e}")
                                # Break out of the session context cleanly in this same task
                                break
                            pending = await self._queue.get()
            except FileNotFoundError:
                _, _, fut = first_item
                if not fut.done():
                    fut.set_result(
                        f"semcode-mcp binary not found ({CFG.semcode_cmd!r}). "
                        "Set --semcode-cmd / SEMCODE_CMD and --semcode-cwd / SEMCODE_CWD."
                    )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.exception("semcode-mcp session error")
                _, _, fut = first_item
                if not fut.done():
                    fut.set_result(f"Failed to run semcode-mcp ({CFG.semcode_cmd!r}): {e}")
            finally:
                self._tools = {}

    async def _dispatch(
        self, session: ClientSession, candidates: list[str], wanted_args: dict[str, Any]
    ) -> str:
        tool_name = self._pick_tool(candidates)
        if not tool_name:
            return (
                f"None of {candidates} found on semcode-mcp. "
                f"Available tools: {sorted(self._tools.keys())}"
            )
        args = self._adapt_args(tool_name, wanted_args)
        log.info("semcode-mcp -> %s(%s)", tool_name, args)
        res = await session.call_tool(tool_name, args)
        parts: list[str] = []
        for item in res.content:
            text = getattr(item, "text", None)
            if text is not None:
                parts.append(text)
            else:
                parts.append(str(item))
        return "\n".join(parts) if parts else "(empty result from semcode-mcp)"

    async def close(self) -> None:
        if self._worker_task is not None and not self._worker_task.done():
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
        self._worker_task = None
        self._tools = {}

    def _pick_tool(self, candidates: list[str]) -> str | None:
        for name in candidates:
            if name in self._tools:
                return name
        return None

    @staticmethod
    def _expects_array(prop_schema: dict[str, Any]) -> bool:
        if prop_schema.get("type") == "array":
            return True
        for sub in prop_schema.get("anyOf") or prop_schema.get("oneOf") or []:
            if isinstance(sub, dict) and sub.get("type") == "array":
                return True
        return False

    def _adapt_args(self, tool_name: str, wanted: dict[str, Any]) -> dict[str, Any]:
        """Map our canonical arg names onto whatever parameter names/types this semcode version expects."""
        schema = self._tools.get(tool_name, {})
        props: dict[str, Any] = schema.get("properties") or {}
        if not props:
            return {k: v for k, v in wanted.items() if v is not None and v != ""}

        aliases: dict[str, list[str]] = {
            "name": ["name", "function_name", "symbol", "type_name", "query"],
            "query": [
                "query",
                "regex_patterns",
                "pattern",
                "patterns",
                "search",
                "regex",
                "subject_patterns",
            ],
            "path": ["path", "path_patterns", "path_pattern", "file_path", "file", "files"],
            "symbol": ["symbol_patterns", "symbols_patterns", "symbol"],
            "container_type": ["container_type", "struct_name", "type_name", "type"],
            "member": ["member", "field", "field_name", "member_name"],
            "depth": ["depth", "max_depth"],
            "limit": ["limit", "max_results", "count"],
        }

        out: dict[str, Any] = {}
        for key, val in wanted.items():
            if val is None or val == "":
                continue
            target: str | None = None
            if key in props:
                target = key
            else:
                for alt in aliases.get(key, []):
                    if alt in props:
                        target = alt
                        break
            if target is None:
                continue
            if self._expects_array(props[target]) and not isinstance(val, list):
                out[target] = [val]
            else:
                out[target] = val
        return out

    async def call(self, candidates: list[str], wanted_args: dict[str, Any]) -> str:
        q = self._ensure_worker()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[str] = loop.create_future()
        await q.put((candidates, wanted_args, fut))
        return await fut


SEMCODE = SemcodeBridge()


# ---------------------------------------------------------------------------
# Curated 6-tool MCP Server
# ---------------------------------------------------------------------------

mcp = MCPServer(
    name="kernel-nav",
    instructions=(
        "Linux kernel navigation server combining OpenGrok (whole-tree search & file reading) "
        "and semcode (C definitions, callgraphs, git commits, lore.kernel.org). "
        "Always preserve the Markdown OpenGrok and lore.kernel.org links returned by tools."
    ),
)


@mcp.tool()
async def grep(
    query: str,
    mode: Literal["full", "symbol", "def", "path"] = "full",
    path: str = "",
    file_type: str = "",
    project: str = "",
    limit: int = 25,
) -> str:
    """Search the entire kernel tree via OpenGrok (error strings, macros, Kconfig, Makefiles, docs, C/Rust/asm).

    Args:
        query: Search string or symbol (use quotes for exact error messages).
        mode: 'full' (full-text), 'symbol' (identifier refs), 'def' (definitions), or 'path' (filenames).
        path: Optional path filter (e.g. 'drivers/nvme' or 'arch/x86/kvm').
        file_type: Optional file type filter (e.g. 'c', 'h', 'makefile', 'kconfig').
        project: OpenGrok project name (defaults to configured project, e.g. 'linux').
        limit: Max hits to return (default 25, max 100).
    """
    return _with_link_nudge(
        await opengrok_search(
            query=query,
            mode=mode,
            path=path,
            file_type=file_type,
            project=project,
            limit=limit,
        )
    )


@mcp.tool()
async def read_file(
    path: str,
    start_line: int = 1,
    end_line: int = 120,
    project: str = "",
) -> str:
    """Read a slice of a kernel file from OpenGrok with line numbers and a clickable xref link.

    Args:
        path: Kernel-relative path (e.g. 'arch/arm/mach-imx/avic.c').
        start_line: 1-based start line (default 1).
        end_line: 1-based end line (default 120; max 300 lines per call).
        project: OpenGrok project name (defaults to configured project).
    """
    return _with_link_nudge(
        await opengrok_read_file(
            path=path,
            start_line=start_line,
            end_line=end_line,
            project=project,
        )
    )


@mcp.tool()
async def define(
    name: str,
    kind: Literal["auto", "function", "type"] = "auto",
    path: str = "",
) -> str:
    """Look up the full definition of a C function, macro, struct, enum, or typedef via semcode, with OpenGrok links.

    Args:
        name: Exact symbol name (e.g. 'avic_init_gc' or 'struct inode').
        kind: 'function', 'type', or 'auto' (tries function then type).
        path: Optional path filter when multiple definitions exist.
    """
    if kind == "type":
        raw = await SEMCODE.call(["find_type"], {"name": name, "path": path})
    elif kind == "function":
        raw = await SEMCODE.call(["find_function"], {"name": name, "path": path})
    else:
        raw = await SEMCODE.call(["find_function"], {"name": name, "path": path})
        if "not found" in raw.lower() or "no function" in raw.lower():
            raw_type = await SEMCODE.call(["find_type"], {"name": name, "path": path})
            if "not found" not in raw_type.lower():
                raw = raw_type
    return _with_link_nudge(rewrite_code_links(raw))


@mcp.tool()
async def callgraph(
    symbol: str,
    direction: Literal["callers", "callees", "chain"] = "callers",
    depth: int = 2,
) -> str:
    """Query the C callgraph via semcode and return callers/callees with clickable OpenGrok links.

    Args:
        symbol: Function or macro name (e.g. 'avic_init_gc').
        direction: 'callers' (who calls this), 'callees' (what this calls), or 'chain' (multi-hop callchain).
        depth: Traversal depth for 'chain' (sets up_levels and down_levels).
    """
    candidates_map = {
        "callers": ["find_callers"],
        "callees": ["find_callees", "find_calls"],
        "chain": ["find_callchain"],
    }
    wanted: dict[str, Any] = {"name": symbol, "depth": depth}
    if direction == "chain":
        wanted["up_levels"] = depth
        wanted["down_levels"] = depth
    raw = await SEMCODE.call(candidates_map[direction], wanted)
    return _with_link_nudge(rewrite_code_links(raw))


@mcp.tool()
async def implementors(
    container_type: str,
    member: str = "",
) -> str:
    """Find functions installed as callbacks/ops for a struct member via semcode, with OpenGrok links.

    Args:
        container_type: Struct or typedef name (e.g. 'kvm_x86_ops', 'file_operations', 'irq_chip').
        member: Function-pointer member name (e.g. 'vcpu_run', 'read', 'set_apicv_inhibit_reason').
    """
    ct = container_type.removeprefix("struct ").strip()
    raw = await SEMCODE.call(["find_implementors"], {"container_type": ct, "member": member})
    return _with_link_nudge(rewrite_code_links(raw))


@mcp.tool()
async def commits(
    query: str = "",
    path: str = "",
    symbol: str = "",
    limit: int = 15,
) -> str:
    """Search git commits via semcode (by commit message regex, modified C symbol, or file path) with links.

    Args:
        query: Regex/text to match in commit messages (leave empty if only filtering by path/symbol).
        path: File or directory path filter (e.g. 'arch/x86/kvm/lapic.c').
        symbol: Modified C function/symbol filter (e.g. 'kvm_lapic_set_eoi').
        limit: Max commits to return.
    """
    # If caller passed a file path in `query` with `path` empty, treat it as a path filter
    if query and not path and "/" in query and " " not in query:
        path, query = query, ""
    raw = await SEMCODE.call(
        ["find_commit"],
        {"query": query, "path": path, "symbol": symbol, "limit": limit},
    )
    return _with_link_nudge(rewrite_commit_links(rewrite_code_links(raw)))


@mcp.tool()
async def lore(
    query: str,
    field: Literal["subject", "body", "symbol", "message_id"] = "subject",
    show_thread: bool = False,
    limit: int = 15,
) -> str:
    """Search indexed lore.kernel.org mailing list archives via semcode, returning clickable lore.kernel.org links.

    Args:
        query: Regex/text query, symbol name, or exact Message-ID.
        field: Where to search: 'subject' (default), 'body' (great for dmesg/error strings), 'symbol', or 'message_id'.
        show_thread: If True, return the full email thread for matched message(s).
        limit: Max emails to return.
    """
    wanted: dict[str, Any] = {"limit": limit}
    if field == "body":
        wanted["body_patterns"] = query
    elif field == "symbol":
        wanted["symbols_patterns"] = query
    elif field == "message_id":
        wanted["message_id"] = query.strip("<>")
    else:
        wanted["subject_patterns"] = query
    if show_thread:
        wanted["show_thread"] = True
    raw = await SEMCODE.call(["lore_search"], wanted)
    return _with_link_nudge(rewrite_lore_links(rewrite_code_links(raw)))


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Curated OpenGrok + semcode MCP wrapper")
    p.add_argument(
        "--transport",
        choices=["streamable-http", "sse", "stdio"],
        default="streamable-http",
        help="MCP transport (use streamable-http for llama.cpp webui)",
    )
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--opengrok-url", default=CFG.opengrok_url)
    p.add_argument("--opengrok-project", default=CFG.opengrok_project)
    p.add_argument("--insecure", action="store_true", help="Skip TLS cert verification for OpenGrok")
    p.add_argument("--semcode-cmd", default=CFG.semcode_cmd)
    p.add_argument("--semcode-args", default="")
    p.add_argument("--semcode-cwd", default=CFG.semcode_cwd)
    p.add_argument(
        "--cors-origin",
        action="append",
        default=[],
        help="Allowed CORS origin (repeatable; defaults to '*' for browser harnesses like llama.cpp webui)",
    )
    p.add_argument(
        "--token",
        default=CFG.auth_token,
        help="Require 'Authorization: Bearer <token>' on HTTP requests (or set KERNEL_MCP_TOKEN env var)",
    )
    return p.parse_args()


class BearerAuthMiddleware(BaseHTTPMiddleware):
    """Enforces Authorization: Bearer <token> on non-OPTIONS HTTP requests."""

    def __init__(self, app: Any, token: str) -> None:
        super().__init__(app)
        self._token = token

    async def dispatch(self, request: Request, call_next: Any) -> Any:
        if request.method == "OPTIONS":
            return await call_next(request)
        auth = request.headers.get("authorization", "")
        scheme, _, provided = auth.partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(provided, self._token):
            return JSONResponse(
                {"error": "Unauthorized"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        return await call_next(request)


def _wrap_http_middleware(app: Any, origins: list[str], token: str = "") -> Any:
    # Starlette applies middleware in reverse order of add_middleware(), so add
    # BearerAuthMiddleware first and CORSMiddleware last (outermost) so CORS
    # handles OPTIONS preflight and adds CORS headers even on 401 responses.
    if token:
        app.add_middleware(BearerAuthMiddleware, token=token)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins or ["*"],
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["Mcp-Session-Id", "MCP-Protocol-Version"],
    )
    return app


def main() -> None:
    args = parse_args()
    CFG.opengrok_url = args.opengrok_url.rstrip("/")
    CFG.opengrok_project = args.opengrok_project
    if args.insecure:
        CFG.opengrok_verify_ssl = False
    CFG.semcode_cmd = args.semcode_cmd
    if args.semcode_args:
        CFG.semcode_args = shlex.split(args.semcode_args)
    if args.semcode_cwd:
        CFG.semcode_cwd = args.semcode_cwd
    CFG.auth_token = args.token

    if args.transport == "stdio":
        mcp.run(transport="stdio")
        return

    if CFG.auth_token:
        log.info("Bearer token authentication enabled (KERNEL_MCP_TOKEN / --token)")

    # Disable strict localhost-only DNS rebinding check when serving LAN clients (e.g. llama.cpp webui)
    sec = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    if args.transport == "sse":
        app = mcp.sse_app(host=args.host, transport_security=sec)
    else:
        app = mcp.streamable_http_app(host=args.host, transport_security=sec)

    _wrap_http_middleware(app, args.cors_origin, token=CFG.auth_token)
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
