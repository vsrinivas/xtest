# zz

Minimal-dependency, terminal-native interactive CLI harness for local `llama-server` (Gemma 4).

## Install

```bash
python3 -m venv .venv
.venv/bin/pip install -e .
```

## Usage

```bash
.venv/bin/zz ping                # check server health, models, and n_ctx
.venv/bin/zz                     # start interactive REPL
.venv/bin/zz -c                  # resume most recent session in current directory
.venv/bin/zz -r [id]             # pick or jump to a saved session
.venv/bin/zz -p "explain @foo.c" # non-interactive one-shot / pipe mode
.venv/bin/zz --prompt-file task.md --read-only -o out.md  # run a prompt from a file in read-only mode and save output
.venv/bin/zz --read-only         # interactive REPL with edits & shell commands disabled
.venv/bin/zz review --git HEAD~1 --intent "..."
.venv/bin/zz search "mmu_interval_notifier"
.venv/bin/zz describe zz/llm.py
```

## REPL Highlights

- `/edit [seed]` (`/e`) — compose long prompts in `$VISUAL` / `$EDITOR`
- `/thinking [on|off]` — toggle dim-gray reasoning trace (or `--thinking`)
- `/read-only [on|off]` (`/ro`) — toggle read-only mode (or `--read-only` / `--ro`)
- `[d]iff` at edit/write prompts — open in `--diff-tool` / `$ZZ_DIFF` / `vimdiff`
- `/review`, `/search`, `/describe` — run goldfish review or code scout inside the session
- `/mcp [reconnect|enable|disable]` — inspect or manage `stdio` / `streamable-http` MCP servers

Example `mcpServers` entry in `~/.zz/config.json` for `local-web-fetch`:

```json
{
  "mcpServers": {
    "local-web-fetch": {
      "url": "http://127.0.0.1:8765/mcp",
      "tools": ["web_fetch", "archive_search", "archive_get", "archive_list"]
    }
  }
}
```
