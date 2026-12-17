#!/usr/bin/env python3
"""Local server for the Boston bus tracker. Serves index.html and answers
POST /api/refresh by asking the local `claude` CLI for fresh destinations."""
import json, os, re, shutil, subprocess, sys, time
from http.server import ThreadingHTTPServer as HTTPServer, SimpleHTTPRequestHandler
import threading
import trip_prices

PORT = int(os.environ.get("PORT", sys.argv[1] if len(sys.argv) > 1 else 8787))
ROOT = os.path.dirname(os.path.abspath(__file__))
CLAUDE = shutil.which("claude")

def extract_json(text):
    try:
        return json.loads(text)
    except Exception:
        pass
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        try: return json.loads(m.group(1))
        except Exception: pass
    s, e = text.find("["), text.rfind("]")
    if s != -1 and e > s:
        return json.loads(text[s:e + 1])
    raise ValueError("no json")

class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=ROOT, **kw)

    def send_json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/trips":
            return self.send_json(200, trip_prices.status())
        return super().do_GET()

    def do_POST(self):
        if self.path == "/api/trips/check":
            if trip_prices._state["running"]:
                return self.send_json(409, {"code": "busy"})
            if time.time() - trip_prices._state["last_manual"] < trip_prices.MANUAL_COOLDOWN:
                return self.send_json(429, {"code": "cooldown"})
            threading.Thread(target=trip_prices.run_check, kwargs={"manual": True}, daemon=True).start()
            return self.send_json(202, {"code": "started"})
        if self.path != "/api/refresh":
            return self.send_json(404, {"code": "not_found"})
        if "application/json" not in self.headers.get("Content-Type", ""):
            return self.send_json(415, {"code": "invalid_request"})
        if not CLAUDE:
            return self.send_json(500, {"code": "cli_missing"})
        try:
            n = min(int(self.headers.get("Content-Length", 0)), 20000)
            prompt = str(json.loads(self.rfile.read(n))["prompt"])
        except Exception:
            return self.send_json(400, {"code": "invalid_request"})
        try:
            out = subprocess.run([CLAUDE, "-p", prompt, "--output-format", "text"],
                                 capture_output=True, text=True, timeout=180, cwd=ROOT)
        except subprocess.TimeoutExpired:
            return self.send_json(504, {"code": "timeout"})
        try:
            data = extract_json(out.stdout)
        except Exception:
            sys.stderr.write(out.stderr[-2000:])
            return self.send_json(502, {"code": "invalid_json"})
        self.send_json(200, {"data": data})

if __name__ == "__main__":
    trip_prices.start_background()
    print(f"Bus tracker running at http://localhost:{PORT}")
    HTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
