import urllib.request
import urllib.error
import time
import json
import os
import threading
from datetime import datetime
from http.server import HTTPServer, BaseHTTPRequestHandler

# Configuration
METRICS_URL = "http://192.168.1.70:7861/metrics?model=gemma-4-31b-it"
AUTH_TOKEN = "xx"
STATE_FILE = "metrics_state.json"
LOG_FILE = "raw_metrics.log"
FETCH_INTERVAL = 300  # 5 minutes
API_PORT = 7862

# Global state
state = {
    "start_time": None,
    "cumulative_input": 0.0,
    "cumulative_output": 0.0,
    "last_input": None,
    "last_output": None,
}
state_lock = threading.Lock()

def load_state():
    global state
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, 'r') as f:
                loaded = json.load(f)
                state.update(loaded)
        except Exception as e:
            print(f"Error loading state: {e}")

def save_state():
    with state_lock:
        try:
            with open(STATE_FILE, 'w') as f:
                json.dump(state, f, indent=2)
        except Exception as e:
            print(f"Error saving state: {e}")

def parse_metric(text, metric_name):
    for line in text.splitlines():
        if line.startswith(metric_name):
            parts = line.split()
            if len(parts) >= 2:
                try:
                    return float(parts[1])
                except ValueError:
                    return None
    return None

def fetch_metrics():
    global state
    req = urllib.request.Request(METRICS_URL)
    req.add_header("Authorization", f"Bearer {AUTH_TOKEN}")

    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            text = response.read().decode('utf-8')

        input_tokens = parse_metric(text, "llamacpp:prompt_tokens_total")
        output_tokens = parse_metric(text, "llamacpp:tokens_predicted_total")

        if input_tokens is None or output_tokens is None:
            print(f"[{datetime.now()}] Failed to parse metrics from response")
            return

        # Log raw data
        try:
            load_avg = os.getloadavg()
        except (AttributeError, OSError):
            load_avg = [0, 0, 0]

        with open(LOG_FILE, 'a') as f:
            f.write(f"[{datetime.now()}], {load_avg}, {input_tokens}, {output_tokens}\n")

        with state_lock:
            if state["start_time"] is None:
                state["start_time"] = datetime.now().isoformat()

            # Handle Input Tokens
            if state["last_input"] is None:
                state["cumulative_input"] = input_tokens
            elif input_tokens < state["last_input"]:
                state["cumulative_input"] += input_tokens
            else:
                state["cumulative_input"] += (input_tokens - state["last_input"])
            state["last_input"] = input_tokens

            # Handle Output Tokens
            if state["last_output"] is None:
                state["cumulative_output"] = output_tokens
            elif output_tokens < state["last_output"]:
                state["cumulative_output"] += output_tokens
            else:
                state["cumulative_output"] += (output_tokens - state["last_output"])
            state["last_output"] = output_tokens

        save_state()
        print(f"[{datetime.now()}] Metrics updated. Total Input: {state['cumulative_input']}, Total Output: {state['cumulative_output']}")

    except Exception as e:
        print(f"[{datetime.now()}] Error fetching metrics: {e}")

def metrics_loop():
    while True:
        fetch_metrics()
        time.sleep(FETCH_INTERVAL)

class MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/metrics':
            self.send_response(200)
            self.send_header('Content-type', 'application/json')
            self.end_headers()

            with state_lock:
                try:
                    load_avg = os.getloadavg()
                except (AttributeError, OSError):
                    load_avg = [0, 0, 0]

                response_data = {
                    "loadavg": load_avg,
                    "cumulative_input_tokens": state["cumulative_input"],
                    "cumulative_output_tokens": state["cumulative_output"],
                    "recording_started": state["start_time"]
                }

            self.wfile.write(json.dumps(response_data).encode('utf-8'))
        else:
            self.send_response(404)
            self.end_headers()

if __name__ == "__main__":
    load_state()

    # Start collector thread
    collector_thread = threading.Thread(target=metrics_loop, daemon=True)
    collector_thread.start()

    # Initial fetch
    fetch_metrics()

    # Start API server
    server_address = ('', API_PORT)
    httpd = HTTPServer(server_address, MetricsHandler)
    print(f"Serving metrics on port {API_PORT}...")
    httpd.serve_forever()
