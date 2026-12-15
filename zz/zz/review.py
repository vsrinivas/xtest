"""Goldfish multi-lens code/plan review, semantic search (--fnptr), and code describe."""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import math
import re
import shlex
import subprocess
import sys
from pathlib import Path

from .llm import LLMError, LLM, strip_thinking
from .tools import AgentTurnRunner, Workspace, read_only_specs

DESCRIBE_TASK = """Explain the following code for an engineer who needs to modify it.
Cover: purpose; main entry points and data flow; key data structures and invariants;
locking/concurrency and error-handling conventions; non-obvious behaviour and gotchas;
who calls it (grep for callers). Cite file:line for every claim.

Target: {target}
{extra}"""

SEARCH_SYSTEM = """You are a fast, precise codebase scout for a senior engineer.
Your job is to locate the most relevant code for a natural-language query or resolve indirect
C function-pointer / ops-struct targets, and return a CONCISE, verified index of candidates.

Strategy:
- Start with targeted `grep` (use `include` globs like `*.c`/`*.h` and stay inside preferred scopes
  when given).
- Read only small windows (40-120 lines) around hits; never dump whole huge files.
- For C function pointers / ops structs (e.g. `ops->foo`, `struct bar_ops.foo`):
  1. Locate the struct definition to confirm the field name and signature.
  2. Grep for designated initializers (`\\.<field>\\s*=`), runtime assignments (`(->|\\.)<field>\\s*=`),
     `static_call_update`, or ops-defining macros.
  3. Disambiguate by checking the enclosing struct type / registration site so unrelated structs
     sharing common field names (like `.open`, `.read`, `.release`, `.flush`) are excluded.
  4. Locate the actual definition (`file`, `start_line`, `end_line`) of each resolved target function
     and note which ops instance / condition / subsystem binds it.

Project root: {root}
{scope_note}

Output: your final answer must be ONLY a JSON object (no prose outside JSON, no markdown fence needed):
{{
  "summary": "2-4 sentences explaining how the pieces connect / call flow",
  "candidates": [
    {{
      "file": "relative/path.c",
      "start_line": 100,
      "end_line": 140,
      "symbol": "func_or_struct_name",
      "role": "definition|ops-table|registration|caller|arch-hook|fnptr-target|type",
      "binding": "optional: ops struct instance / condition (e.g. vmx_x86_ops, Intel VMX)",
      "confidence": "high|medium|inferred",
      "why": "1-2 sentences on why this answers the query"
    }}
  ],
  "gaps": ["optional short notes on unchecked paths, other arches, or ambiguities"]
}}
Return at most {top} ranked candidates. Every file, line range, and symbol must be observed directly via tools."""

LENSES = {
    "correctness": "Logic errors: wrong conditions, off-by-one, inverted checks, wrong variable, integer "
    "overflow/truncation/sign issues, unhandled edge cases (empty, null, max size), broken "
    "invariants, behaviour that contradicts names/comments.",
    "error-handling": "Error and cleanup paths: leaks (memory, fds, refcounts, locks) on early return, missing "
    "error checks, errors swallowed or wrongly propagated, partial state left after failure, "
    "double free / use-after-free on unwind.",
    "concurrency": "Races, missing/incorrect locking, lock ordering/deadlock, sleeping in atomic context, "
    "missing memory barriers/READ_ONCE-style accesses, TOCTOU, unsafe shared state, async "
    "lifetime issues.",
    "security": "Untrusted input reaching sensitive sinks: bounds checks, injection, path traversal, integer "
    "overflow in size computations, info leaks (uninitialised memory to user), privilege/permission "
    "checks, secrets in code/logs, unsafe deserialisation.",
    "api-contract": "Interfaces: do callers (grep for them!) still satisfy changed preconditions? Changed return "
    "values/semantics, ABI/API/compat breaks, config/flag defaults, documentation or comments "
    "now stale, missing updates at other call sites.",
    "kernel-c": "C and Linux kernel specifics: ERR_PTR/IS_ERR/NULL confusion, GFP_ATOMIC vs sleeping in atomic/RCU/"
    "spinlock context, lockdep/irqsave ordering, RCU grace-period & refcount lifetimes, goto unwind "
    "ordering/double-free/UAF, integer promotion/signedness/size_t truncation, copy_from_user/TOCTOU/"
    "struct padding info-leaks, READ_ONCE/WRITE_ONCE/memory barriers, UAPI/ABI compat.",
    "tests": "Testing gaps: which new behaviours/edge cases/error paths are untested? Tests that cannot fail, "
    "assert the wrong thing, or are flaky. Suggest concrete test cases.",
    "performance": "Algorithmic complexity regressions, work in hot paths, unnecessary allocation/copies, "
    "N+1 calls, unbounded growth, blocking I/O where it hurts.",
    "simplicity": "Unneeded complexity, duplicated logic that already exists in the codebase (grep for helpers), "
    "dead code, confusing naming, abstractions with one user. Only flag what clearly matters.",
    "zoom-out": "Step back: does the change actually achieve its stated intent end-to-end? Missing pieces "
    "(other code paths, platforms, configs, docs, migrations)? Is there a simpler or more robust "
    "approach? What unstated assumptions does it rely on?",
    "comprehension": "You have NO tools and NO background. Using only the text given, explain in 3-5 sentences "
    "what this change does and why. Then list every place you could not understand without "
    "outside knowledge or where intent is ambiguous: these are findings (missing comments, "
    "unclear names, undocumented assumptions).",
    "assumptions": "Unstated or fragile assumptions in the plan/design: what preconditions about the codebase, "
    "callers, concurrency model, hardware, or environment could be false? Verify against the repo.",
    "failure-modes": "How can this design fail in practice? Crash/restart, partial failure, resource exhaustion, "
    "error propagation, race conditions, rollback/migration hazards.",
    "edge-cases": "Boundary conditions, empty/max inputs, legacy/compat states, re-entrancy, and interactions with "
    "existing features that the plan overlooks.",
    "missing-pieces": "Gaps between the stated goal and the plan: untouched call sites, config/ABI/doc/test updates, "
    "observability, or lifecycle hooks missing from the design.",
    "scope-creep": "Over-engineering, speculative abstractions, or changes outside the stated goal that add risk "
    "without clear value. Suggest simpler alternatives where warranted.",
}

