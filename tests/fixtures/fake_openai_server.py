"""A stand-in OpenAI-compatible model server for provider gateway tests (no model, no GPU).

usage: python fake_openai_server.py --port N --name NAME [--key-env VAR] [--slow-start SECONDS]
"""
from __future__ import annotations

import argparse
import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

parser = argparse.ArgumentParser()
parser.add_argument("--port", type=int, required=True)
parser.add_argument("--name", required=True)
parser.add_argument("--key-env")
parser.add_argument("--slow-start", type=float, default=0.0)
args = parser.parse_args()
key = os.environ.get(args.key_env) if args.key_env else None
ready_at = time.monotonic() + args.slow_start


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *_):
        pass

    def _send(self, status, value, content_type="application/json"):
        body = value if isinstance(value, bytes) else json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            return self._send(200 if time.monotonic() >= ready_at else 503, {"status": "ok"})
        if self.path == "/v1/models":
            return self._send(200, {"data": [{"id": args.name}]})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        if key and self.headers.get("Authorization") != f"Bearer {key}":
            return self._send(401, {"error": "bad key"})
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        text = f"{args.name}:{payload.get('model')}"
        usage = {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14}
        timings = {"prompt_n": 11, "prompt_ms": 5.0, "predicted_n": 3, "predicted_ms": 6.0}
        if not payload.get("stream"):
            received = [tool.get("function", {}).get("name") for tool in payload.get("tools") or []]
            system = [m.get("content") for m in payload.get("messages") or [] if m.get("role") == "system"]
            return self._send(200, {"choices": [{"message": {"role": "assistant", "content": text}}],
                                    "usage": usage, "timings": timings, "received_tools": received,
                                    "received_system": system})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for piece in (args.name, ":", payload.get("model")):
            chunk = {"choices": [{"delta": {"content": piece}}]}
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.flush()
        final = {"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": usage, "timings": timings}
        self.wfile.write(f"data: {json.dumps(final)}\n\ndata: [DONE]\n\n".encode())
        return None


ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()
