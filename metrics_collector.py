#!/usr/bin/env python3
"""
metrics_collector.py
---------------------

Collect token usage metrics from one or more llama.cpp servers.

Usage:
  python metrics_collector.py \
      --endpoint gemma4 http://localhost:7861/metrics?model=gemma-4-31b-it \
      --endpoint gpt20b http://localhost:7861/metrics?model=gpt-oss-20b

Or supply a comma‑separated list:
  python metrics_collector.py --endpoints gemma4=http://...,gpt20b=http://...

The collector writes a raw log file (raw_metrics.log) with one line per request
that includes the endpoint name, and keeps cumulative state in a JSON file
(metrics_state.json).  The HTTP API (default port 4901) serves a JSON object
containing the aggregated metrics for all configured endpoints.
"""

import argparse
import json
import os
import sys
import tempfile
import time
import threading
import traceback
from datetime import datetime
from http.server import HTTPServer, BaseHTTPRequestHandler
import urllib.request
import urllib.error

# Configuration
# Empty means "not configured": main() requires an explicit --token or
# METRICS_COLLECTOR_AUTH_TOKEN and refuses to start with a guessed default
AUTH_TOKEN = os.getenv("METRICS_COLLECTOR_AUTH_TOKEN", "")


class AuthError(Exception):
    """The upstream rejected our token (HTTP 401/403).

    A configuration error, not a transient failure: metrics_loop() exits
    the process loudly instead of retrying a bad credential forever.
    """
STATE_FILE = "metrics_state.json"
LOG_FILE = "raw_metrics.log"
FETCH_INTERVAL = 600  # 10 minutes
API_PORT = 4901

# Global state: mapping endpoint name -> state dict
state = {}
state_lock = threading.Lock()
# Serializes whole fetch_metrics() passes: upstream reads happen outside
# state_lock, so without this two concurrent passes can interleave and the
# older snapshot can be misread as a counter reset.
fetch_lock = threading.Lock()

# Required keys of a per-endpoint state entry. The only supported on-disk
# format is a JSON object mapping endpoint name -> such an entry.
_ENTRY_KEYS = ("cumulative_input", "cumulative_output", "last_input", "last_output", "start_time")


def _is_valid_entry(entry) -> bool:
    """True iff entry is a per-endpoint state dict in the current format."""
    if not isinstance(entry, dict) or set(entry) != set(_ENTRY_KEYS):
        return False
    for key in ("cumulative_input", "cumulative_output"):
        if not isinstance(entry[key], (int, float)) or isinstance(entry[key], bool):
            return False
    for key in ("last_input", "last_output"):
        if entry[key] is not None and (not isinstance(entry[key], (int, float)) or isinstance(entry[key], bool)):
            return False
    return entry["start_time"] is None or isinstance(entry["start_time"], str)

# Endpoints to query: name -> url
ENDPOINTS: dict[str, str] = {}


def load_state() -> None:
    """Load cumulative state from STATE_FILE if present.

    Only the current format is supported: a JSON object mapping endpoint
    name -> entry (see _ENTRY_KEYS). Anything else -- including the old
    pre-multi-endpoint flat format, whose top-level keys are entry fields
    rather than endpoint names -- is discarded rather than reinterpreted,
    so a bad file can never crash the handler or pollute the state.
    """
    global state
    if not os.path.exists(STATE_FILE):
        return
    try:
        with open(STATE_FILE, "r") as f:
            data = json.load(f)
    except Exception as e:
        print(f"Error loading state from {STATE_FILE}: {e}; starting fresh.")
        return
    if not isinstance(data, dict):
        print(f"{STATE_FILE} does not contain a JSON object; starting fresh.")
        return
    valid = {}
    for name, entry in data.items():
        if _is_valid_entry(entry):
            valid[name] = entry
        else:
            print(f"Dropping invalid state entry for {name!r} in {STATE_FILE}.")
    if len(valid) != len(data):
        print(f"Loaded {len(valid)} of {len(data)} state entries from {STATE_FILE}.")
    state = valid


def save_state() -> None:
    """Persist the current state to STATE_FILE atomically.

    Writes to a temp file in the same directory, fsyncs, then os.replace()s
    it over STATE_FILE, so a crash mid-write can never leave a truncated
    state file (which load_state() would otherwise discard, losing all
    cumulative history). The temp file is removed if the write fails.
    """
    with state_lock:
        tmp_path = None
        try:
            directory = os.path.dirname(os.path.abspath(STATE_FILE))
            with tempfile.NamedTemporaryFile(
                mode="w", dir=directory, prefix=".metrics_state.", suffix=".tmp", delete=False
            ) as f:
                tmp_path = f.name
                json.dump(state, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, STATE_FILE)
            tmp_path = None  # Renamed; nothing left to clean up.
        except Exception as e:
            print(f"Error saving state to {STATE_FILE}: {e}")
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass


def parse_metric(text: str, metric_name: str) -> float | None:
    """Return the numeric value of the given metric in the metrics text."""
    for line in text.splitlines():
        if line.startswith(metric_name):
            parts = line.split()
            if len(parts) >= 2:
                try:
                    return float(parts[1])
                except ValueError:
                    return None
    return None


def fetch_metrics() -> None:
    """Query all configured endpoints and update cumulative state.

    Serialized on fetch_lock: upstream reads happen outside state_lock, so
    concurrent passes could otherwise interleave and an older snapshot
    would be misread as a counter reset. Overlapping polls therefore wait
    for the in-flight pass instead of racing it.
    """
    with fetch_lock:
        _fetch_metrics_locked()


def _fetch_metrics_locked() -> None:
    global state
    for name, url in ENDPOINTS.items():
        req = urllib.request.Request(url)
        req.add_header("Authorization", f"Bearer {AUTH_TOKEN}")
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                text = response.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                # Bad/missing credential: fail loudly, do not keep polling
                # with a token the server has already rejected.
                print(
                    f"FATAL: {name} at {url} returned HTTP {e.code} "
                    f"(unauthorized). Check --token / METRICS_COLLECTOR_AUTH_TOKEN.",
                    file=sys.stderr,
                )
                raise AuthError(f"{name}: HTTP {e.code} from {url}") from e
            # Any other HTTP error (e.g. 404/503 for a model that is not
            # currently available) affects only this endpoint.
            print(f"[{datetime.now()}] Error fetching {name} at {url}: HTTP {e.code}")
            continue
        except Exception as e:
            print(f"[{datetime.now()}] Error fetching {name} at {url}: {e}")
            continue

        input_tokens = parse_metric(text, "llamacpp:prompt_tokens_total")
        output_tokens = parse_metric(text, "llamacpp:tokens_predicted_total")
        if input_tokens is None or output_tokens is None:
            print(f"[{datetime.now()}] Failed to parse metrics from {name}")
            continue

        # Log raw data
        try:
            load_avg = os.getloadavg()
        except (AttributeError, OSError):
            load_avg = [0, 0, 0]
        # The raw log is best-effort: a log failure must not abort the
        # state update or the remaining endpoints.
        try:
            with open(LOG_FILE, "a") as f:
                f.write(f"[{datetime.now()}], {name}, {load_avg}, {input_tokens}, {output_tokens}\n")
        except Exception as e:
            print(f"[{datetime.now()}] Warning: could not write to {LOG_FILE}: {e}", file=sys.stderr)

        # Update cumulative state
        with state_lock:
            entry = state.get(name)
            if not _is_valid_entry(entry):
                # New endpoint, or a state entry that is not in the current
                # format (legacy/invalid entries are not carried forward).
                entry = None
            if entry is None:
                # Initialize new entry
                entry = {
                    "cumulative_input": input_tokens,
                    "cumulative_output": output_tokens,
                    "last_input": input_tokens,
                    "last_output": output_tokens,
                    "start_time": datetime.now().isoformat(),
                }
                state[name] = entry
            else:
                # Input tokens. last_* is None means "no baseline for this
                # counter yet" -- e.g. a state file hand-seeded with an old
                # history (cumulative_* pre-filled, last_* null). Add the
                # whole current counter to the seeded history, like the
                # reset branch below, rather than overwriting it.
                if entry["last_input"] is None:
                    entry["cumulative_input"] += input_tokens
                elif input_tokens < entry["last_input"]:
                    entry["cumulative_input"] += input_tokens
                else:
                    entry["cumulative_input"] += (input_tokens - entry["last_input"])
                entry["last_input"] = input_tokens

                # Output tokens (same None-baseline rule as input)
                if entry["last_output"] is None:
                    entry["cumulative_output"] += output_tokens
                elif output_tokens < entry["last_output"]:
                    entry["cumulative_output"] += output_tokens
                else:
                    entry["cumulative_output"] += (output_tokens - entry["last_output"])
                entry["last_output"] = output_tokens

                # Start time remains the first time we saw this endpoint
                if entry["start_time"] is None:
                    entry["start_time"] = datetime.now().isoformat()

            # Snapshot under the lock; printing state[name] after releasing
            # it could report another pass's values.
            updated_input = entry["cumulative_input"]
            updated_output = entry["cumulative_output"]

        print(
            f"[{datetime.now()}] {name} metrics updated. Total Input: {updated_input:.0f}, Total Output: {updated_output:.0f}"
        )

    # Persist after all endpoints processed
    save_state()