CODE_LENSES = [
    "correctness",
    "error-handling",
    "concurrency",
    "security",
    "api-contract",
    "kernel-c",
    "tests",
    "performance",
    "simplicity",
    "zoom-out",
    "comprehension",
]

LENS_PRESETS = {
    "default": ["correctness", "error-handling", "concurrency", "security", "api-contract", "zoom-out"],
    "kernel": ["correctness", "error-handling", "concurrency", "security", "api-contract", "kernel-c", "zoom-out"],
    "c": ["correctness", "error-handling", "concurrency", "security", "api-contract", "kernel-c", "zoom-out"],
    "quick": ["correctness", "error-handling", "zoom-out"],
    "plan": ["assumptions", "failure-modes", "edge-cases", "missing-pieces", "scope-creep"],
    "all": CODE_LENSES,
}

REVIEW_SYSTEM = """You are a "goldfish" code/design reviewer: you have no memory of how this change was designed,
so you see it with fresh eyes. You review through ONLY the single lens specified at the end of the user message
and ignore everything outside it. Never agree by default; your job is to find real problems, not to praise.
Do not invent issues: every finding needs concrete evidence (exact quoted code or plan text) and a plausible
failure scenario. Verify with tools (grep callers, read surrounding code, read referenced review guides) before
reporting when you can. If you find nothing real under your lens, return an empty list [].

Project root: {root}

Output: your final answer must be ONLY a JSON array (no prose, no markdown fence needed), each item:
{{"severity": "blocker|major|minor|nit", "file": "path", "line": 123, "title": "short claim",
  "detail": "what is wrong and why", "scenario": "concrete inputs/state -> bad outcome",
  "evidence": "exact quoted code or text", "suggestion": "fix", "confidence": 0.0-1.0}}
blocker = will break/corrupt/crash/exploit in realistic use; major = real bug in a less common path;
minor = edge case or robustness; nit = style/clarity."""

SYNTH_SYSTEM = """You merge review findings from several independent reviewers.
Deduplicate findings that describe the same underlying problem (same root cause, even if worded
differently or at nearby lines). For merged items keep the highest severity, the clearest
description, the union of "lenses", and max confidence; set "votes" to the number of raw findings merged.
Preserve "verified_quote" (true if any merged item had verified_quote=true, false if all had false).
Drop items that are clearly not supported by their own evidence or match a known false-positive rule
from any provided review guide. Do NOT add new findings.
Output ONLY a JSON array of objects with keys:
severity, file, line, title, detail, scenario, evidence, suggestion, confidence, lenses (list), votes (int), verified_quote (bool)."""

VERIFY_SYSTEM = """You are a skeptical code-review verifier. You are given candidate blocker/major findings
from earlier reviewers. Your job is to try to DISPROVE each finding by reading the real code, headers,
macros, and callers with your tools.
Keep a finding ONLY if you confirm the bug is real in the actual codebase. Drop false positives (e.g.
caller already holds the lock, macro handles NULL, invariant already checked, misquoted code).
Project root: {root}
Output ONLY a JSON array of the confirmed findings (same schema as input; you may refine detail/line/evidence)."""

