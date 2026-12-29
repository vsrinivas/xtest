import os
import httpx

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:
    from mcp.server.fastmcp import FastMCP as MCPServer

# Initialize MCP server
mcp = MCPServer("Llama-Base-Explorer")


MAX_BRANCHES = 5


def _normalize_completions_url(raw_url: str) -> str:
    url = raw_url.strip().rstrip("/")
    if url.endswith("/v1/completions"):
        return url
    if url.endswith("/v1"):
        return f"{url}/completions"
    return f"{url}/v1/completions"


def _parse_timeout(raw: str | None, default: float = 300.0) -> float:
    if not raw or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        return default
    return value if value > 0 else default


def _parse_port(raw: str | None, default: int = 8000) -> int:
    if not raw or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    return value if 1 <= value <= 65535 else default


# Configuration from environment variables
LLAMA_CPP_URL = _normalize_completions_url(
    os.getenv("LLAMA_CPP_URL", "http://localhost:8080/v1/completions")
)
LLAMA_CPP_TOKEN = os.getenv("LLAMA_CPP_TOKEN", "")
LLAMA_CPP_TIMEOUT = _parse_timeout(os.getenv("LLAMA_CPP_TIMEOUT"), default=300.0)
MCP_TRANSPORT = os.getenv("MCP_TRANSPORT", "stdio").strip().lower()
MCP_HOST = os.getenv("MCP_HOST", "127.0.0.1").strip()
MCP_PORT = _parse_port(os.getenv("MCP_PORT"), default=8000)
MCP_TOKEN = os.getenv("MCP_TOKEN", "").strip()


@mcp.tool()
async def complete(
    prompt: str,
    n_predict: int = 256,
    branches: int = 3,
    stop: list[str] | None = None,
    temp: float | None = None,
    min_p: float | None = None,
    dry_multiplier: float | None = None,
    timeout: float | None = None,
) -> str:
    """
    Run a raw text completion using a base llama.cpp model.

    This tool is stateless: pass the full prior text in `prompt` as raw
    continuous text (do not wrap it in chat roles or instructions unless the
    text itself is a transcript).

    IMPORTANT for the calling assistant: present the returned base-model
    completion(s) verbatim and unmodified to the user, without summarizing or
    rewriting them.

    Args:
        prompt: The raw text prefix to continue.
        n_predict: Maximum number of tokens to generate (max_tokens).
        branches: Number of independent continuations to generate (1-5).
        stop: Optional list of stop sequences (like llama-cli --reverse-prompt)
            that halt generation when reached, e.g. ["\\nUser:", "\\n\\n"].
        temp: Optional sampling temperature override (defaults to server setting).
        min_p: Optional Min-P threshold override (defaults to server setting).
        dry_multiplier: Optional DRY multiplier override (defaults to server setting).
        timeout: Optional per-request timeout in seconds (defaults to LLAMA_CPP_TIMEOUT).
    """
    print(
        f"[complete] called: branches={branches}, n_predict={n_predict}, prompt_len={len(prompt)}",
        flush=True,
    )
    if branches < 1 or branches > MAX_BRANCHES:
        return f"Error: branches must be between 1 and {MAX_BRANCHES}"

    effective_timeout = LLAMA_CPP_TIMEOUT if timeout is None else timeout
    if effective_timeout <= 0:
        return "Error: timeout must be > 0"

    payload: dict[str, object] = {
        "prompt": prompt,
        "max_tokens": n_predict,
    }
    if temp is not None:
        payload["temperature"] = temp
    if min_p is not None:
        payload["min_p"] = min_p
    if dry_multiplier is not None:
        payload["dry_multiplier"] = dry_multiplier
    if stop:
        clean_stop = [s for s in stop if s]
        if clean_stop:
            payload["stop"] = clean_stop

    headers = {}
    if LLAMA_CPP_TOKEN:
        headers["Authorization"] = f"Bearer {LLAMA_CPP_TOKEN}"

    results: list[str] = []
    async with httpx.AsyncClient(timeout=effective_timeout) as client:
        for _ in range(branches):
            try:
                response = await client.post(
                    LLAMA_CPP_URL,
                    json=payload,
                    headers=headers,
                )
                response.raise_for_status()
                data = response.json()

                if "choices" in data and len(data["choices"]) > 0:
                    results.append(data["choices"][0]["text"])
                else:
                    results.append(f"[Error: Unexpected response format: {data}]")
            except httpx.HTTPStatusError as e:
                results.append(
                    f"[HTTP Error: {e.response.status_code} - {e.response.text}]"
                )
            except Exception as e:
                results.append(f"[Error: {str(e)}]")

    if len(results) == 1:
        return results[0]

    return "\n\n".join(
        f"=== Branch {i + 1} ===\n{text}" for i, text in enumerate(results)
    )


