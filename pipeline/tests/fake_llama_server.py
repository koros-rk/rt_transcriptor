"""Stand-in for llama-server: same CLI flags, /health (503 first), /apply-template, SSE /completion.

The reply text comes from $FAKE_LLAMA_REPLY; every request is appended to $FAKE_LLAMA_LOG.
"""

import argparse
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ap = argparse.ArgumentParser()
for f in ("-m", "--host", "--port", "--api-key-file", "-c", "--parallel", "-ngl", "--reasoning-budget"):
    ap.add_argument(f, required=True)
ap.add_argument("--jinja", action="store_true", required=True)
ap.add_argument("--no-webui", action="store_true")
a = ap.parse_args()
KEY = open(a.api_key_file).read().strip()
T0 = time.time()


def note(rec):
    with open(os.environ["FAKE_LLAMA_LOG"], "a") as f:
        f.write(json.dumps(rec) + "\n")


class H(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path == "/health":
            return self._json(503 if time.time() - T0 < 0.6 else 200, {"status": "ok"})
        self._json(404, {})

    def do_POST(self):
        if self.headers.get("Authorization") != f"Bearer {KEY}":
            return self._json(401, {"error": "bad key"})
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        note({"path": self.path, "body": body})
        if self.path == "/apply-template":
            return self._json(200, {"prompt": "<|user|>" + body["messages"][0]["content"] + "<|assistant|>"})
        if self.path == "/completion":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            toks = json.loads(os.environ["FAKE_LLAMA_REPLY"])[: body["n_predict"]]
            try:
                for i, t in enumerate(toks):
                    self.wfile.write(f"data: {json.dumps({'content': t, 'stop': False})}\n\n".encode())
                    self.wfile.flush()
                self.wfile.write(f"data: {json.dumps({'content': '', 'stop': True, 'tokens_predicted': len(toks)})}\n\n".encode())
                note({"done": len(toks)})
            except (BrokenPipeError, ConnectionResetError):
                note({"aborted": True})
            return
        self._json(404, {})


assert a.host == "127.0.0.1"
ThreadingHTTPServer((a.host, int(a.port)), H).serve_forever()