SEV_ORDER = {"blocker": 0, "major": 1, "minor": 2, "nit": 3}
SEV_ALIASES = {"critical": "blocker", "high": "major", "medium": "minor", "low": "nit"}
CONFIDENCE_WORDS = {"high": 0.9, "medium": 0.6, "low": 0.3}


def _log(msg: str) -> None:
    print(f"[zz] {msg}", file=sys.stderr, flush=True)


def extract_json(text: str, expect: type):
    open_c, close_c = ("[", "]") if expect is list else ("{", "}")
    text = strip_thinking(text)
    m = re.search(rf"```(?:json)?\s*({re.escape(open_c)}.*?{re.escape(close_c)})\s*```", text, re.S)
    cand = m.group(1) if m else text
    try:
        v = json.loads(cand)
        return v if isinstance(v, expect) else None
    except ValueError:
        pass
    s, e = cand.find(open_c), cand.rfind(close_c)
    if s != -1 and e > s:
        try:
            v = json.loads(cand[s : e + 1])
            return v if isinstance(v, expect) else None
        except ValueError:
            return None
    return None


def _number(value) -> float | None:
    try:
        n = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if math.isfinite(n) else None


def normalize_findings(items) -> list[dict]:
    out: list[dict] = []
    for raw in items if isinstance(items, list) else []:
        if not isinstance(raw, dict):
            continue
        f = dict(raw)
        sev = str(f.get("severity") or "").strip().lower()
        sev = SEV_ALIASES.get(sev, sev)
        f["severity"] = sev if sev in SEV_ORDER else "major"
        for k in ("file", "title", "detail", "scenario", "evidence", "suggestion"):
            v = f.get(k)
            f[k] = "" if v is None else v if isinstance(v, str) else json.dumps(v)
        line = _number(f.get("line"))
        f["line"] = int(line) if line is not None and line > 0 else "?"
        conf = _number(f.get("confidence"))
        if conf is None:
            conf = CONFIDENCE_WORDS.get(str(f.get("confidence")).strip().lower(), 1.0)
        elif 1 < conf <= 100:
            conf /= 100.0
        f["confidence"] = min(1.0, max(0.0, conf))
        votes = _number(f.get("votes"))
        f["votes"] = max(1, int(votes)) if votes is not None else 1
        lenses = f.pop("lenses", None)
        if isinstance(lenses, list) and lenses:
            f["lenses"] = [str(x) for x in lenses]
        f.pop("verified_quote", None)
        out.append(f)
    return out


def verify_evidence(findings: list[dict], ws: Workspace) -> None:
    cache: dict[str, list[str] | None] = {}
    for f in findings:
        fpath = str(f.get("file") or "").strip()
        if not fpath or fpath == "?":
            continue
        if fpath not in cache:
            cache[fpath] = ws.cited_lines(fpath)
        lines = cache[fpath]
        if lines is None:
            f["verified_quote"] = False
            continue
        ev = str(f.get("evidence") or "").strip()
        if not ev:
            continue
        try:
            ln = int(f.get("line") or 0)
        except (TypeError, ValueError):
            ln = 0
        lo = max(0, ln - 15) if ln > 0 else 0
        hi = min(len(lines), ln + 15) if ln > 0 else len(lines)
        window = re.sub(r"\s+", " ", "\n".join(lines[lo:hi]))
        ev_lines = [re.sub(r"^\s*(?:\d+\s*[\t:|])?[+-]?\s*", "", l) for l in ev.splitlines() if l.strip()]
        needle = re.sub(r"\s+", " ", " ".join(ev_lines)).strip()
        if needle and len(needle) >= 8:
            f["verified_quote"] = needle in window or (ln > 0 and needle in re.sub(r"\s+", " ", "\n".join(lines)))


def verify_search_candidates(candidates: list[dict], ws: Workspace) -> None:
    cache: dict[str, list[str] | None] = {}
    for c in candidates:
        fpath = str(c.get("file") or "").strip()
        if not fpath:
            c["verified"] = False
            continue
        if fpath not in cache:
            cache[fpath] = ws.cited_lines(fpath)
        lines = cache[fpath]
        if lines is None:
            c["verified"] = False
            continue
        n = len(lines)
        try:
            a = max(1, min(int(c.get("start_line") or 1), n))
            b = max(a, min(int(c.get("end_line") or a), n))
        except (TypeError, ValueError):
            a, b = 1, min(n, 40)
        c["start_line"], c["end_line"] = a, b
        sym = str(c.get("symbol") or "").strip()
        if sym:
            lo, hi = max(0, a - 6), min(n, b + 5)
            window = "\n".join(lines[lo:hi])
            if sym in window:
                c["verified"] = True
            else:
                enclosing = "\n".join(lines[max(0, a - 120) : hi])
                c["verified"] = sym in enclosing
        else:
            c["verified"] = True


