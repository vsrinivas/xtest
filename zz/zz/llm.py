"""httpx-based OpenAI-compatible / llama.cpp client with streaming and SIGINT abort."""
from __future__ import annotations

import json
import re
import sys
import threading
import time
import urllib.parse
from typing import Callable

import httpx


class LLMError(RuntimeError):
    """The request failed; retries are exhausted."""


class LLMCancelled(RuntimeError):
    """The active request was cancelled by the user."""


def strip_thinking(text: str) -> str:
    text = text or ""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    text = re.sub(r"<\|channel\>thought.*?<channel\|>", "", text, flags=re.S)
    return text.strip()


class LLM:
    def __init__(self, cfg: dict, debug: bool = False):
        self.cfg = cfg
        self.debug = debug
        self.base = cfg["base_url"].rstrip("/")
        self.root_base = re.sub(r"/v1$", "", self.base)
        self._ctx: int | None = None
        self._ctx_source: str = ""
        self._total_slots: int | None = None
        self._meta_lock = threading.Lock()
        self._resp_lock = threading.Lock()
        self._active_resps: set[httpx.Response] = set()
        self._abort_flag = threading.Event()
        self._usage_lock = threading.Lock()
        self.usage_by_model: dict[str, dict[str, int]] = {}

        timeout = httpx.Timeout(
            connect=15.0,
            read=float(cfg.get("timeout", 3600)),
            write=30.0,
            pool=15.0,
        )
        self._client = httpx.Client(timeout=timeout, follow_redirects=False)

    def close(self) -> None:
        self._client.close()

    def abort(self) -> None:
        self._abort_flag.set()
        with self._resp_lock:
            resps = list(self._active_resps)
        for resp in resps:
            try:
                resp.close()
            except Exception:
                pass

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self.cfg.get("api_key"):
            h["Authorization"] = "Bearer " + self.cfg["api_key"]
        return h

    def _get_json(self, url: str, timeout: float = 15.0) -> dict | list:
        r = self._client.get(url, headers=self._headers(), timeout=timeout)
        r.raise_for_status()
        return r.json()

    def health(self) -> dict:
        data = self._get_json(self.root_base + "/health", timeout=10.0)
        return data if isinstance(data, dict) else {"raw": data}

    def list_models(self) -> list[str]:
        data = self._get_json(self.base + "/models", timeout=15.0)
        if not isinstance(data, dict):
            return []
        return [m.get("id", "") for m in (data.get("data") or []) if m.get("id")]

    def props(self) -> dict:
        p = self._get_json(self.root_base + "/props", timeout=15.0)
        if isinstance(p, dict) and p.get("role") == "router":
            q = urllib.parse.quote(self.cfg["model"])
            p = self._get_json(f"{self.root_base}/props?model={q}", timeout=15.0)
        return p if isinstance(p, dict) else {}

    def _model_entry_ctx(self) -> int:
        ms = self._get_json(self.base + "/models", timeout=15.0)
        if not isinstance(ms, dict):
            return 0
        target = self.cfg["model"]
        for m in ms.get("data") or []:
            ids = [m.get("id") or ""] + list(m.get("aliases") or [])
            if target in ids or target.lower() in [x.lower() for x in ids]:
                args = (m.get("status") or {}).get("args") or []
                for i, a in enumerate(args):
                    if a in ("--ctx-size", "-c") and i + 1 < len(args):
                        try:
                            v = int(args[i + 1])
                            if v > 0:
                                return v
                        except ValueError:
                            pass
                for k in ("max_model_len", "context_length", "n_ctx"):
                    if m.get(k):
                        return int(m[k])
        return 0

    def slot_ctx(self) -> int:
        with self._meta_lock:
            if self._ctx is not None:
                return self._ctx
            n_ctx = 0
            source = ""
            q = "?model=" + urllib.parse.quote(self.cfg["model"])
            try:
                slots = self._get_json(self.root_base + "/slots" + q, timeout=10.0)
                if isinstance(slots, list) and slots:
                    vals = [int(s["n_ctx"]) for s in slots if isinstance(s, dict) and s.get("n_ctx")]
                    if vals:
                        n_ctx = min(vals)
                        source = "/slots"
                        self._total_slots = len(slots)
            except Exception as e:
                if self.debug:
                    print(f"[zz:debug] /slots failed: {e}", file=sys.stderr)
            if not n_ctx:
                try:
                    p = self.props()
                    n_ctx = int(
                        p.get("default_generation_settings", {}).get("n_ctx")
                        or p.get("n_ctx")
                        or 0
                    )
                    if n_ctx:
                        source = "/props"
                    if p.get("total_slots"):
                        self._total_slots = int(p["total_slots"])
                except Exception as e:
                    if self.debug:
                        print(f"[zz:debug] /props failed: {e}", file=sys.stderr)
            if not n_ctx:
                try:
                    n_ctx = self._model_entry_ctx()
                    if n_ctx:
                        source = "/v1/models"
                except Exception as e:
                    if self.debug:
                        print(f"[zz:debug] /v1/models ctx failed: {e}", file=sys.stderr)
            if not n_ctx:
                n_ctx = 32768
                source = "default-fallback"
            self._ctx = n_ctx
            self._ctx_source = source
            return self._ctx

    def total_slots(self) -> int | None:
        self.slot_ctx()
        return self._total_slots

    def effective_max_tokens(self, share: int = 1, requested: int | None = None) -> int:
        per_slot = self.slot_ctx() // max(1, share)
        want = int(requested or self.cfg["max_tokens"])
        cap = max(1024, per_slot // 2)
        return min(want, cap)

    def context_chars(self, share: int = 1) -> int:
        if self.cfg.get("context_chars"):
            return max(4000, int(self.cfg["context_chars"]) // max(1, share))
        per_slot = self.slot_ctx() // max(1, share)
        reserve = self.effective_max_tokens(share)
        tokens = max(1024, per_slot - reserve)
        return max(4000, int(tokens * 3.2 * 0.85))

    def _read_stream(
        self,
        resp: httpx.Response,
        on_token: Callable[[str], None] | None = None,
        on_thinking: Callable[[str], None] | None = None,
    ) -> dict:
        ctype = resp.headers.get("Content-Type") or ""
        if "text/event-stream" not in ctype:
            data = json.loads(resp.read().decode(errors="replace"))
            if not isinstance(data, dict) or not data.get("choices"):
                raise LLMError(f"response has no choices: {str(data)[:500]}")
            msg = data["choices"][0].get("message") or {}
            if msg.get("reasoning_content") and on_thinking:
                on_thinking(msg["reasoning_content"])
            if msg.get("content") and on_token:
                on_token(msg["content"])
            return data

        content: list[str] = []
        reasoning: list[str] = []
        calls: dict[int, dict] = {}
        usage: dict = {}
        finish: str | None = None

        for raw in resp.iter_lines():
            if self._abort_flag.is_set():
                raise LLMCancelled("cancelled")
            line = raw.strip()
            if not line:
                continue
            if line.startswith("error:"):
                raise LLMError(f"server error: {line[6:].strip()[:500]}")
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                break
            chunk = json.loads(payload)
            if chunk.get("error"):
                raise LLMError(f"server error: {str(chunk['error'])[:500]}")
            usage = chunk.get("usage") or usage
            for choice in chunk.get("choices") or []:
                delta = choice.get("delta") or {}
                rc = delta.get("reasoning_content") or ""
                if rc:
                    reasoning.append(rc)
                    if on_thinking:
                        on_thinking(rc)
                txt = delta.get("content") or ""
                if txt:
                    content.append(txt)
                    if on_token:
                        on_token(txt)
                for tc in delta.get("tool_calls") or []:
                    call = calls.setdefault(
                        tc.get("index", 0),
                        {"id": None, "type": "function", "function": {"name": "", "arguments": ""}},
                    )
                    call["id"] = tc.get("id") or call["id"]
                    fn = tc.get("function") or {}
                    call["function"]["name"] = fn.get("name") or call["function"]["name"]
                    call["function"]["arguments"] += fn.get("arguments") or ""
                finish = choice.get("finish_reason") or finish

        if self._abort_flag.is_set():
            raise LLMCancelled("cancelled")
        if finish is None:
            raise ConnectionError("stream ended before the completion finished")
        msg = {
            "role": "assistant",
            "content": "".join(content),
            "reasoning_content": "".join(reasoning),
        }
        if calls:
            msg["tool_calls"] = [calls[i] for i in sorted(calls)]
        return {"choices": [{"message": msg, "finish_reason": finish}], "usage": usage}

    def _record_usage(self, model: str, usage: dict | None) -> None:
        with self._usage_lock:
            entry = self.usage_by_model.setdefault(
                model,
                {"calls": 0, "prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            )
            entry["calls"] += 1
            if not isinstance(usage, dict):
                return
            pt = int(usage.get("prompt_tokens") or 0)
            ct = int(usage.get("completion_tokens") or 0)
            tt = int(usage.get("total_tokens") or (pt + ct))
            details = usage.get("prompt_tokens_details") or {}
            cached = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
            entry["prompt_tokens"] += pt
            entry["cached_tokens"] += cached
            entry["completion_tokens"] += ct
            entry["total_tokens"] += tt

    def format_usage_summary(self) -> str:
        if not self.usage_by_model:
            return ""
        w = max([len(m) for m in self.usage_by_model] + [18])
        lines = [
            "Session token usage:",
            f"  {'Model':<{w}}  {'Calls':>5}  {'Input (Cached)':>18}  {'Output':>9}  {'Total':>10}",
        ]
        tot = {"calls": 0, "prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        for model, u in self.usage_by_model.items():
            for k in tot:
                tot[k] += u[k]
            inp = f"{u['prompt_tokens']:,} ({u['cached_tokens']:,})"
            lines.append(
                f"  {model:<{w}}  {u['calls']:>5}  {inp:>18}  {u['completion_tokens']:>9,}  {u['total_tokens']:>10,}"
            )
        if len(self.usage_by_model) > 1:
            inp = f"{tot['prompt_tokens']:,} ({tot['cached_tokens']:,})"
            lines.append(
                f"  {'Total':<{w}}  {tot['calls']:>5}  {inp:>18}  {tot['completion_tokens']:>9,}  {tot['total_tokens']:>10,}"
            )
        return "\n".join(lines)

    def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        retries: int = 2,
        on_token: Callable[[str], None] | None = None,
        on_thinking: Callable[[str], None] | None = None,
        think: bool | None = None,
    ) -> dict:
        self._abort_flag.clear()
        body: dict = {
            "model": self.cfg["model"],
            "messages": messages,
            "temperature": self.cfg["temperature"] if temperature is None else temperature,
            "top_p": self.cfg["top_p"],
            "max_tokens": max_tokens or self.effective_max_tokens(),
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        body.update(self.cfg.get("extra_body") or {})
        if think is not None:
            kw = dict(body.get("chat_template_kwargs") or {})
            kw["enable_thinking"] = bool(think)
            body["chat_template_kwargs"] = kw

        if self.debug:
            print(
                f"[zz:debug] POST {self.base}/chat/completions model={body['model']} msgs={len(messages)} tools={len(tools or [])}",
                file=sys.stderr,
            )

        last = "request failed"
        for attempt in range(retries + 1):
            if self._abort_flag.is_set():
                raise LLMCancelled("cancelled")
            try:
                with self._client.stream(
                    "POST", self.base + "/chat/completions", headers=self._headers(), json=body
                ) as resp:
                    with self._resp_lock:
                        self._active_resps.add(resp)
                    try:
                        if resp.status_code >= 400:
                            detail = resp.read().decode(errors="replace")[:2000]
                            last = f"HTTP {resp.status_code}: {detail}"
                            if resp.status_code != 429 and resp.status_code < 500:
                                raise LLMError(last)
                        else:
                            result = self._read_stream(resp, on_token=on_token, on_thinking=on_thinking)
                            self._record_usage(body["model"], result.get("usage"))
                            return result
                    finally:
                        with self._resp_lock:
                            self._active_resps.discard(resp)
            except LLMCancelled:
                raise
            except LLMError:
                raise
            except httpx.ReadTimeout as e:
                raise LLMError(f"no data from server for {self.cfg['timeout']}s (timed out)") from e
            except httpx.HTTPError as e:
                if self._abort_flag.is_set():
                    raise LLMCancelled("cancelled") from e
                last = f"{type(e).__name__}: {e}"
            except (OSError, ValueError, ConnectionError) as e:
                if self._abort_flag.is_set():
                    raise LLMCancelled("cancelled") from e
                last = f"{type(e).__name__}: {e}"

            if attempt < retries:
                time.sleep(2 * (attempt + 1))

        raise LLMError(last)