def metrics_loop() -> None:
    """Periodically fetch metrics from all endpoints.

    A bad pass (unreachable/unavailable model, log or state error) must not
    stop collection: log it and poll again next interval. Only an auth
    failure is fatal, since retrying a rejected credential never helps.
    """
    while True:
        try:
            fetch_metrics()
        except AuthError as e:
            print(f"FATAL: {e}. Exiting.", file=sys.stderr)
            sys.stdout.flush()
            sys.stderr.flush()
            os._exit(1)
        except Exception:
            print(f"[{datetime.now()}] Unexpected error in fetch_metrics; continuing.", file=sys.stderr)
            traceback.print_exc()
        time.sleep(FETCH_INTERVAL)


class MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/metrics":
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            # Prepare aggregated metrics
            with state_lock:
                try:
                    load_avg = os.getloadavg()
                except (AttributeError, OSError):
                    load_avg = [0, 0, 0]
                metrics = {}
                for name, entry in state.items():
                    metrics[name] = {
                        "cumulative_input_tokens": entry.get("cumulative_input", 0.0),
                        "cumulative_output_tokens": entry.get("cumulative_output", 0.0),
                        "recording_started": entry.get("start_time"),
                    }
                response_data = {"loadavg": load_avg, "metrics": metrics}
            self.wfile.write(json.dumps(response_data).encode("utf-8"))
        else:
            self.send_response(404)
            self.end_headers()


def parse_endpoints_from_args(args: argparse.Namespace) -> dict[str, str]:
    """Build a name->url mapping from CLI arguments."""
    endpoints: dict[str, str] = {}
    # --endpoints comma separated list
    if args.endpoints:
        for pair in args.endpoints.split(','):
            if not pair:
                continue
            if '=' not in pair:
                print(f"Invalid endpoint pair: {pair}. Expected name=url")
                sys.exit(1)
            name, url = pair.split('=', 1)
            endpoints[name.strip()] = url.strip()
    return endpoints


def main():
    global AUTH_TOKEN, FETCH_INTERVAL, API_PORT
    parser = argparse.ArgumentParser(description="Collect llama.cpp token metrics for multiple endpoints.")
    parser.add_argument(
        "--endpoints",
        type=str,
        help="Comma separated list of name=url pairs.",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=FETCH_INTERVAL,
        help="Fetch interval in seconds.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=API_PORT,
        help="HTTP API listening port.",
    )
    parser.add_argument(
        "--token",
        type=str,
        default=None,
        help="Bearer token for the upstream llama.cpp servers. Overrides "
        "METRICS_COLLECTOR_AUTH_TOKEN. Required: the collector refuses to "
        "start without a token rather than guessing one.",
    )
    args = parser.parse_args()

    # Honor the CLI flags (previously parsed but never assigned, so the
    # hardcoded defaults always won).
    if args.interval <= 0:
        parser.error("--interval must be positive")
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    FETCH_INTERVAL = args.interval
    API_PORT = args.port

    # Fail loudly on a missing token instead of polling with a guessed
    # default and collecting nothing.
    token = args.token or os.environ.get("METRICS_COLLECTOR_AUTH_TOKEN", "")
    if not token:
        parser.error("no auth token configured: pass --token or set METRICS_COLLECTOR_AUTH_TOKEN")
    AUTH_TOKEN = token

    global ENDPOINTS
    ENDPOINTS = parse_endpoints_from_args(args)
    if not ENDPOINTS:
        print("No endpoints specified. Use --endpoints to configure.")
        sys.exit(1)

    load_state()

    # The collector thread fetches immediately on start, so no separate
    # initial fetch here -- that duplicate pass raced the thread's first
    # pass and double-logged every startup poll.
    collector_thread = threading.Thread(target=metrics_loop, daemon=True)
    collector_thread.start()

    # Start API server
    server_address = ("", API_PORT)
    httpd = HTTPServer(server_address, MetricsHandler)
    print(f"Serving metrics on port {API_PORT}...")
    httpd.serve_forever()


if __name__ == "__main__":
    main()