def embed_files(specs: list[str] | None, root: Path) -> str:
    out: list[str] = []
    for s in specs or []:
        m = re.match(r"^(.*?):(\d+)-(\d+)$", s)
        path, a, b = (m.group(1), int(m.group(2)), int(m.group(3))) if m else (s, None, None)
        p = Path(path).expanduser()
        if not p.is_absolute():
            p = root / p
        lines = p.read_text(errors="replace").splitlines()
        a = max(1, a or 1)
        b = min(b or len(lines), len(lines))
        body = "\n".join(f"{i:6}\t{lines[i - 1]}" for i in range(a, b + 1))
        out.append(f"### {path} (lines {a}-{b} of {len(lines)})\n```\n{body}\n```")
    return "\n\n".join(out)


def load_guides(paths: list[str], root: Path) -> str:
    blocks: list[str] = []
    for raw in paths or []:
        p = Path(raw).expanduser()
        if not p.is_absolute():
            p = (root / p).resolve()
        else:
            p = p.resolve()
        if p.is_dir():
            for f in sorted(p.glob("*.md")):
                blocks.append(f"### Guide: {f.name} ({f})\n{f.read_text(errors='replace').strip()}")
        elif p.is_file():
            blocks.append(f"### Guide: {p.name} ({p})\n{p.read_text(errors='replace').strip()}")
        else:
            raise ValueError(f"review guide not found: {raw}")
    return "\n\n".join(blocks)


def git_diff_with_context(root: Path, rng: list[str], budget: int, mode: str = "auto") -> str:
    if mode == "function":
        attempts = [["-W"]]
    elif mode == "minimal":
        attempts = [["-U3"]]
    elif mode.isdigit():
        attempts = [[f"-U{mode}"]]
    else:
        attempts = [["-W"], ["-U15"], ["-U3"]]
    last = ""
    for flags in attempts:
        try:
            r = subprocess.run(
                ["git", "diff", "--no-ext-diff", "--no-textconv", *flags, *rng],
                cwd=root,
                capture_output=True,
                text=True,
                check=True,
            )
        except subprocess.CalledProcessError as e:
            raise RuntimeError(f"git diff failed: {e.stderr.strip() or e}")
        last = r.stdout
        if len(last) <= budget or flags == attempts[-1]:
            return last
    return last


