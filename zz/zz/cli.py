"""Interactive readline REPL, !cmd, @path, -p pipe mode, and CLI entrypoint."""
from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import readline
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from .config import history_file, load_config
from .context import format_context_block, should_auto_compact
from .llm import LLMCancelled, LLMError, LLM, strip_thinking
from .mcp import MCPHub
from .review import (
    add_describe_args,
    add_review_args,
    add_search_args,
    run_describe,
    run_review,
    run_search,
)
from .session import Session, find_session, list_sessions, sanitize_messages
from .tools import AgentTurnRunner, Workspace, read_only_specs, tool_specs

def _system_prompt(cwd: str, now: dt.datetime | None = None, read_only: bool = False) -> str:
    current = dt.datetime.now().astimezone() if now is None else (now if now.tzinfo else now.astimezone())
    now_str = current.strftime("%Y-%m-%d %H:%M:%S %Z (%A)")
    if read_only:
        tools_note = (
            "You are running in read-only mode: file edits and shell commands are disabled. "
            "Use the provided read-only tools (read_file, list_dir, glob, grep) to inspect the workspace before making claims. "
            "If a search output says it was spilled to a scratch file, use read_file(path, start_line, end_line) "
            "to inspect the needed lines. Always cite exact file paths and observed results."
        )
    else:
        tools_note = (
            "Use the provided tools (read_file, list_dir, glob, grep, edit_file, replace_lines, write_file, run_command) "
            "to inspect the workspace before making claims. Prefer replace_lines for multi-line edits or tabbed files. "
            "If a command or search output says it was spilled to a scratch file, use read_file(path, start_line, end_line) "
            "to inspect the needed lines. Always verify edits and report exact file paths and observed results."
        )
    base = (
        "You are a concise, accurate coding assistant running in a local CLI harness (`zz`). "
        f"Current date and time: {now_str}. "
        f"Current working directory: {cwd} (home: {Path.home()}). "
        f"{tools_note}"
    )
    ctx_block = format_context_block(cwd)
    return f"{base}\n\n{ctx_block}" if ctx_block else base

MENTION_RE = re.compile(r"(?<![A-Za-z0-9_])@([^\s,;\"'`]+)")


def expand_at_mentions(text: str, root: Path, max_total_chars: int = 120000) -> str:
    """Inline @path or @path:A-B mentions when the path exists on disk."""
    attachments: list[str] = []
    used = 0
    seen: set[str] = set()

    for m in MENTION_RE.finditer(text):
        token = m.group(1)
        # Strip trailing sentence punctuation like '?' or ')' unless the raw token exists
        candidates = [token]
        stripped = token.rstrip("?!.)]:")
        if stripped and stripped != token:
            candidates.append(stripped)

        chosen = None
        line_range: tuple[int, int] | None = None
        for cand in candidates:
            if cand in seen:
                chosen = None
                break
            raw_path = cand
            cand_range = None
            if ":" in cand:
                cand_p, cand_r = cand.rsplit(":", 1)
                rm = re.fullmatch(r"(\d+)-(\d+)", cand_r)
                if rm:
                    raw_path = cand_p
                    a, b = int(rm.group(1)), int(rm.group(2))
                    cand_range = (min(a, b), max(a, b))
            p = Path(raw_path).expanduser()
            if not p.is_absolute():
                p = root / p
            try:
                rp = p.resolve()
            except OSError:
                continue
            if rp.exists():
                chosen = (cand, rp, cand_range)
                break

        if not chosen:
            continue
        token, p, line_range = chosen
        seen.add(token)

        if p.is_dir():
            entries = sorted(e.name + ("/" if e.is_dir() else "") for e in p.iterdir())[:200]
            block = f"\n\n[attached dir @{token}]\n" + "\n".join(entries)
        elif p.is_file():
            raw = p.read_bytes()
            if b"\x00" in raw[:4096]:
                attachments.append(f"\n\n[skipped binary file @{token} ({len(raw)} bytes)]")
                continue
            lines = raw.decode(errors="replace").splitlines()
            if line_range:
                start = max(1, line_range[0])
                end = min(len(lines), line_range[1])
            else:
                start, end = 1, len(lines)
            if lines and start <= len(lines):
                body = "\n".join(f"{i:6}\t{lines[i - 1]}" for i in range(start, end + 1))
            else:
                body = "(empty)"
            block = f"\n\n[attached @{token} lines {start}-{end}]\n{body}"
        else:
            continue

        if used + len(block) > max_total_chars:
            rem = max(0, max_total_chars - used)
            if rem > 200:
                attachments.append(block[:rem] + "\n... [attachment truncated by per-turn @path budget]")
            else:
                attachments.append(f"\n\n[skipped @{token}: per-turn @path budget reached]")
            break
        used += len(block)
        attachments.append(block)

    return text + "".join(attachments)