class _BearerAuthMiddleware:
    def __init__(self, app, token: str):
        self.app = app
        self.expected = f"Bearer {token}".encode("utf-8")

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("method") != "OPTIONS":
            headers = dict(scope.get("headers") or [])
            if headers.get(b"authorization", b"") != self.expected:
                await send({
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"text/plain"),
                        (b"www-authenticate", b"Bearer"),
                    ],
                })
                await send({
                    "type": "http.response.body",
                    "body": b"Unauthorized",
                })
                return
        await self.app(scope, receive, send)


class _DebugLogMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "?")
        path = scope.get("path", "")
        qs = scope.get("query_string", b"").decode("utf-8", errors="replace")
        full_path = f"{path}?{qs}" if qs else path
        headers = {
            k.decode("latin1").lower(): v.decode("latin1")
            for k, v in (scope.get("headers") or [])
        }
        interesting_req_headers = {
            k: ("<present>" if k == "authorization" else v)
            for k, v in headers.items()
            if k in ("host", "accept", "content-type", "mcp-session-id", "authorization")
        }

        if method in ("POST", "PUT", "PATCH"):
            body_chunks: list[bytes] = []
            while True:
                msg = await receive()
                if msg["type"] == "http.request":
                    body_chunks.append(msg.get("body", b""))
                    if not msg.get("more_body", False):
                        break
                elif msg["type"] == "http.disconnect":
                    break
            raw_body = b"".join(body_chunks)
            body_preview = raw_body.decode("utf-8", errors="replace")
            if len(body_preview) > 2000:
                body_preview = body_preview[:2000] + "...<truncated>"
            print(
                f"\n[MCP REQ] {method} {full_path}\n"
                f"  headers: {interesting_req_headers}\n"
                f"  body: {body_preview}",
                flush=True,
            )

            sent_body = False

            async def replay_receive():
                nonlocal sent_body
                if not sent_body:
                    sent_body = True
                    return {
                        "type": "http.request",
                        "body": raw_body,
                        "more_body": False,
                    }
                return await receive()

            downstream_receive = replay_receive
        else:
            print(
                f"\n[MCP REQ] {method} {full_path}\n"
                f"  headers: {interesting_req_headers}",
                flush=True,
            )
            downstream_receive = receive

        resp_chunks: list[bytes] = []
        resp_status: int | None = None
        resp_headers: dict[str, str] = {}

        async def logging_send(message):
            nonlocal resp_status, resp_headers
            if message["type"] == "http.response.start":
                resp_status = message.get("status")
                resp_headers = {
                    k.decode("latin1").lower(): v.decode("latin1")
                    for k, v in (message.get("headers") or [])
                    if k.decode("latin1").lower() in ("content-type", "mcp-session-id")
                }
            elif message["type"] == "http.response.body":
                chunk = message.get("body", b"")
                if chunk and sum(len(c) for c in resp_chunks) < 2000:
                    resp_chunks.append(chunk)
                if not message.get("more_body", False):
                    resp_preview = b"".join(resp_chunks).decode("utf-8", errors="replace")
                    if len(resp_preview) > 2000:
                        resp_preview = resp_preview[:2000] + "...<truncated>"
                    print(
                        f"[MCP RES] {method} {full_path} -> {resp_status} {resp_headers}\n"
                        f"  body: {resp_preview}",
                        flush=True,
                    )
            await send(message)

        await self.app(scope, downstream_receive, logging_send)


def _run_http() -> None:
    import uvicorn

    if MCP_TRANSPORT == "streamable-http":
        try:
            app = mcp.streamable_http_app(host=MCP_HOST)
        except TypeError:
            mcp.settings.host = MCP_HOST
            mcp.settings.port = MCP_PORT
            app = mcp.streamable_http_app()
    elif MCP_TRANSPORT == "sse":
        try:
            app = mcp.sse_app(host=MCP_HOST)
        except TypeError:
            mcp.settings.host = MCP_HOST
            mcp.settings.port = MCP_PORT
            app = mcp.sse_app()
    else:
        raise ValueError(f"Unsupported MCP_TRANSPORT: {MCP_TRANSPORT}")

    if MCP_TOKEN:
        app = _BearerAuthMiddleware(app, MCP_TOKEN)
    if os.getenv("MCP_DEBUG", "1").strip() not in ("0", "false", "no"):
        app = _DebugLogMiddleware(app)

    uvicorn.run(app, host=MCP_HOST, port=MCP_PORT)


if __name__ == "__main__":
    if MCP_TRANSPORT == "stdio":
        mcp.run(transport="stdio")
    else:
        _run_http()
