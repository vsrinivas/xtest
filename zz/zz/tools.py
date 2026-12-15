"""Repo tools, [y/n/a] diff confirmation, output spilling, and agent turn loop."""
from __future__ import annotations

import difflib
import fnmatch
import json
import os
import re
import selectors
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

from .llm import LLMCancelled, LLM

SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".tox",
    ".mypy_cache",
    "target",
    "dist",
}

MAX_READ_BYTES = 2 * 1024 * 1024  # 2 MB cap for subprocess stdout
READ_DEFAULT_LINES = 1000
READ_MAX_CHARS = 65536


def fn_schema(name: str, desc: str, props: dict, required: list[str]) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": desc,
            "parameters": {"type": "object", "properties": props, "required": required},
        },
    }


def read_only_specs() -> list[dict]:
    s, i, b = {"type": "string"}, {"type": "integer"}, {"type": "boolean"}
    return [
        fn_schema(
            "read_file",
            "Read a text file with line numbers (up to 1000 lines / 64 KB per call by default).",
            {"path": s, "start_line": i, "end_line": i},
            ["path"],
        ),
        fn_schema("list_dir", "List a directory (depth 1-4).", {"path": s, "depth": i}, []),
        fn_schema(
            "glob",
            "Find files by glob pattern, e.g. '**/*.c' or 'src/*/foo*.py'.",
            {"pattern": s, "path": s},
            ["pattern"],
        ),
        fn_schema(
            "grep",
            "Search file contents with an extended regex. Returns path:line:text.",
            {
                "pattern": s,
                "path": s,
                "include": {"type": "string", "description": "file glob, e.g. *.c"},
                "ignore_case": b,
                "context": i,
                "max_results": i,
            },
            ["pattern"],
        ),
    ]


def tool_specs() -> list[dict]:
    s, i, b = {"type": "string"}, {"type": "integer"}, {"type": "boolean"}
    return read_only_specs() + [
        fn_schema(
            "write_file",
            "Create or overwrite a file with full content.",
            {"path": s, "content": s},
            ["path", "content"],
        ),
        fn_schema(
            "edit_file",
            "Replace an exact unique string in a file. old_string must match the file content "
            "(without the '  123| ' line-number prefixes shown by read_file).",
            {"path": s, "old_string": s, "new_string": s, "replace_all": b},
            ["path", "old_string", "new_string"],
        ),
        fn_schema(
            "replace_lines",
            "Replace inclusive 1-based line range [start_line, end_line] in a file with new_content. "
            "Prefer this over edit_file for multi-line edits or files with tabs/mixed indentation.",
            {"path": s, "start_line": i, "end_line": i, "new_content": s},
            ["path", "start_line", "end_line", "new_content"],
        ),
        fn_schema(
            "run_command",
            "Run a shell command in the workspace root.",
            {"command": s, "timeout": i},
            ["command"],
        ),
    ]


def _read_bounded(stream, max_bytes: int = MAX_READ_BYTES) -> tuple[str, bool]:
    chunks: list[bytes] = []
    total = 0
    truncated = False
    while True:
        chunk = stream.read(65536)
        if not chunk:
            break
        if total < max_bytes:
            keep = chunk[: max_bytes - total]
            chunks.append(keep)
            total += len(keep)
            if len(keep) < len(chunk):
                truncated = True
        else:
            truncated = True
    return b"".join(chunks).decode(errors="replace"), truncated


def _kill_proc_tree(pid: int) -> None:
    """Kill process group and any child processes that moved to a new process group."""
    pids: list[int] = []

    def _walk(p: int) -> None:
        pids.append(p)
        task_dir = Path(f"/proc/{p}/task")
        try:
            for tid in task_dir.iterdir():
                cf = tid / "children"
                if cf.exists():
                    for tok in cf.read_text().split():
                        if tok.isdigit():
                            _walk(int(tok))
        except OSError:
            pass

    _walk(pid)
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass
    for p in reversed(pids):
        try:
            os.kill(p, signal.SIGKILL)
        except OSError:
            pass