def _read_repl_input(prompt: str = "zz> ") -> str | None:
    try:
        first = input(prompt)
    except EOFError:
        return None

    lines = [first]
    # Drain rapid multi-line paste if more lines are already buffered on stdin
    if sys.stdin.isatty():
        while select.select([sys.stdin], [], [], 0.03)[0]:
            extra = sys.stdin.readline()
            if not extra:
                break
            lines.append(extra.rstrip("\r\n"))

    # Explicit multi-line continuation: trailing '\' or open ``` fence
    while True:
        joined = "\n".join(lines)
        in_fence = joined.count("```") % 2 == 1
        trailing_bs = lines[-1].endswith("\\")
        if not in_fence and not trailing_bs:
            break
        if trailing_bs:
            lines[-1] = lines[-1][:-1]
        try:
            nxt = input("... ")
        except EOFError:
            break
        lines.append(nxt)

    return "\n".join(lines)


def _run_shell_escape(cmd: str, cwd: Path) -> None:
    if not cmd.strip():
        return
    proc = subprocess.Popen(cmd, shell=True, cwd=cwd, start_new_session=True)
    try:
        proc.wait()
    except KeyboardInterrupt:
        try:
            os.killpg(proc.pid, signal.SIGINT)
        except Exception:
            pass
        proc.wait()


def _is_winter() -> bool:
    tm = time.localtime()
    return (tm.tm_mon == 12) or (tm.tm_mon == 1 and tm.tm_mday == 1)


def _winter_label(label: str) -> str:
    return f"❄️  {label}" if _is_winter() else label


class _WorkingStatus:
    """Minimal dim-gray status indicator on stderr without taking over the terminal."""
    def __init__(self, delay: float = 0.6) -> None:
        self.delay = delay
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._shown_tty = False

    def start(self, label: str = "Working...") -> None:
        self.stop()
        with self._lock:
            self._stop.clear()
            self._shown_tty = False
            is_tty = sys.stderr.isatty()

            def _run() -> None:
                t0 = time.monotonic()
                if self._stop.wait(self.delay):
                    return
                if not is_tty:
                    print(f"\x1b[2m{label}\x1b[0m", file=sys.stderr, flush=True)
                while not self._stop.is_set():
                    elapsed = int(time.monotonic() - t0)
                    lbl = _winter_label(label)
                    print(f"\r\x1b[2m{lbl} ({elapsed}s)\x1b[0m\x1b[K", end="", file=sys.stderr, flush=True)
                    self._shown_tty = True
                    if self._stop.wait(1.0):
                        break

            self._thread = threading.Thread(target=_run, daemon=True)
            self._thread.start()

    def stop(self) -> None:
        t = None
        with self._lock:
            self._stop.set()
            t = self._thread
            self._thread = None
        if t is not None and t is not threading.current_thread():
            t.join(timeout=1.0)
        if self._shown_tty:
            print("\r\x1b[K", end="", file=sys.stderr, flush=True)
            self._shown_tty = False


def _edit_prompt_in_editor(seed: str = "") -> str | None:
    editor = (
        os.environ.get("VISUAL")
        or os.environ.get("EDITOR")
        or shutil.which("nvim")
        or shutil.which("vim")
        or shutil.which("nano")
        or "vi"
    )
    with tempfile.NamedTemporaryFile(mode="w+", suffix=".md", prefix="zz_prompt_", delete=False) as tf:
        tmp_path = Path(tf.name)
        if seed:
            tf.write(seed)
            if not seed.endswith("\n"):
                tf.write("\n")
    try:
        r = subprocess.run([*shlex.split(editor), str(tmp_path)])
        if r.returncode != 0:
            print(f"[zz] editor exited with code {r.returncode}; cancelled")
            return None
        content = tmp_path.read_text(errors="replace").strip()
        return content or None
    finally:
        try:
            tmp_path.unlink()
        except OSError:
            pass


