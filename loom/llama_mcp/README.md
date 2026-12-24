# llama_mcp

Minimal stateless MCP server exposing a `complete` tool for raw base-model text completions ("looming") against a `llama-server` `/v1/completions` endpoint.

## Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Configuration

All configuration is via environment variables:

| Variable | Default | Description |
|---|---|---|
| `LLAMA_CPP_URL` | `http://localhost:8080/v1/completions` | Base-model server URL. Accepts a base URL (`http://host:8080`), `/v1`, or full `/v1/completions`. |
| `LLAMA_CPP_TOKEN` | *(empty)* | Optional Bearer token sent as `Authorization: Bearer <token>` to the completion server. |
| `LLAMA_CPP_TIMEOUT` | `300` | Per-branch HTTP timeout in seconds. |
| `MCP_TRANSPORT` | `stdio` | MCP transport: `stdio`, `streamable-http`, or `sse`. |
| `MCP_HOST` | `127.0.0.1` | Bind host for HTTP/SSE transport (`0.0.0.0` to listen on LAN). |
| `MCP_PORT` | `8000` | Bind port for HTTP/SSE transport. |
| `MCP_TOKEN` | *(empty)* | Optional Bearer token required on incoming HTTP/SSE requests to this MCP server (`Authorization: Bearer <token>`). Independent of `LLAMA_CPP_TOKEN`. |

## Running

### HTTP mode (e.g. llama.cpp webui)

```bash
LLAMA_CPP_URL="http://192.168.1.70:7863" \
LLAMA_CPP_TOKEN="backing-server-token" \
MCP_TRANSPORT="streamable-http" \
MCP_HOST="127.0.0.1" \
MCP_PORT="8000" \
MCP_TOKEN="mcp-client-token" \
python server.py
```

Point your MCP client at `http://127.0.0.1:8000/mcp` and configure it to send `Authorization: Bearer mcp-client-token` (if `MCP_TOKEN` is set).

### stdio mode (MCP client config)

```json
{
  "mcpServers": {
    "llama-base": {
      "command": "/path/to/.venv/bin/python",
      "args": ["/path/to/llama_mcp/server.py"],
      "env": {
        "LLAMA_CPP_URL": "http://192.168.1.70:7863",
        "LLAMA_CPP_TOKEN": "your-secret-token",
        "LLAMA_CPP_TIMEOUT": "300"
      }
    }
  }
}
```

Omit `LLAMA_CPP_TOKEN` if your `llama-server` does not require authentication.

## Tool: `complete`

- `prompt` *(required)*: Raw text prefix to continue (stateless — include full prior text).
- `n_predict` *(default `256`)*: Max tokens to generate per branch.
- `branches` *(default `3`, range `1–5`)*: Number of sequential independent continuations.
- `stop` *(optional)*: List of stop sequences (like `llama-cli --reverse-prompt`), e.g. `["\nneon:"]`.
- `temp`, `min_p`, `dry_multiplier` *(optional)*: Sampler overrides; omitted by default so `llama-server`'s startup flags govern.
- `timeout` *(optional)*: Per-branch timeout override in seconds.
