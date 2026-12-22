#!/usr/bin/env python3
"""Demo server for Xiaomi-OCR-0 field extraction.

One page: upload an image, the browser POSTs it to /api/vlm, webapp/vlm.py
sends the page to a local llama-server (OpenAI-compatible /v1/chat/completions)
and the field table comes back as JSON.

    ./run.sh webapp/server.py --host 127.0.0.1 --port 8765

Only stdlib + Pillow (vlm.py does the downscale) are needed.
"""
import base64, json, os, sys
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import vlm

STATIC = {"/": "index.html", "": "index.html", "/index.html": "index.html"}
TOKEN = None
MAX_BODY = 40 * 1024 * 1024  # 40 MB upload cap


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _authed(self):
        if not TOKEN:
            return True
        h = self.headers.get("Authorization", "")
        if h.startswith("Bearer ") and h[7:].strip() == TOKEN:
            return True
        q = self.path.split("?", 1)[1] if "?" in self.path else ""
        return any(p == f"token={TOKEN}" for p in q.split("&"))

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._authed():
            return self._send(401, {"error": "unauthorized"})
        path = self.path.split("?")[0]
        if path == "/health":
            return self._send(200, {"ok": True})
        name = STATIC.get(path)
        if not name:
            return self._send(404, {"error": "not found"})
        with open(os.path.join(HERE, name), "rb") as f:
            self._send(200, f.read(), "text/html; charset=utf-8")

    def do_POST(self):
        if not self._authed():
            return self._send(401, {"error": "unauthorized"})
        if self.path != "/api/vlm":
            return self._send(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length", 0))
            if n <= 0 or n > MAX_BODY:
                return self._send(413, {"error": "bad Content-Length"})
            payload = json.loads(self.rfile.read(n) or b"{}")
            data = payload.get("image_b64", "")
            if "," in data:
                data = data.split(",", 1)[1]
            raw = base64.b64decode(data)
            mode = payload.get("mode", "split")
            url = payload.get("url") or vlm.DEFAULT_URL
            conf = bool(payload.get("confidence", True))
            # VLM path reads the unmasked page by design (masking is not built).
            return self._send(200, vlm.analyze(raw, url=url, mode=mode,
                                               confidence=conf))
        except Exception as e:
            return self._send(500, {"error": f"{type(e).__name__}: {e}"})


if __name__ == "__main__":
    import argparse, socket
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1",
                    help="127.0.0.1 = this machine only; 0.0.0.0 = every interface")
    ap.add_argument("--token", default=None,
                    help="optional shared secret; accepted as ?token= or Authorization: Bearer")
    a = ap.parse_args()
    TOKEN = a.token

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        lan = s.getsockname()[0]
    except Exception:
        lan = "?"
    finally:
        s.close()

    print(f"serving on http://127.0.0.1:{a.port}")
    if a.host == "0.0.0.0":
        print(f"also reachable at http://{lan}:{a.port}")
    print(f"VLM endpoint: {vlm.DEFAULT_URL}")
    print(f"auth: {'token required' if TOKEN else 'NONE - open to anyone who can reach the port'}")
    ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()
