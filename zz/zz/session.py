"""Durable append-only .jsonl + turn-boundary .md sessions with -c/-r resume."""
from __future__ import annotations

import datetime as dt
import json
import re
import uuid
from pathlib import Path

from .config import sessions_dir


def _slugify(text: str, max_len: int = 32) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", (text or "").strip().lower()).strip("-")
    return s[:max_len] or "session"


def sanitize_messages(messages: list[dict]) -> tuple[list[dict], int]:
    """Drop dangling assistant tool_calls lacking matching tool replies."""
    cleaned: list[dict] = []
    dropped = 0
    i = 0
    while i < len(messages):
        m = messages[i]
        if m.get("role") == "assistant" and m.get("tool_calls"):
            need_ids = {tc.get("id") for tc in m["tool_calls"] if tc.get("id")}
            j = i + 1
            got_ids: set[str] = set()
            tool_msgs: list[dict] = []
            while j < len(messages) and messages[j].get("role") == "tool":
                tool_msgs.append(messages[j])
                if messages[j].get("tool_call_id"):
                    got_ids.add(messages[j]["tool_call_id"])
                j += 1
            if need_ids and not need_ids.issubset(got_ids):
                dropped += 1 + len(tool_msgs)
                i = j
                continue
            cleaned.append(m)
            cleaned.extend(tool_msgs)
            i = j
            continue
        cleaned.append(m)
        i += 1
    return cleaned, dropped


class Session:
    def __init__(
        self,
        session_id: str,
        cwd: str,
        model: str,
        created_at: str | None = None,
        base_dir: Path | None = None,
    ):
        self.session_id = session_id
        self.cwd = cwd
        self.model = model
        self.created_at = created_at or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.base_dir = base_dir or sessions_dir()
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.jsonl_path = self.base_dir / f"{session_id}.jsonl"
        self.md_path = self.base_dir / f"{session_id}.md"
        self.scratch_dir = self.base_dir / f"{session_id}_scratch"
        self.always_allowed: set[str] = set()
        self.messages: list[dict] = []
        self._header_written = self.jsonl_path.exists()

    @classmethod
    def create(cls, cwd: str, model: str, label: str = "", base_dir: Path | None = None) -> "Session":
        ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
        suffix = _slugify(label) if label else uuid.uuid4().hex[:6]
        sess = cls(f"{ts}_{suffix}", cwd=cwd, model=model, base_dir=base_dir)
        sess.write_header()
        return sess

    def write_header(self) -> None:
        if self._header_written:
            return
        rec = {
            "kind": "meta",
            "id": self.session_id,
            "cwd": self.cwd,
            "model": self.model,
            "created_at": self.created_at,
        }
        with open(self.jsonl_path, "a") as f:
            f.write(json.dumps(rec) + "\n")
            f.flush()
        self._header_written = True

    def append_event(self, kind: str, data: dict) -> None:
        self.write_header()
        rec = {"t": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "kind": kind, "data": data}
        with open(self.jsonl_path, "a") as f:
            f.write(json.dumps(rec) + "\n")
            f.flush()

    def record_always_allow(self, tool_name: str) -> None:
        if tool_name not in self.always_allowed:
            self.always_allowed.add(tool_name)
            self.append_event("allow", {"tool": tool_name})

    def render_md(self, out_path: Path | None = None) -> Path:
        target = out_path or self.md_path
        user_turns = sum(1 for m in self.messages if m.get("role") == "user")
        lines = [
            "---",
            f"id: {self.session_id}",
            f"cwd: {self.cwd}",
            f"model: {self.model}",
            f"created_at: {self.created_at}",
            f"turns: {user_turns}",
            "---",
            "",
            f"# Session `{self.session_id}`",
            "",
        ]
        for m in self.messages:
            role = m.get("role")
            if role == "system":
                continue
            if role == "user":
                lines += ["## User", "", m.get("content") or "", ""]
            elif role == "assistant":
                content = (m.get("content") or "").strip()
                tcs = m.get("tool_calls") or []
                if content:
                    lines += ["## Assistant", "", content, ""]
                if tcs:
                    if not content:
                        lines += ["## Assistant (tool calls)", ""]
                    for tc in tcs:
                        fn = tc.get("function") or {}
                        lines += [
                            "<details>",
                            f"<summary>Tool call: <code>{fn.get('name', '')}</code></summary>",
                            "",
                            "```json",
                            str(fn.get("arguments") or "{}"),
                            "```",
                            "</details>",
                            "",
                        ]
            elif role == "tool":
                out = m.get("content") or ""
                lines += [
                    "<details>",
                    f"<summary>Tool result ({m.get('tool_call_id', '')})</summary>",
                    "",
                    "```text",
                    out[:4000] + ("\n... [truncated in md]" if len(out) > 4000 else ""),
                    "```",
                    "</details>",
                    "",
                ]
        target.write_text("\n".join(lines))
        return target

    @classmethod
    def load(cls, jsonl_path: Path) -> tuple["Session", int]:
        raw_lines = jsonl_path.read_text(errors="replace").splitlines()
        meta: dict = {}
        msgs: list[dict] = []
        allowed: set[str] = set()
        truncated = 0

        for idx, line in enumerate(raw_lines):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                if idx == len(raw_lines) - 1:
                    truncated += 1
                    break
                continue
            kind = rec.get("kind")
            if kind == "meta":
                meta = rec
            elif kind == "message":
                msgs.append(rec["data"])
            elif kind == "allow":
                t = (rec.get("data") or {}).get("tool")
                if t:
                    allowed.add(t)
            elif kind == "replace_messages":
                msgs = list((rec.get("data") or {}).get("messages") or [])

        sess_id = meta.get("id") or jsonl_path.stem
        sess = cls(
            session_id=sess_id,
            cwd=meta.get("cwd") or "",
            model=meta.get("model") or "",
            created_at=meta.get("created_at"),
            base_dir=jsonl_path.parent,
        )
        cleaned, dropped = sanitize_messages(msgs)
        sess.messages = cleaned
        sess.always_allowed = allowed
        return sess, truncated + dropped


def list_sessions(cwd: str | None = None, base_dir: Path | None = None) -> list[dict]:
    sdir = base_dir or sessions_dir()
    if not sdir.exists():
        return []
    items: list[dict] = []
    for p in sorted(sdir.glob("*.jsonl"), key=lambda x: x.stat().st_mtime, reverse=True):
        meta = {}
        turns = 0
        preview = ""
        try:
            for line in p.read_text(errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    break
                if rec.get("kind") == "meta":
                    meta = rec
                elif rec.get("kind") == "message":
                    msg = rec.get("data") or {}
                    if msg.get("role") == "user":
                        turns += 1
                        if not preview:
                            preview = (msg.get("content") or "").strip().splitlines()[0][:60]
        except OSError:
            continue
        scwd = meta.get("cwd") or ""
        if cwd and scwd and scwd != cwd:
            continue
        items.append(
            {
                "id": meta.get("id") or p.stem,
                "path": p,
                "cwd": scwd,
                "model": meta.get("model") or "",
                "created_at": meta.get("created_at") or "",
                "turns": turns,
                "preview": preview,
            }
        )
    return items


def find_session(query: str, base_dir: Path | None = None) -> Path | None:
    sdir = base_dir or sessions_dir()
    all_s = list_sessions(cwd=None, base_dir=sdir)
    for item in all_s:
        if item["id"] == query:
            return item["path"]
    for item in all_s:
        if query in item["id"]:
            return item["path"]
    return None
