"""Configuration and API key discovery for zz."""
from __future__ import annotations

import json
import os
from pathlib import Path

ZZ_HOME = Path(os.environ.get("ZZ_HOME") or (Path.home() / ".gemini" / "config" / "zz"))
AGENT_HOME = Path(os.environ.get("GEMMA_HOME") or (Path.home() / ".gemini" / "config" / "gemma-agent"))
CLAUDE_HOME = Path.home() / ".claude" / "gemma-agent"

DEFAULTS = {
    "base_url": "https://ops101.org/roberto/v1",
    "model": "gemma-4-31b-it",
    "temperature": 0.3,
    "review_temperature": 0.7,
    "top_p": 0.95,
    "max_tokens": 16384,
    "parallel": 2,
    "timeout": 3600,
    "spill_bytes": 32768,
    "max_steps": 30,
    "context_chars": 0,
    "diff_tool": "",
    "review_guides": [],
    "extra_body": {},
    "mcpServers": {},
}


def candidate_dirs() -> list[Path]:
    dirs: list[Path] = []
    for d in (ZZ_HOME, AGENT_HOME, CLAUDE_HOME):
        if d not in dirs:
            dirs.append(d)
    return dirs


def sessions_dir() -> Path:
    d = ZZ_HOME / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    return d


def history_file() -> Path:
    ZZ_HOME.mkdir(parents=True, exist_ok=True)
    return ZZ_HOME / "history"


def load_config(path: Path | None = None) -> dict:
    cfg = {
        **DEFAULTS,
        "review_guides": list(DEFAULTS["review_guides"]),
        "extra_body": dict(DEFAULTS["extra_body"]),
        "mcpServers": dict(DEFAULTS["mcpServers"]),
    }
    env_cfg = os.environ.get("ZZ_CONFIG") or os.environ.get("GEMMA_CONFIG")
    cfg_path = path or (Path(env_cfg) if env_cfg else None)
    if cfg_path is None:
        for d in candidate_dirs():
            cand = d / "config.json"
            if cand.exists():
                cfg_path = cand
                break

    if cfg_path and cfg_path.exists():
        user_cfg = json.loads(cfg_path.read_text())
        for dict_key in ("extra_body", "mcpServers"):
            if isinstance(user_cfg.get(dict_key), dict):
                cfg[dict_key] = {**cfg[dict_key], **user_cfg[dict_key]}
        for k, v in user_cfg.items():
            if k not in ("extra_body", "mcpServers"):
                cfg[k] = v

    for env, key in (
        ("ZZ_BASE_URL", "base_url"),
        ("GEMMA_BASE_URL", "base_url"),
        ("ZZ_MODEL", "model"),
        ("GEMMA_MODEL", "model"),
        ("ZZ_DIFF", "diff_tool"),
    ):
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    if os.environ.get("GEMMA_PARALLEL"):
        cfg["parallel"] = int(os.environ["GEMMA_PARALLEL"])

    api_key = os.environ.get("ZZ_API_KEY") or os.environ.get("GEMMA_API_KEY") or cfg.get("api_key")
    if not api_key:
        for d in candidate_dirs():
            kf = d / "api_key"
            if kf.exists():
                val = kf.read_text().strip()
                if val:
                    api_key = val
                    break
    cfg["api_key"] = api_key
    return cfg