def git_commit_messages(root: Path, rng: list[str]) -> str:
    refs = [a for a in rng if not a.startswith("-")]
    if not refs:
        return ""
    rev = f"{refs[0]}..HEAD" if len(refs) == 1 and ".." not in refs[0] else " ".join(refs)
    try:
        r = subprocess.run(
            ["git", "log", "--format=commit %H%nAuthor: %an%n%n%B%n---", rev],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()[:12000]
    except Exception:
        pass
    return ""


def split_diff(diff: str, budget: int) -> list[str]:
    if len(diff) <= budget:
        return [diff]
    files = re.split(r"(?m)^(?=diff --git )", diff)
    pieces: list[str] = []
    for f in files:
        if len(f) <= budget:
            pieces.append(f)
            continue
        hunks = re.split(r"(?m)^(?=@@ )", f)
        header, rest = hunks[0], hunks[1:]
        if not rest:
            for i in range(0, len(f), budget):
                pieces.append(f[i : i + budget])
            continue
        cur = header
        for h in rest:
            if cur != header and len(cur) + len(h) > budget:
                pieces.append(cur)
                cur = header
            if len(header) + len(h) > budget:
                if cur != header:
                    pieces.append(cur)
                    cur = header
                step = max(1000, budget - len(header))
                for i in range(0, len(h), step):
                    pieces.append(header + h[i : i + step])
            else:
                cur += h
        if cur != header:
            pieces.append(cur)
    chunks, cur = [], ""
    for p in pieces:
        if cur and len(cur) + len(p) > budget:
            chunks.append(cur)
            cur = ""
        cur += p
    if cur:
        chunks.append(cur)
    return chunks


def render_search(data: dict, query: str, ws: Workspace, show_code: bool = False) -> str:
    lines = [f"# Search: {query}", ""]
    if data.get("summary"):
        lines += [str(data["summary"]).strip(), ""]
    cands = data.get("candidates") or []
    lines += [f"## Candidates ({len(cands)})", ""]
    for i, c in enumerate(cands, 1):
        loc = f"{c.get('file', '?')}:{c.get('start_line', '?')}-{c.get('end_line', '?')}"
        sym = f"`{c['symbol']}` " if c.get("symbol") else ""
        role = c.get("role") or "match"
        conf = c.get("confidence") or ""
        bind = f" via `{c['binding']}`" if c.get("binding") else ""
        unv = " [UNVERIFIED]" if c.get("verified") is False else ""
        meta = f"{role}{bind}" + (f", {conf}" if conf else "")
        lines.append(f"### {i}. {sym}`{loc}` ({meta}){unv}")
        if c.get("why"):
            lines.append(str(c["why"]).strip())
        if show_code and c.get("verified") is not False and c.get("file"):
            flines = ws.cited_lines(str(c["file"]))
            if flines is not None:
                a = max(1, int(c.get("start_line") or 1))
                b = min(len(flines), int(c.get("end_line") or a), a + 79)
                body = "\n".join(f"{ln:6}\t{flines[ln - 1]}" for ln in range(a, b + 1))
                lines += ["```", body, "```"]
        lines.append("")
    gaps = data.get("gaps") or []
    if gaps:
        lines += ["## Gaps / unchecked leads", ""]
        for g in gaps:
            lines.append(f"- {g}")
        lines.append("")
    return "\n".join(lines)


def render_findings(findings: list[dict], status: list[dict], title: str = "Gemma goldfish review") -> str:
    lines = [
        f"# {title}",
        "",
        "## Reviewer status",
        "",
        "| lens | pass | chunk | status | findings |",
        "|---|---|---|---|---|",
    ]
    for s in status:
        lines.append(f"| {s['lens']} | {s['pass']} | {s['chunk']} | {s['status']} | {s.get('n', '-')} |")
    not_run = [s for s in status if s["status"] != "ok"]
    if not_run:
        lines += ["", f"**{len(not_run)} reviewer run(s) did not complete; treat their lenses as NOT reviewed.**"]
    lines += [
        "",
        f"## Findings ({len(findings)})",
        "",
        "_Unverified output from a local model. Check every finding against the code before acting._",
        "",
    ]
    for i, f in enumerate(findings, 1):
        loc = f"{f.get('file', '?')}:{f.get('line', '?')}"
        vq = " [UNVERIFIED QUOTE]" if f.get("verified_quote") is False else ""
        meta = (
            f"lenses={','.join(f.get('lenses') or [f.get('lens', '?')])} "
            f"votes={f.get('votes', 1)} conf={f.get('confidence', '?')}"
        )
        lines += [
            f"### {i}. [{f.get('severity', '?').upper()}] {f.get('title', '')}{vq}",
            f"`{loc}` ({meta})",
            "",
            str(f.get("detail", "")).strip(),
        ]
        if f.get("scenario"):
            lines += ["", f"**Scenario:** {f['scenario']}"]
        if f.get("evidence"):
            lines += ["", "```", str(f["evidence"]).strip(), "```"]
        if f.get("suggestion"):
            lines += ["", f"**Suggestion:** {f['suggestion']}"]
        lines.append("")
    return "\n".join(lines)


def _fnptr_preseed(ws: Workspace, query: str, scopes: list[str]) -> str:
    m = re.search(r"(?:struct\s+)?([A-Za-z_]\w*)\s*(?:\.|->)\s*([A-Za-z_]\w*)", query)
    if not m:
        return ""
    struct_name, field_name = m.group(1), m.group(2)
    sections: list[str] = []
    sdef = ws.grep(rf"\bstruct\s+{re.escape(struct_name)}\s*\{{", path=".", include="*.h", max_results=20)
    if sdef and sdef != "(no matches)":
        sections.append(f"### Pre-search: `struct {struct_name} {{` (headers)\n```\n{sdef[:4000]}\n```")
    search_paths = scopes or ["."]
    init_hits, assign_hits = [], []
    for sp in search_paths:
        h1 = ws.grep(rf"\.{re.escape(field_name)}\s*=", path=sp, include="*.c,*.h", max_results=60)
        if h1 and h1 != "(no matches)":
            init_hits.append(h1)
        h2 = ws.grep(rf"(?:->|\.)\s*{re.escape(field_name)}\s*=", path=sp, include="*.c", max_results=40)
        if h2 and h2 != "(no matches)":
            assign_hits.append(h2)
    if init_hits:
        sections.append(f"### Pre-search: `.{field_name} =` initializers\n```\n" + "\n".join(init_hits)[:6000] + "\n```")
    if assign_hits:
        joined = "\n".join(assign_hits)
        if joined not in "\n".join(init_hits):
            sections.append(f"### Pre-search: `->{field_name} =` assignments\n```\n{joined[:4000]}\n```")
    return ("\n\n# Fast pre-search hits (verify by reading surrounding code)\n" + "\n\n".join(sections)) if sections else ""


def add_review_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--root", default=".", help="project root")
    p.add_argument("-f", "--file", action="append", help="embed file as context; PATH or PATH:START-END")
    p.add_argument("-o", "--out", help="also write result to file")
    p.add_argument("--git", nargs="?", const="", help="review `git diff [RANGE]`")
    p.add_argument("--staged", action="store_true", help="review staged changes (`git diff --cached`)")
    p.add_argument("--diff", help="diff file, or '-' for stdin")
    p.add_argument("--diff-context", default="auto", help="git diff context: auto, function, minimal, or N")
    p.add_argument("--no-commit-msg", action="store_true", help="do not include git commit messages")
    p.add_argument("--plan", help="plan / design doc / RFC file to review")
    p.add_argument("--guide", action="append", help="review guide/checklist file or dir")
    p.add_argument("--intent", help="one-paragraph statement of what the change should do")
    p.add_argument("--invariants", help="key invariants, locking rules, or non-goals")
    p.add_argument("--preset", choices=sorted(LENS_PRESETS), help="lens preset")
    p.add_argument("--lens", action="append", help=f"lens (repeatable, or 'all'): {', '.join(LENSES)}")
    p.add_argument("--passes", type=int, default=1, help="independent samples per lens")
    p.add_argument("--parallel", type=int, help="parallel reviewer workers")
    p.add_argument("--max-steps", type=int, default=12, help="max tool steps per lens")
    p.add_argument("--temperature", type=float)
    p.add_argument("--no-tools", action="store_true", help="reviewers see only the diff/plan")
    p.add_argument("--no-synth", action="store_true", help="skip synthesis/dedup pass")
    p.add_argument("--verify", action="store_true", help="skeptic pass on blocker/major findings")
    p.add_argument("--min-confidence", type=float, default=0.0)
    p.add_argument("--json", action="store_true")


def add_search_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("query", help="natural-language query or ops-struct field")
    p.add_argument("--root", default=".", help="project root")
    p.add_argument("-f", "--file", action="append", help="embed file as context")
    p.add_argument("-o", "--out", help="also write result to file")
    p.add_argument("--scope", action="append", help="preferred subtree(s) to search first")
    p.add_argument("--fnptr", action="store_true", help="resolve C function-pointer / ops-struct targets")
    p.add_argument("--top", type=int, default=8, help="max ranked candidates (default 8)")
    p.add_argument("--show-code", action="store_true", help="include code slices for verified candidates")
    p.add_argument("--max-steps", type=int, default=15)
    p.add_argument("--temperature", type=float)
    p.add_argument("--json", action="store_true")


def add_describe_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("target", help="file, dir, or symbol to explain")
    p.add_argument("prompt", nargs="?", default="", help="extra focus questions")
    p.add_argument("--root", default=".", help="project root")
    p.add_argument("-f", "--file", action="append", help="embed file as context")
    p.add_argument("-o", "--out", help="also write result to file")
    p.add_argument("--max-steps", type=int, default=20)
    p.add_argument("--temperature", type=float)


def _run_ro_agent(llm: LLM, root: Path, system: str, user: str, max_steps: int, temperature: float | None, share: int = 1) -> str:
    ws = Workspace(root=root, yolo=True, non_interactive=True)
    runner = AgentTurnRunner(
        llm,
        ws,
        max_steps=max_steps,
        specs=read_only_specs(),
        temperature=temperature,
        share=share,
        think=True,
    )
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    res = runner.run_turn(msgs)
    return strip_thinking(res["content"])


def run_describe(llm: LLM, cfg: dict, args: argparse.Namespace, base_cwd: Path | None = None) -> tuple[int, str]:
    root = Path(args.root).expanduser()
    if not root.is_absolute():
        root = ((base_cwd or Path.cwd()) / root).resolve()
    else:
        root = root.resolve()
    ctx = embed_files(args.file, root)
    system = (
        "You are a careful senior software engineer. Use read-only tools (read_file, grep, glob, list_dir) "
        f"to inspect real code under {root} and cite file:line for every claim."
    )
    user = DESCRIBE_TASK.format(target=args.target, extra=args.prompt or "")
    if ctx:
        user += "\n\n# Context\n" + ctx
    text = _run_ro_agent(llm, root, system, user, args.max_steps, args.temperature)
    if args.out:
        Path(args.out).write_text(text)
    return 0, text


def run_search(llm: LLM, cfg: dict, args: argparse.Namespace, base_cwd: Path | None = None) -> tuple[int, str]:
    root = Path(args.root).expanduser()
    if not root.is_absolute():
        root = ((base_cwd or Path.cwd()) / root).resolve()
    else:
        root = root.resolve()
    ws = Workspace(root=root, yolo=True, non_interactive=True)
    ctx = embed_files(args.file, root)
    scopes = args.scope or []
    scope_note = (
        "Preferred implementation search subtrees (pass these as `path` to `grep`/`glob` first; "
        "note that struct/header definitions often live outside these subtrees in `include/` or "
        "`arch/*/include/`): " + ", ".join(scopes)
        if scopes
        else ""
    )
    system = SEARCH_SYSTEM.format(root=root, scope_note=scope_note, top=args.top)
    if args.fnptr:
        user = (
            f"Resolve indirect C function-pointer / ops-struct targets for: {args.query}\n\n"
            "Find the struct definition (if applicable), all matching ops-table initializers or "
            "runtime assignments for this specific struct/subsystem, and the definitions of the target functions."
        )
        user += _fnptr_preseed(ws, args.query, scopes)
    else:
        user = f"Query: {args.query}"
    if ctx:
        user += "\n\n# Context\n" + ctx

    ans = _run_ro_agent(llm, root, system, user, args.max_steps, args.temperature)
    data = extract_json(ans, dict)
    if data is None:
        _log("search: model did not return valid JSON; returning raw answer")
        if args.out:
            Path(args.out).write_text(ans)
        return 3, ans
    found = data.get("candidates")
    cands = [c for c in (found if isinstance(found, list) else []) if isinstance(c, dict)][: args.top]
    gaps = data.get("gaps")
    data["gaps"] = gaps if isinstance(gaps, list) else [gaps] if gaps else []
    verify_search_candidates(cands, ws)
    data["candidates"] = cands
    text = json.dumps(data, indent=1) if args.json else render_search(data, args.query, ws, show_code=args.show_code)
    if args.out:
        Path(args.out).write_text(text)
    return 0, text


def run_review(llm: LLM, cfg: dict, args: argparse.Namespace, base_cwd: Path | None = None) -> tuple[int, str]:
    root = Path(args.root).expanduser()
    if not root.is_absolute():
        root = ((base_cwd or Path.cwd()) / root).resolve()
    else:
        root = root.resolve()
    workers = max(1, args.parallel or int(cfg.get("parallel", 2)))
    diff_budget = int(llm.context_chars(workers) * 0.45)

    commit_log = ""
    if args.staged:
        rng = ["--cached"]
    elif args.git is not None:
        rng = shlex.split(args.git) if args.git else []
    else:
        rng = None

    if rng is not None:
        diff = git_diff_with_context(root, rng, diff_budget, mode=args.diff_context)
        if not args.no_commit_msg:
            commit_log = git_commit_messages(root, rng)
    elif args.diff:
        diff = sys.stdin.read() if args.diff == "-" else Path(args.diff).expanduser().read_text()
    else:
        diff = ""

    material = diff if diff.strip() else ""
    plan_text = ""
    if args.plan:
        p = Path(args.plan).expanduser()
        if not p.is_absolute():
            p = root / p
        plan_text = f"# Plan / design document under review ({args.plan})\n\n{p.read_text(errors='replace')}\n\n"
    files_ctx = embed_files(args.file, root)
    if not material and not files_ctx and not plan_text:
        raise ValueError("nothing to review: pass --git [RANGE], --staged, --diff FILE|-, --plan FILE, and/or -f FILE")

    guide_paths = list(cfg.get("review_guides") or []) + list(args.guide or [])
    guides_ctx = load_guides(guide_paths, root)

    if args.lens == ["all"]:
        lenses = list(CODE_LENSES)
    elif args.lens:
        lenses = list(args.lens)
        if args.preset:
            lenses = list(dict.fromkeys(LENS_PRESETS[args.preset] + lenses))
    elif args.preset:
        lenses = list(LENS_PRESETS[args.preset])
    elif plan_text and not material:
        lenses = list(LENS_PRESETS["plan"])
    else:
        lenses = list(LENS_PRESETS["default"])

    for l in lenses:
        if l not in LENSES:
            raise ValueError(f"unknown lens {l!r}; choose from {', '.join(LENSES)}")

    chunks = split_diff(material, diff_budget) if material else [""]
    intent_parts: list[str] = []
    if args.intent:
        intent_parts.append(f"# Stated intent\n{args.intent}")
    if args.invariants:
        intent_parts.append(f"# Invariants / constraints\n{args.invariants}")
    if commit_log:
        intent_parts.append(f"# Commit message(s)\n```\n{commit_log}\n```")
    intent = ("\n\n".join(intent_parts) + "\n\n") if intent_parts else ""
    guides_block = (f"# Review guides & checklists\n{guides_ctx}\n\n" if guides_ctx else "")
    _log(f"review: {len(lenses)} lenses ({','.join(lenses)}) x {args.passes} passes x {len(chunks)} chunk(s)")

    jobs = [(l, p, c) for l in lenses for p in range(1, args.passes + 1) for c in range(len(chunks))]
    cited_ws = Workspace(root=root, yolo=True, non_interactive=True)
    shared_system = REVIEW_SYSTEM.format(root=root)

    def one(job):
        lens, p, ci = job
        label = f"{lens}#{p}" + (f"/c{ci + 1}" if len(chunks) > 1 else "")
        comprehension = lens == "comprehension"
        user = ""
        if not comprehension:
            user += guides_block + intent
        if plan_text:
            user += plan_text
        if chunks[ci]:
            user += f"# Diff under review (chunk {ci + 1}/{len(chunks)})\n```diff\n{chunks[ci]}\n```\n\n"
        if files_ctx and not comprehension:
            user += "# Additional context files\n" + files_ctx + "\n\n"
        elif files_ctx and comprehension and not chunks[ci]:
            user += "# Files under review\n" + files_ctx + "\n\n"
        user += f"# LENS: {lens}\n{LENSES[lens]}\n\nReview ONLY through the `{lens}` lens. Return the JSON array."

        temp = cfg.get("review_temperature", 0.7) if args.temperature is None else args.temperature
        err = "failed"
        for attempt in (1, 2):
            try:
                ws = Workspace(root=root, yolo=True, non_interactive=True)
                runner = AgentTurnRunner(
                    llm,
                    ws,
                    max_steps=args.max_steps,
                    specs=read_only_specs(),
                    tools_enabled=not comprehension and not args.no_tools,
                    temperature=temp,
                    share=workers,
                    think=True,
                )
                msgs = [{"role": "system", "content": shared_system}, {"role": "user", "content": user}]
                res = runner.run_turn(msgs)
                ans = strip_thinking(res["content"])
                arr = extract_json(ans, list)
                if arr is None:
                    raise ValueError("reviewer did not return a JSON array: " + ans[:300])
                if arr and not any(isinstance(f, dict) for f in arr):
                    raise ValueError("reviewer returned an array without finding objects")
                arr = normalize_findings(arr)
                for f in arr:
                    f["lens"] = lens
                    f["pass"] = p
                _log(f"{label}: {len(arr)} finding(s)")
                return {"lens": lens, "pass": p, "chunk": ci + 1, "status": "ok", "n": len(arr)}, arr
            except Exception as e:
                err = str(e)
                _log(f"{label}: attempt {attempt} failed: {err}")
                if isinstance(e, LLMError):
                    break
        return {"lens": lens, "pass": p, "chunk": ci + 1, "status": "not run: " + err[:80]}, []

    status: list[dict] = []
    raw: list[dict] = []
    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        for st, arr in ex.map(one, jobs):
            status.append(st)
            raw += arr

    verify_evidence(raw, cited_ws)
    findings = raw
    if raw and not args.no_synth:
        synth_user = (guides_block + "\n" if guides_block else "") + json.dumps(raw, indent=1)
        synth_budget = llm.context_chars(1)
        if len(synth_user) > synth_budget:
            synth_user = json.dumps(raw, indent=1)
        if len(synth_user) <= synth_budget:
            try:
                r = llm.chat(
                    [{"role": "system", "content": SYNTH_SYSTEM}, {"role": "user", "content": synth_user}],
                    temperature=0.1,
                    max_tokens=llm.effective_max_tokens(1),
                    think=True,
                )
                merged = normalize_findings(extract_json(r["choices"][0]["message"].get("content") or "", list))
                if merged:
                    findings = merged
            except Exception as e:
                _log(f"synthesis failed ({e}); using raw findings")

    if args.verify and findings and not args.no_tools:
        hi = [f for f in findings if str(f.get("severity", "")).lower() in ("blocker", "major")]
        lo = [f for f in findings if str(f.get("severity", "")).lower() not in ("blocker", "major")]
        if hi:
            try:
                v_user = guides_block + intent + "# Candidate blocker/major findings to verify\n" + json.dumps(hi, indent=1)
                v_ans = _run_ro_agent(
                    llm,
                    root,
                    VERIFY_SYSTEM.format(root=root),
                    v_user,
                    max(10, args.max_steps),
                    0.1,
                    share=1,
                )
                confirmed = extract_json(v_ans, list)
                if confirmed is not None and (not confirmed or normalize_findings(confirmed)):
                    findings = normalize_findings(confirmed) + lo
            except Exception as e:
                _log(f"verify failed ({e}); keeping unverified findings")

    verify_evidence(findings, cited_ws)
    findings = [f for f in findings if f["confidence"] >= args.min_confidence]
    findings.sort(key=lambda f: (SEV_ORDER[f["severity"]], -f["votes"]))
    text = json.dumps({"status": status, "findings": findings}, indent=1) if args.json else render_findings(findings, status)
    if args.out:
        Path(args.out).write_text(text)
    done = sum(s["status"] == "ok" for s in status)
    rc = 0 if done == len(status) else (3 if done else 1)
    return rc, text