class Workspace:
    def __init__(
        self,
        root: Path,
        scratch_dir: Path | None = None,
        spill_bytes: int = 32768,
        yolo: bool = False,
        read_only: bool = False,
        non_interactive: bool = False,
        always_allowed: set[str] | None = None,
        on_always_allow: Callable[[str], None] | None = None,
        diff_tool: str = "",
        on_exec_start: Callable[[str], None] | None = None,
        on_exec_end: Callable[[], None] | None = None,
        cancel_event: threading.Event | None = None,
    ):
        self.root = root.resolve()
        self.scratch_dir = scratch_dir
        self.spill_bytes = spill_bytes
        self.yolo = yolo
        self.read_only = read_only
        self.non_interactive = non_interactive
        self.always_allowed: set[str] = set(always_allowed or ())
        self.on_always_allow = on_always_allow
        self.diff_tool = diff_tool
        self.on_exec_start = on_exec_start
        self.on_exec_end = on_exec_end
        self._cancel = cancel_event or threading.Event()
        self._spill_counter = 0
        self._active_proc: subprocess.Popen | None = None

    def abort_proc(self) -> None:
        self._cancel.set()
        proc = self._active_proc
        if proc is not None:
            _kill_proc_tree(proc.pid)

    def resolve(self, p: str) -> Path:
        path = Path(p).expanduser()
        if not path.is_absolute():
            path = self.root / path
        return path.resolve()

    def rel(self, p: Path) -> str:
        try:
            return str(p.relative_to(self.root))
        except ValueError:
            return str(p)

    def cited_lines(self, p: str) -> list[str] | None:
        try:
            path = self.resolve(p)
            return path.read_text(errors="replace").splitlines() if path.is_file() else None
        except (ValueError, OSError, RuntimeError):
            return None

    def spill_if_large(self, s: str) -> str:
        if len(s) <= self.spill_bytes:
            return s
        head = s[:4000]
        tail = s[-2000:]
        if self.scratch_dir is not None:
            self.scratch_dir.mkdir(parents=True, exist_ok=True)
            self._spill_counter += 1
            f = self.scratch_dir / f"tool_{self._spill_counter:04d}.txt"
            f.write_text(s)
            return (
                f"{head}\n\n... [output spilled ({len(s)} chars) to {f}; "
                f"use read_file(path={str(f)!r}, start_line=..., end_line=...) to inspect] ...\n\n{tail}"
            )
        return f"{head}\n\n... [truncated {len(s) - 6000} chars; narrow query] ...\n\n{tail}"

    def open_diff_tool(
        self,
        old_text: str,
        new_text: str,
        filename: str,
        tool_override: str = "",
    ) -> None:
        safe_name = Path(filename).name or "file.txt"
        tool = (
            tool_override
            or self.diff_tool
            or os.environ.get("ZZ_DIFF")
            or os.environ.get("DIFFPROG")
            or ""
        ).strip()
        with tempfile.TemporaryDirectory(prefix="zz_diff_") as tmp:
            old_p = Path(tmp) / f"old_{safe_name}"
            new_p = Path(tmp) / f"new_{safe_name}"
            old_p.write_text(old_text)
            new_p.write_text(new_text)
            if tool:
                cmd = [*shlex.split(tool), str(old_p), str(new_p)]
                subprocess.run(cmd)
                return
            if shutil.which("vimdiff"):
                subprocess.run(["vimdiff", str(old_p), str(new_p)])
                return
            diff_res = subprocess.run(
                ["diff", "-u", str(old_p), str(new_p)],
                capture_output=True,
                text=True,
            )
            pager = os.environ.get("PAGER") or ("less -R" if shutil.which("less") else "")
            if pager:
                subprocess.run(shlex.split(pager), input=diff_res.stdout, text=True)
            else:
                print(diff_res.stdout, file=sys.stderr)

    def _confirm(
        self,
        tool_name: str,
        preview: str,
        diff_pair: tuple[str, str, str] | None = None,
    ) -> bool:
        if self.read_only:
            raise PermissionError(f"{tool_name} is disabled in read-only mode")
        if self.yolo or tool_name in self.always_allowed:
            return True
        if self.non_interactive or not sys.stdin.isatty():
            raise PermissionError(
                f"{tool_name} requires interactive confirmation or --yolo in non-TTY/pipe mode"
            )
        print(f"\n--- {tool_name} ---", file=sys.stderr)
        if preview:
            print(preview, file=sys.stderr)
        prompt = (
            f"Allow {tool_name}? [y]es / [n]o / [d]iff / [a]lways (session): "
            if diff_pair is not None
            else f"Allow {tool_name}? [y]es / [n]o / [a]lways (session): "
        )
        while True:
            try:
                ans = input(prompt).strip()
            except EOFError:
                return False
            low = ans.lower()
            if low in ("y", "yes"):
                return True
            if low in ("n", "no", ""):
                return False
            if diff_pair is not None and (low in ("d", "diff") or low.startswith("d ") or low.startswith("diff ")):
                override = ans.split(maxsplit=1)[1].strip() if " " in ans else ""
                try:
                    self.open_diff_tool(*diff_pair, tool_override=override)
                except Exception as e:
                    print(f"[zz] diff tool failed: {e}", file=sys.stderr)
                continue
            if low in ("a", "always"):
                self.always_allowed.add(tool_name)
                if self.on_always_allow:
                    self.on_always_allow(tool_name)
                return True

    # -- read-only tools
    def read_file(self, path: str, start_line: int = 1, end_line: int | None = None) -> str:
        p = self.resolve(path)
        if not p.is_file():
            return f"error: {path!r} is not a regular file"
        data = p.read_bytes()
        if b"\x00" in data[:8192]:
            return f"error: {path!r} appears to be a binary file ({len(data)} bytes)"
        lines = data.decode(errors="replace").splitlines()
        if not lines:
            return f"[empty file: {self.rel(p)}]"
        start = max(1, int(start_line or 1))
        end = min(len(lines), int(end_line) if end_line else start + READ_DEFAULT_LINES - 1)
        if start > len(lines):
            return f"[file has {len(lines)} lines; requested start_line={start}]"
        out_lines: list[str] = []
        chars = 0
        actual_end = start - 1
        for i in range(start, end + 1):
            formatted = f"{i:6}| {lines[i - 1]}"
            if out_lines and chars + len(formatted) + 1 > READ_MAX_CHARS:
                break
            out_lines.append(formatted)
            chars += len(formatted) + 1
            actual_end = i
        out = "\n".join(out_lines)
        if actual_end < len(lines) or start > 1:
            hint = f"; pass start_line={actual_end + 1} to read more" if actual_end < len(lines) else ""
            out += f"\n[file has {len(lines)} lines; showing {start}-{actual_end}{hint}]"
        return out

    def list_dir(self, path: str = ".", depth: int = 1) -> str:
        base = self.resolve(path)
        if not base.is_dir():
            return f"error: {path!r} is not a directory"
        depth = max(1, min(int(depth or 1), 4))
        out: list[str] = []

        def walk(d: Path, lvl: int) -> None:
            try:
                entries = sorted(d.iterdir(), key=lambda x: (not x.is_dir(), x.name))
            except OSError as e:
                out.append(f"{'  ' * lvl}[error: {e}]")
                return
            for e in entries:
                if e.name in SKIP_DIRS:
                    continue
                if e.is_symlink():
                    out.append("  " * lvl + e.name + "@")
                    continue
                out.append("  " * lvl + e.name + ("/" if e.is_dir() else ""))
                if e.is_dir() and lvl + 1 < depth:
                    walk(e, lvl + 1)
                if len(out) > 1500:
                    return

        walk(base, 0)
        return self.spill_if_large("\n".join(out) or "(empty directory)")

    def glob(self, pattern: str, path: str = ".") -> str:
        base = self.resolve(path)
        if not base.is_dir():
            return f"error: {path!r} is not a directory"
        res: list[str] = []
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for f in filenames:
                rp = os.path.relpath(os.path.join(dirpath, f), base)
                if fnmatch.fnmatch(rp, pattern) or fnmatch.fnmatch(f, pattern):
                    res.append(self.rel(Path(dirpath) / f))
            if len(res) >= 500:
                break
        return self.spill_if_large("\n".join(sorted(res)) or "(no matches)")

    def grep(
        self,
        pattern: str,
        path: str = ".",
        include: str | None = None,
        ignore_case: bool = False,
        context: int = 0,
        max_results: int = 200,
    ) -> str:
        base = self.resolve(path)
        ctx = max(0, min(int(context or 0), 10))
        globs: list[str] = []
        if include:
            if "{" not in include and "," in include:
                globs = [g.strip() for g in include.split(",") if g.strip()]
            else:
                globs = [include.strip()]

        if shutil.which("rg"):
            cmd = ["rg", "--no-config", "-nH", "--null", "--no-heading", "-e", pattern, "-m", "50"]
            if ignore_case:
                cmd.append("-i")
            if ctx:
                cmd += ["-C", str(ctx)]
            for g in globs:
                cmd += ["-g", g]
            cmd.append(str(base))
            with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                stdout_txt, _ = _read_bounded(proc.stdout)
                stderr_txt, _ = _read_bounded(proc.stderr, 32768)
                rc = proc.wait()
            lines: list[str] = []
            for raw in stdout_txt.split("\n"):
                if raw == "--":
                    lines.append(raw)
                    continue
                fpath, nul, rest = raw.partition("\0")
                if not nul:
                    continue
                sep = ":" if re.match(r"\d+:", rest) else "-"
                lines.append(self.rel(Path(fpath)) + sep + rest)
            n = int(max_results or 200)
            out = "\n".join(lines[:n])
            if len(lines) > n:
                out += f"\n... [{len(lines) - n} more matches; refine pattern/path/include]"
            if rc == 2 and not out:
                return "grep error: " + stderr_txt.strip()[:500]
            return self.spill_if_large(out or "(no matches)")

        # Pure-Python fallback when rg is absent
        flags = re.IGNORECASE if ignore_case else 0
        try:
            rx = re.compile(pattern, flags)
        except re.error as e:
            return f"grep error: invalid regex: {e}"
        files = [base] if base.is_file() else []
        if base.is_dir():
            for dp, dns, fns in os.walk(base):
                dns[:] = [d for d in dns if d not in SKIP_DIRS]
                for fn in fns:
                    if globs and not any(fnmatch.fnmatch(fn, g) for g in globs):
                        continue
                    files.append(Path(dp) / fn)
        matches: list[str] = []
        n = int(max_results or 200)
        for fp in sorted(files):
            try:
                raw = fp.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:4096]:
                continue
            file_lines = raw.decode(errors="replace").splitlines()
            for idx, line in enumerate(file_lines, 1):
                if rx.search(line):
                    matches.append(f"{self.rel(fp)}:{idx}:{line}")
                    if len(matches) >= n:
                        return self.spill_if_large("\n".join(matches) + "\n... [result cap reached]")
        return self.spill_if_large("\n".join(matches) or "(no matches)")

    # -- mutating / execution tools
    def write_file(self, path: str, content: str) -> str:
        p = self.resolve(path)
        old_lines = p.read_text(errors="replace").splitlines() if p.is_file() else []
        new_lines = content.splitlines()
        diff = "\n".join(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=f"a/{self.rel(p)}" if old_lines else "/dev/null",
                tofile=f"b/{self.rel(p)}",
                lineterm="",
            )
        )
        old_text = "\n".join(old_lines) + ("\n" if old_lines else "")
        preview = diff[:4000] + ("\n... [diff truncated]" if len(diff) > 4000 else "")
        if not self._confirm(
            "write_file",
            preview or f"create {self.rel(p)} ({len(new_lines)} lines)",
            diff_pair=(old_text, content, p.name),
        ):
            return "declined by user"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        return f"wrote {self.rel(p)} ({len(new_lines)} lines)"

    def edit_file(self, path: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
        p = self.resolve(path)
        if p.is_dir():
            return f"error: {path!r} is a directory"
        if not p.is_file():
            return f"error: {path!r} does not exist"
        text = p.read_text(errors="replace")
        n = text.count(old_string)
        if n > 1 and not replace_all:
            return f"error: old_string occurs {n} times; include more surrounding context or set replace_all"
        if n >= 1:
            new_text = text.replace(old_string, new_string) if replace_all else text.replace(old_string, new_string, 1)
            count = n if replace_all else 1
        else:
            # Whitespace/tab-tolerant fallback for unique contiguous line match
            old_lines = old_string.splitlines()
            file_lines = text.splitlines(keepends=True)
            norm_old = [l.expandtabs(4).strip() for l in old_lines]
            hits: list[int] = []
            if norm_old and len(norm_old) <= len(file_lines):
                norm_file = [l.expandtabs(4).strip() for l in file_lines]
                k = len(norm_old)
                for idx in range(len(norm_file) - k + 1):
                    if norm_file[idx : idx + k] == norm_old:
                        hits.append(idx)
            if not hits:
                return (
                    "error: old_string not found; re-read the file or use replace_lines(path, start_line, end_line, new_content)"
                )
            if len(hits) > 1 and not replace_all:
                return f"error: old_string matches {len(hits)} places (whitespace-normalized); include more context or use replace_lines"
            use_hits = hits if replace_all else hits[:1]
            rep = new_string
            if text.endswith("\n") and rep and not rep.endswith("\n"):
                rep += "\n"
            k = len(old_lines)
            out_parts: list[str] = []
            pos = 0
            for idx in use_hits:
                if idx < pos:
                    continue
                out_parts.extend(file_lines[pos:idx])
                out_parts.append(rep)
                pos = idx + k
            out_parts.extend(file_lines[pos:])
            new_text = "".join(out_parts)
            count = len(use_hits)

        diff = "\n".join(
            difflib.unified_diff(
                text.splitlines(),
                new_text.splitlines(),
                fromfile=f"a/{self.rel(p)}",
                tofile=f"b/{self.rel(p)}",
                lineterm="",
            )
        )
        preview = diff[:4000] + ("\n... [diff truncated]" if len(diff) > 4000 else "")
        if not self._confirm("edit_file", preview, diff_pair=(text, new_text, p.name)):
            return "declined by user"
        p.write_text(new_text)
        return f"edited {self.rel(p)} ({count} replacement(s))"

    def replace_lines(self, path: str, start_line: int, end_line: int, new_content: str) -> str:
        p = self.resolve(path)
        if p.is_dir():
            return f"error: {path!r} is a directory"
        if not p.is_file():
            return f"error: {path!r} does not exist"
        text = p.read_text(errors="replace")
        lines = text.splitlines(keepends=True)
        n = len(lines)
        s = int(start_line)
        e = int(end_line)
        if s < 1 or e < s or s > n:
            return f"error: invalid line range {s}-{e} for file with {n} lines"
        e = min(e, n)
        rep = new_content
        if rep and not rep.endswith("\n") and (e < n or text.endswith("\n")):
            rep += "\n"
        new_text = "".join(lines[: s - 1]) + rep + "".join(lines[e:])
        diff = "\n".join(
            difflib.unified_diff(
                text.splitlines(),
                new_text.splitlines(),
                fromfile=f"a/{self.rel(p)}",
                tofile=f"b/{self.rel(p)}",
                lineterm="",
            )
        )
        preview = diff[:4000] + ("\n... [diff truncated]" if len(diff) > 4000 else "")
        if not self._confirm("replace_lines", preview, diff_pair=(text, new_text, p.name)):
            return "declined by user"
        p.write_text(new_text)
        return f"replaced lines {s}-{e} in {self.rel(p)}"

    def run_command(self, command: str, timeout: int = 300) -> str:
        if not command.strip():
            return "error: empty command"
        if not self._confirm("run_command", f"$ {command}"):
            return "declined by user"
        t_lim = max(1, min(int(timeout or 300), 1800))
        if self.on_exec_start:
            self.on_exec_start(command)
        t0 = time.monotonic()
        proc = subprocess.Popen(
            command,
            shell=True,
            cwd=self.root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        self._active_proc = proc
        out_chunks: list[bytes] = []
        err_chunks: list[bytes] = []
        out_len = 0
        err_len = 0
        sel = selectors.DefaultSelector()
        assert proc.stdout is not None and proc.stderr is not None
        sel.register(proc.stdout, selectors.EVENT_READ, data=("out", proc.stdout))
        sel.register(proc.stderr, selectors.EVENT_READ, data=("err", proc.stderr))
        deadline = t0 + t_lim
        ru = None
        rc = 0
        try:
            while sel.get_map():
                if self._cancel.is_set():
                    raise LLMCancelled("interrupted")
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise subprocess.TimeoutExpired(command, t_lim)
                events = sel.select(timeout=min(0.2, rem))
                if self._cancel.is_set():
                    raise LLMCancelled("interrupted")
                for key, _ in events:
                    kind, stream = key.data
                    chunk = os.read(stream.fileno(), 65536)
                    if not chunk:
                        sel.unregister(stream)
                        stream.close()
                        continue
                    if kind == "out" and out_len < MAX_READ_BYTES:
                        keep = chunk[: MAX_READ_BYTES - out_len]
                        out_chunks.append(keep)
                        out_len += len(keep)
                    elif kind == "err" and err_len < MAX_READ_BYTES:
                        keep = chunk[: MAX_READ_BYTES - err_len]
                        err_chunks.append(keep)
                        err_len += len(keep)

            if self._cancel.is_set():
                raise LLMCancelled("interrupted")

            if hasattr(os, "wait4"):
                try:
                    _, status, ru = os.wait4(proc.pid, 0)
                    rc = os.waitstatus_to_exitcode(status)
                    proc.returncode = rc
                except ChildProcessError:
                    rc = proc.returncode if proc.returncode is not None else 0
            else:
                rc = proc.wait()
        except LLMCancelled:
            _kill_proc_tree(proc.pid)
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass
            raise
        except subprocess.TimeoutExpired:
            _kill_proc_tree(proc.pid)
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass
            return f"error: command timed out after {t_lim}s"
        finally:
            sel.close()
            for s in (proc.stdout, proc.stderr):
                try:
                    if not s.closed:
                        s.close()
                except Exception:
                    pass
            self._active_proc = None
            if self.on_exec_end:
                self.on_exec_end()

        elapsed = time.monotonic() - t0
        stdout_s = b"".join(out_chunks).decode(errors="replace")
        stderr_s = b"".join(err_chunks).decode(errors="replace")
        stats = f"exit={rc}  elapsed={elapsed:.3f}s"
        if ru is not None:
            stats += f"  user={ru.ru_utime:.3f}s  sys={ru.ru_stime:.3f}s  maxrss={ru.ru_maxrss}KB"
        out = f"{stats}\n--- stdout\n{stdout_s}\n--- stderr\n{stderr_s}"
        return self.spill_if_large(out)


ELIDED = "\n[elided to save context; re-run or read_file spilled path if needed]"


class AgentTurnRunner:
    def __init__(
        self,
        llm: LLM,
        ws: Workspace,
        max_steps: int = 30,
        specs: list[dict] | None = None,
        tools_enabled: bool = True,
        temperature: float | None = None,
        share: int = 1,
        think: bool | None = None,
        mcp=None,
    ):
        self.llm = llm
        self.ws = ws
        self.mcp = mcp
        self.max_steps = max_steps
        self.tools_enabled = tools_enabled
        self.base_specs = tool_specs() if specs is None else specs
        self.specs = (list(self.base_specs) + (mcp.specs if mcp else [])) if tools_enabled else []
        self.temperature = temperature
        self.share = share
        self.think = think
        self.truncated = False
        self.last_prompt_tokens = 0
        self._seen_ro_calls: set[tuple[str, str]] = set()

    def refresh_specs(self) -> None:
        self.specs = (list(self.base_specs) + (self.mcp.specs if self.mcp else [])) if self.tools_enabled else []

    def _compact_if_needed(self, messages: list[dict]) -> None:
        budget = self.llm.context_chars(self.share)
        n_ctx = self.llm.slot_ctx() // max(1, self.share)
        token_pressure = self.last_prompt_tokens > int(n_ctx * 0.80)
        total_chars = lambda: sum(len(json.dumps(m)) for m in messages)
        if total_chars() <= budget and not token_pressure:
            return
        excess = int((self.last_prompt_tokens - n_ctx * 0.60) * 3.2) if token_pressure else 0
        freed = 0
        for m in messages[1:-4]:
            if total_chars() <= budget and freed >= excess:
                break
            if (
                m.get("role") == "tool"
                and not (m.get("content") or "").endswith(ELIDED)
                and len(m.get("content") or "") > 200 + len(ELIDED)
            ):
                before = len(m["content"])
                m["content"] = m["content"][:200] + ELIDED
                freed += before - len(m["content"])
        if freed:
            self._seen_ro_calls.clear()
            self.last_prompt_tokens = 0

    def _dispatch(self, name: str, raw_args: str | dict) -> str:
        try:
            args = json.loads(raw_args or "{}") if isinstance(raw_args, str) else raw_args
            if not isinstance(args, dict):
                return "error: tool arguments must be a JSON object"
            if name in ("grep", "glob", "list_dir"):
                key = (name, json.dumps(args, sort_keys=True))
                if key in self._seen_ro_calls:
                    return (
                        "note: you already ran this exact search with the same arguments. "
                        "Broaden `path`, change the pattern, or move to the next step."
                    )
                self._seen_ro_calls.add(key)
            elif name != "read_file":
                self._seen_ro_calls.clear()
            if self.mcp and name in self.mcp.tools:
                if self.mcp.needs_confirm(name) and not self.ws._confirm(name, json.dumps(args)[:1000]):
                    return "declined by user"
                return self.ws.spill_if_large(self.mcp.call(name, args))
            allowed = {s["function"]["name"] for s in self.specs}
            if name not in allowed:
                return f"error: unknown tool {name!r}"
            return getattr(self.ws, name)(**args)
        except (LLMCancelled, KeyboardInterrupt):
            raise
        except PermissionError as e:
            return f"error: {e}"
        except Exception as e:
            return f"error: {type(e).__name__}: {e}"

    def run_turn(
        self,
        messages: list[dict],
        on_event: Callable[[str, dict], None] | None = None,
        on_token: Callable[[str], None] | None = None,
        on_thinking: Callable[[str], None] | None = None,
        on_tool: Callable[[str, str, str], None] | None = None,
        on_llm_start: Callable[[], None] | None = None,
    ) -> dict:
        t_start = time.time()
        last_usage: dict = {}
        final_content = ""
        repeat_err_count = 0
        last_err_sig = ""

        for step in range(self.max_steps + 1):
            if self.ws._cancel.is_set():
                raise LLMCancelled("interrupted")
            final_turn = step == self.max_steps
            if final_turn:
                nudge = {
                    "role": "user",
                    "content": "Step budget exhausted for this turn. Do not call tools; give your best answer now.",
                }
                messages.append(nudge)
                if on_event:
                    on_event("message", nudge)

            self._compact_if_needed(messages)
            streamed_any = False

            def _tok(s: str) -> None:
                nonlocal streamed_any
                streamed_any = True
                if on_token:
                    on_token(s)

            if on_llm_start:
                on_llm_start()
            resp = self.llm.chat(
                messages,
                tools=None if final_turn else self.specs,
                temperature=self.temperature,
                max_tokens=self.llm.effective_max_tokens(self.share),
                on_token=_tok if on_token else None,
                on_thinking=on_thinking,
                think=self.think,
            )
            self.truncated = resp["choices"][0].get("finish_reason") == "length"
            u = resp.get("usage") or {}
            if u:
                last_usage = u
                if u.get("prompt_tokens"):
                    self.last_prompt_tokens = int(u["prompt_tokens"])

            msg = resp["choices"][0]["message"]
            content = msg.get("content") or ""
            tool_calls = msg.get("tool_calls") or []

            if tool_calls and not final_turn:
                assistant_msg = {"role": "assistant", "content": content, "tool_calls": tool_calls}
                messages.append(assistant_msg)
                if on_event:
                    on_event("message", assistant_msg)

                for idx, tc in enumerate(tool_calls):
                    if self.ws._cancel.is_set():
                        raise LLMCancelled("interrupted")
                    cid = tc.get("id") or f"call_{step}_{idx}"
                    fn = tc.get("function") or {}
                    tname = fn.get("name") or ""
                    targs = fn.get("arguments") or "{}"
                    out = self._dispatch(tname, targs)
                    if on_tool:
                        on_tool(tname, str(targs), out)
                    if out.startswith("error:"):
                        sig = f"{tname}:{targs}:{out[:120]}"
                        repeat_err_count = repeat_err_count + 1 if sig == last_err_sig else 1
                        last_err_sig = sig
                    else:
                        repeat_err_count = 0
                        last_err_sig = ""

                    tool_msg = {"role": "tool", "tool_call_id": cid, "content": out}
                    messages.append(tool_msg)
                    if on_event:
                        on_event("message", tool_msg)

                if repeat_err_count >= 3:
                    stop_msg = {
                        "role": "user",
                        "content": "You have repeated the same failing tool call 3 times. Stop and explain the blocker.",
                    }
                    messages.append(stop_msg)
                    if on_event:
                        on_event("message", stop_msg)
                continue

            assistant_msg = {"role": "assistant", "content": content}
            messages.append(assistant_msg)
            if on_event:
                on_event("message", assistant_msg)
            final_content = content
            break

        return {
            "content": final_content,
            "usage": last_usage,
            "seconds": time.time() - t_start,
            "streamed": streamed_any,
        }
