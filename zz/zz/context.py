"""Hierarchical AGENTS.md/GEMINI.md rules, SKILL.md discovery, and auto-compact trigger."""
from __future__ import annotations

import re
from pathlib import Path

DEFAULT_GEMINI_DIR = Path.home() / ".gemini" / "config"
RULE_FILENAMES = ("AGENTS.md", "GEMINI.md")
SKILL_DIRS = (".agents/skills", ".agent/skills", ".gemini/skills")


def _ancestors_to_repo_root(cwd: Path) -> list[Path]:
    """Return [repo_root, ..., cwd] (or [cwd] if not inside a git repo)."""
    cur = cwd.resolve()
    chain: list[Path] = []
    while True:
        chain.append(cur)
        if (cur / ".git").exists() or cur.parent == cur:
            break
        cur = cur.parent
    if not (chain[-1] / ".git").exists():
        return [cwd.resolve()]
    return list(reversed(chain))


def load_instructions(
    cwd: Path | str,
    global_dir: Path | None = None,
    max_chars: int = 24000,
) -> list[tuple[Path, str]]:
    """Collect global + ancestor AGENTS.md / GEMINI.md files (deduplicated, bounded)."""
    gdir = global_dir if global_dir is not None else DEFAULT_GEMINI_DIR
    search_dirs: list[Path] = []
    if gdir and gdir.exists():
        search_dirs.append(gdir)
    search_dirs.extend(_ancestors_to_repo_root(Path(cwd)))

    seen: set[Path] = set()
    loaded: list[tuple[Path, str]] = []
    used = 0

    for d in search_dirs:
        for fname in RULE_FILENAMES:
            p = d / fname
            if not p.is_file():
                continue
            rp = p.resolve()
            if rp in seen:
                continue
            seen.add(rp)
            txt = p.read_text(errors="replace").strip()
            if not txt:
                continue
            if used + len(txt) > max_chars:
                rem = max(0, max_chars - used)
                if rem > 200:
                    loaded.append((rp, txt[:rem] + "\n... [instructions truncated to fit budget]"))
                return loaded
            loaded.append((rp, txt))
            used += len(txt)
    return loaded


def parse_skill_frontmatter(text: str) -> tuple[str, str]:
    """Extract (name, description) from YAML frontmatter without PyYAML."""
    m = re.match(r"^---\s*\n(.*?)\n---\s*(?:\n|$)", text, re.S)
    if not m:
        return "", ""
    lines = m.group(1).splitlines()
    data: dict[str, str] = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        kv = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if not kv:
            i += 1
            continue
        key, val = kv.group(1), kv.group(2).strip()
        if val in (">", ">-", "|", "|-"):
            block: list[str] = []
            i += 1
            while i < len(lines) and (lines[i].startswith((" ", "\t")) or not lines[i].strip()):
                if lines[i].strip():
                    block.append(lines[i].strip())
                i += 1
            data[key] = " ".join(block)
            continue
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            val = val[1:-1]
        data[key] = val
        i += 1
    return data.get("name", "").strip(), data.get("description", "").strip()


def discover_skills(cwd: Path | str, global_dir: Path | None = None) -> list[dict]:
    """Discover SKILL.md metadata (name, description, path); workspace overrides global."""
    gdir = global_dir if global_dir is not None else DEFAULT_GEMINI_DIR
    skill_roots: list[Path] = []
    if gdir:
        skill_roots.append(gdir / "skills")
    for d in _ancestors_to_repo_root(Path(cwd)):
        for rel in SKILL_DIRS:
            skill_roots.append(d / rel)

    by_name: dict[str, dict] = {}
    for root in skill_roots:
        if not root.is_dir():
            continue
        for entry in sorted(root.iterdir()):
            skill_md = entry / "SKILL.md" if entry.is_dir() else None
            if not skill_md or not skill_md.is_file():
                continue
            rp = skill_md.resolve()
            name, desc = parse_skill_frontmatter(skill_md.read_text(errors="replace"))
            name = name or entry.name
            if not desc:
                continue
            by_name[name] = {"name": name, "description": desc, "path": str(rp)}
    return list(by_name.values())


def format_context_block(cwd: Path | str, global_dir: Path | None = None) -> str:
    sections: list[str] = []
    rules = load_instructions(cwd, global_dir=global_dir)
    if rules:
        parts = [f"## Instructions ({p})\n{txt}" for p, txt in rules]
        sections.append("# Project & Global Instructions\n\n" + "\n\n".join(parts))

    skills = discover_skills(cwd, global_dir=global_dir)
    if skills:
        lines = [
            "# Available Skills (Progressive Disclosure)",
            "Only names and descriptions are shown below. When a task matches a skill, call read_file on its SKILL.md path first.",
        ]
        for sk in skills:
            lines.append(f"- **{sk['name']}** (`{sk['path']}`): {sk['description']}")
        sections.append("\n".join(lines))

    return "\n\n".join(sections)


def should_auto_compact(last_prompt_tokens: int, n_ctx: int, num_messages: int, threshold: float = 0.85) -> bool:
    return num_messages > 5 and n_ctx > 0 and last_prompt_tokens > int(n_ctx * threshold)
