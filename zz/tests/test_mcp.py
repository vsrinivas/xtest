import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from zz.mcp import MCPHttp, MCPHub


class TestMCP(unittest.TestCase):
    def test_mcp_stdio_roundtrip(self):
        script = (
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    m = msg.get('method')\n"
            "    if 'id' not in msg:\n"
            "        continue\n"
            "    rid = msg['id']\n"
            "    if m == 'initialize':\n"
            "        res = {'protocolVersion': '2025-06-18', 'capabilities': {}}\n"
            "    elif m == 'tools/list':\n"
            "        res = {'tools': [{'name': 'echo', 'description': 'Echo text', 'inputSchema': {'type': 'object', 'properties': {'text': {'type': 'string'}}}}, {'name': 'ignored', 'description': 'nope', 'inputSchema': {'type': 'object'}}]}\n"
            "    elif m == 'tools/call':\n"
            "        res = {'content': [{'type': 'text', 'text': 'got:' + msg['params']['arguments']['text']}]}\n"
            "    else:\n"
            "        res = {}\n"
            "    print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': res}), flush=True)\n"
        )
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "srv.py"
            sp.write_text(script)
            servers = {"mock": {"command": sys.executable, "args": [str(sp)], "tools": ["echo"]}}
            hub = MCPHub(servers, enabled=["mock"], strict=True)
            try:
                self.assertEqual([s["function"]["name"] for s in hub.specs], ["mock__echo"])
                out = hub.call("mock__echo", {"text": "hello"})
                self.assertEqual(out, "got:hello")
                self.assertTrue(any("mock (stdio): connected (1 tools)" in s for s in hub.status_lines()))
            finally:
                hub.close()

    def test_mcp_http_streamable_json_and_sse(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "DELETE":
                return httpx.Response(204)
            body = json.loads(request.content.decode())
            m = body.get("method")
            if m == "notifications/initialized":
                return httpx.Response(202, headers={"Mcp-Session-Id": "sess-123"})
            rid = body["id"]
            if m == "initialize":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json", "Mcp-Session-Id": "sess-123"},
                    json={"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2025-06-18"}},
                )
            if m == "tools/list":
                self.assertEqual(request.headers.get("Mcp-Session-Id"), "sess-123")
                sse = (
                    "event: message\n"
                    f"data: {json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {'tools': [{'name': 'web_fetch', 'description': 'Fetch URL', 'inputSchema': {'type': 'object'}}]}})}\n\n"
                ).encode()
                return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse)
            if m == "tools/call":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json"},
                    json={"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": "# Page"}]}},
                )
            return httpx.Response(404)

        mock_client = httpx.Client(transport=httpx.MockTransport(handler))
        orig_init = MCPHttp.__init__

        def patched_init(self, name, spec, debug=False):
            orig_init(self, name, spec, debug=debug)
            self._client.close()
            self._client = mock_client

        with patch.object(MCPHttp, "__init__", patched_init):
            hub = MCPHub({"local-web-fetch": {"url": "http://127.0.0.1:8765/mcp"}}, strict=True)
            try:
                self.assertEqual([s["function"]["name"] for s in hub.specs], ["local-web-fetch__web_fetch"])
                self.assertEqual(hub.call("local-web-fetch__web_fetch", {"url": "https://example.com"}), "# Page")
                self.assertTrue(any("local-web-fetch (http): connected (1 tools)" in s for s in hub.status_lines()))
            finally:
                hub.close()

    def test_mcp_soft_fail_when_offline(self):
        hub = MCPHub({"offline": {"url": "http://127.0.0.1:1/mcp"}}, strict=False)
        try:
            self.assertEqual(hub.specs, [])
            self.assertIn("offline", hub.errors)
        finally:
            hub.close()


if __name__ == "__main__":
    unittest.main()