def _print_help() -> None:
    print(
        """Commands:
  /help              Show this help
  /edit [seed], /e   Compose prompt in $EDITOR (or $VISUAL)
  /clear             Start a fresh conversation
  /compact           Summarize older turns to free context
  /model [name]      Show or switch the active model
  /thinking [on|off] Show or hide model reasoning trace (default: off)
  /read-only [on|off], /ro  Toggle read-only mode (disable edits and shell commands)
  /diff-tool [cmd]   Show or set external diff tool for [d]iff prompts
  /review [args]     Run goldfish multi-lens review (try `/review --help`)
  /search [args]     Run codebase scout / --fnptr resolver (`/search --help`)
  /describe [args]   Explain file, dir, or symbol (`/describe --help`)
  /mcp [cmd]         Show MCP status, `reconnect [name]`, `enable/disable <name>`
   /sessions          List saved sessions
   /resume [id]       Resume a saved session
   /save [slug]       Rename/tag current session id
   /stats              Show token usage statistics
   /export [file.md]  Write current session as Markdown
   /exit, /quit       Exit zz
Shortcuts:
  !cmd               Run shell command directly in terminal
  @path[:A-B]        Attach file/lines or directory to the prompt
  \\ or ```           Multi-line input; Ctrl+C aborts active generation"""
    )


def _do_compact(llm: LLM, sess: Session, runner: AgentTurnRunner) -> None:
    if len(sess.messages) <= 4:
        print("[zz] conversation is already short")
        return
    keep_tail = sess.messages[-2:]
    middle = sess.messages[1:-2]
    summary_req = [
        {"role": "system", "content": "Summarize the conversation below concisely: user goals, files read/edited, decisions, and open issues."},
        {"role": "user", "content": "\n".join(f"{m.get('role')}: {(m.get('content') or '')[:1500]}" for m in middle)},
    ]
    print("[zz] compacting older turns...", flush=True)
    resp = llm.chat(summary_req, tools=None, temperature=0.2)
    summary = strip_thinking(resp["choices"][0]["message"].get("content") or "")
    sess.messages = [
        sess.messages[0],
        {"role": "user", "content": f"[Compacted conversation summary]\n{summary}"},
        {"role": "assistant", "content": "Understood. Continuing with that context."},
        *keep_tail,
    ]
    sess.append_event("replace_messages", {"messages": sess.messages})
    sess.render_md()
    runner.last_prompt_tokens = 0
    print(f"[zz] compacted ({len(middle)} messages -> summary)")


def _cmd_ping(cfg: dict, debug: bool) -> int:
    llm = LLM(cfg, debug=debug)
    try:
        print("health:", llm.health())
        print("models:", llm.list_models())
        ctx = llm.slot_ctx()
        print(f"model: {cfg['model']}  n_ctx: {ctx} ({llm._ctx_source})  slots: {llm._total_slots}")
        resp = llm.chat([{"role": "user", "content": "Reply with just: pong"}], temperature=0.0, max_tokens=64)
        txt = strip_thinking(resp["choices"][0]["message"].get("content") or "")
        print(f"chat: {txt!r}  usage={resp.get('usage')}")
        return 0
    except Exception as e:
        print(f"[zz] ping failed: {e}", file=sys.stderr)
        return 1
    finally:
        llm.close()


def _pick_session_interactive(cwd: str) -> Path | None:
    items = list_sessions(cwd=cwd) or list_sessions(cwd=None)
    if not items:
        print("[zz] no saved sessions found")
        return None
    for idx, it in enumerate(items[:15], 1):
        print(f"  [{idx}] {it['id']}  ({it['turns']} turns)  {it['preview']!r}")
    try:
        raw = input("Select # (empty to cancel): ").strip()
    except EOFError:
        return None
    if not raw:
        return None
    try:
        num = int(raw)
        if 1 <= num <= min(15, len(items)):
            return items[num - 1]["path"]
    except ValueError:
        return find_session(raw)
    return None


def _dispatch_analysis_subcmd(
    subcmd: str,
    raw_argv: list[str],
    llm: LLM,
    cfg: dict,
    base_cwd: Path,
) -> tuple[int, str] | None:
    p = argparse.ArgumentParser(prog=f"zz {subcmd}")
    if subcmd == "review":
        add_review_args(p)
        fn = run_review
    elif subcmd == "search":
        add_search_args(p)
        fn = run_search
    elif subcmd == "describe":
        add_describe_args(p)
        fn = run_describe
    else:
        return None
    sub_args = p.parse_args(raw_argv)
    return fn(llm, cfg, sub_args, base_cwd=base_cwd)


def _load_prompt_text(prompt: str | None, prompt_file: str | None) -> str | None:
    """Resolve non-interactive prompt text from -p, --prompt-file, and optional piped stdin."""
    if prompt is None and prompt_file is None:
        return None
    parts: list[str] = []
    if prompt:
        parts.append(prompt)
    read_stdin_for_file = False
    if prompt_file is not None:
        if prompt_file == "-":
            read_stdin_for_file = True
            file_text = sys.stdin.read()
        else:
            p = Path(prompt_file).expanduser()
            if not p.is_file():
                raise ValueError(f"prompt file not found: {prompt_file}")
            file_text = p.read_text(errors="replace")
        if file_text.strip():
            parts.append(file_text.strip())
    if not read_stdin_for_file and not sys.stdin.isatty():
        piped = sys.stdin.read()
        if piped.strip():
            parts.append(piped.strip())
    text = "\n\n".join(parts).strip()
    if not text:
        raise ValueError("empty prompt")
    return text


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(prog="zz", description="Minimal-dependency local Gemma CLI harness")
    parser.add_argument("subcmd", nargs="?", help="Optional subcommand ('ping', 'review', 'search', 'describe')")
    parser.add_argument("-p", "--prompt", help="Run a single prompt non-interactively and exit")
    parser.add_argument("--prompt-file", help="Read prompt from a file (non-interactive; use '-' for stdin)")
    parser.add_argument("-o", "--out", type=Path, help="Write final response to file (with -p / --prompt-file)")
    parser.add_argument("-c", "--continue", dest="cont", action="store_true", help="Resume latest session")
    parser.add_argument("-r", "--resume", nargs="?", const="", help="Resume session by id/slug or picker")
    parser.add_argument("--read-only", "--ro", dest="read_only", action="store_true", help="Restrict tools to read-only (no edits or shell commands)")
    parser.add_argument("--yolo", action="store_true", help="Auto-approve mutating/command tools")
    parser.add_argument("--model", help="Override model id")
    parser.add_argument("--base-url", help="Override server base_url")
    parser.add_argument("--config", type=Path, help="Explicit config.json path")
    parser.add_argument("--mcp", action="append", help="Enable MCP server from config by name (repeatable)")
    parser.add_argument("--diff-tool", help="External diff command for [d]iff confirmation (e.g. vimdiff)")
    parser.add_argument("--thinking", action="store_true", help="Print model reasoning trace in gray")
    parser.add_argument("--debug", action="store_true", help="Log debug diagnostics to stderr")
    args, unknown = parser.parse_known_args(raw_argv)

    show_thinking = bool(args.thinking)

    cfg = load_config(args.config)
    if args.model:
        cfg["model"] = args.model
    if args.base_url:
        cfg["base_url"] = args.base_url
    if args.diff_tool:
        cfg["diff_tool"] = args.diff_tool

    if args.subcmd == "ping":
        return _cmd_ping(cfg, args.debug)

    if args.subcmd in ("review", "search", "describe"):
        idx = raw_argv.index(args.subcmd)
        sub_argv = raw_argv[idx + 1 :]
        llm = LLM(cfg, debug=args.debug)
        try:
            res = _dispatch_analysis_subcmd(args.subcmd, sub_argv, llm, cfg, Path.cwd().resolve())
            assert res is not None
            rc, out_text = res
            print(out_text)
            return rc
        except (LLMError, ValueError, RuntimeError) as e:
            print(f"[zz] {args.subcmd} failed: {e}", file=sys.stderr)
            return 1
        finally:
            summary = llm.format_usage_summary()
            if summary:
                print("\n" + summary, file=sys.stderr)
            llm.close()

    if unknown:
        parser.error(f"unrecognized arguments: {' '.join(unknown)}")

    try:
        batch_prompt = _load_prompt_text(args.prompt, args.prompt_file)
    except (OSError, ValueError) as e:
        print(f"[zz] error: {e}", file=sys.stderr)
        return 2

    if args.out is not None and batch_prompt is None:
        parser.error("-o/--out requires -p or --prompt-file")

    cwd = str(Path.cwd().resolve())
    read_only = bool(args.read_only)
    sys_prompt = _system_prompt(cwd, read_only=read_only)
    llm = LLM(cfg, debug=args.debug)

    # Create or resume session
    sess: Session | None = None
    if args.cont:
        items = list_sessions(cwd=cwd) or list_sessions(cwd=None)
        if items:
            sess, dropped = Session.load(items[0]["path"])
            print(f"[zz] resumed {sess.session_id}" + (f" (trimmed {dropped} incomplete record(s))" if dropped else ""))
    elif args.resume is not None:
        target = find_session(args.resume) if args.resume else _pick_session_interactive(cwd)
        if target:
            sess, dropped = Session.load(target)
            print(f"[zz] resumed {sess.session_id}" + (f" (trimmed {dropped} incomplete record(s))" if dropped else ""))

    if sess is None:
        sess = Session.create(cwd=cwd, model=cfg["model"])
        sess.messages = [{"role": "system", "content": sys_prompt}]
        sess.append_event("message", sess.messages[0])
    else:
        if sess.messages and sess.messages[0].get("role") == "system":
            sess.messages[0]["content"] = sys_prompt
        else:
            sess.messages.insert(0, {"role": "system", "content": sys_prompt})

    non_interactive = batch_prompt is not None
    status = _WorkingStatus()
    cancel_event = threading.Event()
    if args.mcp:
        mcp = MCPHub(cfg.get("mcpServers") or {}, enabled=args.mcp, strict=True, debug=args.debug)
    else:
        mcp = MCPHub(cfg.get("mcpServers") or {}, enabled=None, strict=False, debug=args.debug)
    ws = Workspace(
        root=Path.cwd(),
        scratch_dir=sess.scratch_dir,
        spill_bytes=int(cfg.get("spill_bytes", 32768)),
        yolo=args.yolo,
        read_only=read_only,
        non_interactive=non_interactive,
        always_allowed=sess.always_allowed,
        on_always_allow=sess.record_always_allow,
        diff_tool=cfg.get("diff_tool", ""),
        on_exec_start=(None if non_interactive else lambda c: status.start(f"Running: {c.strip().splitlines()[0][:48]}")),
        on_exec_end=(None if non_interactive else status.stop),
        cancel_event=cancel_event,
    )
    runner = AgentTurnRunner(
        llm,
        ws,
        max_steps=int(cfg.get("max_steps", 30)),
        specs=read_only_specs() if read_only else None,
        mcp=mcp,
    )

    # Non-interactive -p / --prompt-file / pipe mode
    if batch_prompt is not None:
        prompt_text = expand_at_mentions(batch_prompt, ws.root, max_total_chars=int(llm.context_chars() * 0.35))
        umsg = {"role": "user", "content": prompt_text}
        sess.messages.append(umsg)
        sess.append_event("message", umsg)
        try:
            in_thinking_p = False

            def _on_think_p(rc: str) -> None:
                nonlocal in_thinking_p
                if not show_thinking:
                    return
                if not in_thinking_p:
                    print("\x1b[2m[thinking] ", end="", file=sys.stderr, flush=True)
                    in_thinking_p = True
                print(f"\x1b[2m{rc}\x1b[0m", end="", file=sys.stderr, flush=True)

            def _on_tool_p(n: str, a: str, o: str) -> None:
                nonlocal in_thinking_p
                if in_thinking_p:
                    print(file=sys.stderr, flush=True)
                    in_thinking_p = False
                print(f"\x1b[2m[tool] {n}({a[:80]})\x1b[0m", file=sys.stderr)

            res = runner.run_turn(
                sess.messages,
                on_event=sess.append_event,
                on_thinking=_on_think_p,
                on_tool=_on_tool_p,
            )
            if in_thinking_p:
                print(file=sys.stderr, flush=True)
            out_text = strip_thinking(res["content"])
            if args.out is not None:
                out_path = args.out.expanduser()
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(out_text)
            print(out_text)
            sess.render_md()
            return 0
        except (LLMError, LLMCancelled) as e:
            print(f"[zz] error: {e}", file=sys.stderr)
            return 1
        finally:
            mcp.close()
            llm.close()

    # Interactive REPL
    hfile = history_file()
    if hfile.exists():
        try:
            readline.read_history_file(str(hfile))
        except Exception:
            pass
    readline.set_history_length(1000)

    if _is_winter():
        print("☃️", end="")
    ro_badge = " | read-only" if read_only else ""
    print(f"zz v0.1.0 | model: {cfg['model']} | session: {sess.session_id}{ro_badge} | /help for commands")
    if len(sess.messages) > 1:
        for m in sess.messages[-2:]:
            if m.get("role") in ("user", "assistant") and m.get("content"):
                print(f"[{m['role']}] {m['content'][:160].splitlines()[0]}")

    prev_sigint = signal.getsignal(signal.SIGINT)
    in_turn = False

    def _on_sigint(_sig, _frame) -> None:
        if in_turn:
            already = cancel_event.is_set()
            cancel_event.set()
            llm.abort()
            ws.abort_proc()
            if not already:
                status.stop()
                print("\n[zz] interrupting...", file=sys.stderr, flush=True)
        else:
            print("", file=sys.stderr)
            raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _on_sigint)

    try:
        while True:
            try:
                line = _read_repl_input()
            except KeyboardInterrupt:
                continue
            if line is None:
                print()
                break
            text = line.strip()
            if not text:
                continue

            if text.startswith("!"):
                _run_shell_escape(text[1:], ws.root)
                continue

            if text.startswith("/"):
                parts = text.split(maxsplit=1)
                cmd = parts[0].lower()
                arg = parts[1].strip() if len(parts) > 1 else ""
                if cmd in ("/exit", "/quit"):
                    break
                if cmd in ("/edit", "/e"):
                    edited = _edit_prompt_in_editor(arg)
                    if not edited:
                        print("[zz] empty prompt; cancelled")
                        continue
                    text = edited
                    try:
                        readline.add_history(text)
                    except Exception:
                        pass
                    print(f"[zz] submitting edited prompt ({len(text.splitlines())} lines, {len(text)} chars)")
                else:
                    if cmd == "/help":
                        _print_help()
                    elif cmd == "/clear":
                        sess = Session.create(cwd=cwd, model=cfg["model"])
                        sys_prompt = _system_prompt(cwd, read_only=read_only)
                        sess.messages = [{"role": "system", "content": sys_prompt}]
                        sess.append_event("message", sess.messages[0])
                        ws.scratch_dir = sess.scratch_dir
                        runner.last_prompt_tokens = 0
                        print(f"[zz] new session: {sess.session_id}")
                    elif cmd == "/compact":
                        _do_compact(llm, sess, runner)
                    elif cmd == "/model":
                        if not arg:
                            print(f"active model: {cfg['model']}")
                            try:
                                print("available:", ", ".join(llm.list_models()))
                            except Exception as e:
                                print(f"[zz] could not list models: {e}")
                        else:
                            cfg["model"] = arg
                            llm._ctx = None
                            print(f"[zz] switched model to {arg}")
                    elif cmd == "/thinking":
                        if not arg:
                            show_thinking = not show_thinking
                        elif arg.lower() in ("on", "true", "1", "yes"):
                            show_thinking = True
                        elif arg.lower() in ("off", "false", "0", "no"):
                            show_thinking = False
                        else:
                            print("[zz] usage: /thinking [on|off]")
                            continue
                        print(f"[zz] thinking output: {'on' if show_thinking else 'off'}")
                    elif cmd in ("/read-only", "/ro"):
                        if not arg:
                            read_only = not read_only
                        elif arg.lower() in ("on", "true", "1", "yes"):
                            read_only = True
                        elif arg.lower() in ("off", "false", "0", "no"):
                            read_only = False
                        else:
                            print("[zz] usage: /read-only [on|off]")
                            continue
                        ws.read_only = read_only
                        runner.base_specs = read_only_specs() if read_only else tool_specs()
                        runner.refresh_specs()
                        sys_prompt = _system_prompt(cwd, read_only=read_only)
                        if sess.messages and sess.messages[0].get("role") == "system":
                            sess.messages[0]["content"] = sys_prompt
                        print(f"[zz] read-only mode: {'on' if read_only else 'off'}")
                    elif cmd == "/diff-tool":
                        if not arg:
                            cur = ws.diff_tool or os.environ.get("ZZ_DIFF") or os.environ.get("DIFFPROG") or "(auto: vimdiff / diff -u + PAGER)"
                            print(f"diff tool: {cur}")
                        else:
                            ws.diff_tool = "" if arg == "auto" else arg
                            print(f"[zz] diff tool: {ws.diff_tool or '(auto)'}")
                    elif cmd == "/mcp":
                        parts_m = arg.split(maxsplit=1)
                        sub_m = parts_m[0].lower() if parts_m else ""
                        target_m = parts_m[1].strip() if len(parts_m) > 1 else ""
                        if not sub_m:
                            for line_m in mcp.status_lines():
                                print(line_m)
                        elif sub_m == "reconnect":
                            names = [target_m] if target_m else list(mcp.enabled_names or mcp.servers)
                            for n in names:
                                ok = mcp.connect(n, strict=False)
                                print(f"[zz] MCP {n}: {'connected' if ok else 'failed'}")
                            runner.refresh_specs()
                        elif sub_m == "enable" and target_m:
                            if target_m not in mcp.enabled_names:
                                mcp.enabled_names.append(target_m)
                            ok = mcp.connect(target_m, strict=False)
                            runner.refresh_specs()
                            print(f"[zz] MCP {target_m}: {'enabled' if ok else 'failed'}")
                        elif sub_m == "disable" and target_m:
                            mcp.disconnect(target_m)
                            if target_m in mcp.enabled_names:
                                mcp.enabled_names.remove(target_m)
                            runner.refresh_specs()
                            print(f"[zz] MCP {target_m}: disabled")
                        else:
                            print("[zz] usage: /mcp [reconnect [name] | enable <name> | disable <name>]")
                    elif cmd in ("/review", "/search", "/describe"):
                        sub = cmd[1:]
                        cancel_event.clear()
                        in_turn = True
                        status.start(f"Running {sub}...")
                        try:
                            res = _dispatch_analysis_subcmd(sub, shlex.split(arg), llm, cfg, ws.root)
                            status.stop()
                            if res is not None:
                                _, out_text = res
                                print(out_text)
                                u_note = {"role": "user", "content": f"[{cmd} {arg}]"}
                                a_note = {"role": "assistant", "content": out_text}
                                sess.messages.extend([u_note, a_note])
                                sess.append_event("message", u_note)
                                sess.append_event("message", a_note)
                                sess.render_md()
                        except SystemExit:
                            status.stop()
                        except (LLMCancelled, LLMError, ValueError, RuntimeError) as e:
                            status.stop()
                            print(f"[zz] {sub} failed: {e}", file=sys.stderr)
                        finally:
                            status.stop()
                            in_turn = False
                    elif cmd == "/sessions":
                        items = list_sessions(cwd=None)[:15]
                        if not items:
                            print("[zz] no saved sessions")
                        for it in items:
                            print(f"  {it['id']}  ({it['turns']} turns)  {it['preview']!r}")
                    elif cmd == "/resume":
                        target = find_session(arg) if arg else _pick_session_interactive(cwd)
                        if not target:
                            print("[zz] session not found")
                        else:
                            sess, dropped = Session.load(target)
                            sys_prompt = _system_prompt(cwd, read_only=read_only)
                            if sess.messages and sess.messages[0].get("role") == "system":
                                sess.messages[0]["content"] = sys_prompt
                            else:
                                sess.messages.insert(0, {"role": "system", "content": sys_prompt})
                            ws.scratch_dir = sess.scratch_dir
                            ws.always_allowed = set(sess.always_allowed)
                            ws.on_always_allow = sess.record_always_allow
                            runner.last_prompt_tokens = 0
                            print(f"[zz] resumed {sess.session_id}" + (f" (trimmed {dropped})" if dropped else ""))
                    elif cmd in ("/export", "/save"):
                        written = sess.render_md()
                        print(f"[zz] saved {sess.jsonl_path} and {written}")
                    elif cmd == "/stats":
                        summary = llm.format_usage_summary()
                        if summary:
                            print(f"\n{summary}")
                        else:
                            print("[zz] no usage stats available yet")
                    else:
                        print(f"[zz] unknown command {cmd!r} (/help for list)")
                    continue

            if should_auto_compact(runner.last_prompt_tokens, llm.slot_ctx(), len(sess.messages)):
                print("[zz] context >85% full; auto-compacting...", file=sys.stderr, flush=True)
                _do_compact(llm, sess, runner)

            expanded = expand_at_mentions(text, ws.root, max_total_chars=int(llm.context_chars() * 0.35))
            umsg = {"role": "user", "content": expanded}
            sess.messages.append(umsg)
            sess.append_event("message", umsg)

            cancel_event.clear()
            in_turn = True
            started_stream = False
            in_thinking = False

            def _on_think(rc: str) -> None:
                nonlocal in_thinking
                status.stop()
                if not show_thinking:
                    return
                if not in_thinking:
                    print("\x1b[2m[thinking] ", end="", file=sys.stderr, flush=True)
                    in_thinking = True
                print(f"\x1b[2m{rc}\x1b[0m", end="", file=sys.stderr, flush=True)

            def _on_tok(tok: str) -> None:
                nonlocal started_stream, in_thinking
                status.stop()
                if in_thinking:
                    print(file=sys.stderr, flush=True)
                    in_thinking = False
                if not started_stream:
                    started_stream = True
                print(tok, end="", flush=True)

            def _on_tool(tname: str, targs: str, out: str) -> None:
                nonlocal started_stream, in_thinking
                status.stop()
                if in_thinking:
                    print(file=sys.stderr, flush=True)
                    in_thinking = False
                if started_stream:
                    print()
                    started_stream = False
                first_line = out.splitlines()[0][:100] if out else ""
                print(f"\x1b[2m[tool] {tname}({targs[:80]}) -> {first_line}\x1b[0m", file=sys.stderr)

            try:
                res = runner.run_turn(
                    sess.messages,
                    on_event=sess.append_event,
                    on_token=_on_tok,
                    on_thinking=_on_think,
                    on_tool=_on_tool,
                    on_llm_start=lambda: status.start("Working..."),
                )
                status.stop()
                if in_thinking:
                    print(file=sys.stderr, flush=True)
                    in_thinking = False
                if started_stream:
                    print()
                elif res["content"]:
                    print(strip_thinking(res["content"]))
                sess.render_md()
                u = res.get("usage") or {}
                pt = u.get("prompt_tokens") or runner.last_prompt_tokens
                ctx = llm.slot_ctx()
                pct = (pt / ctx * 100.0) if ctx else 0.0
                print(f"\x1b[2m[{pt/1000:.1f}k / {ctx/1000:.0f}k ctx ({pct:.1f}%) | {res['seconds']:.1f}s]\x1b[0m")
            except LLMCancelled:
                status.stop()
                if in_thinking:
                    print(file=sys.stderr, flush=True)
                sess.messages, _ = sanitize_messages(sess.messages)
                sess.render_md()
            except LLMError as e:
                status.stop()
                print(f"[zz] error: {e}", file=sys.stderr)
            finally:
                status.stop()
                in_turn = False
    finally:
        signal.signal(signal.SIGINT, prev_sigint)
        try:
            readline.write_history_file(str(hfile))
        except OSError:
            pass
        sess.render_md()
        summary = llm.format_usage_summary()
        if summary:
            print("\n" + summary)
        mcp.close()
        llm.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
