"""The pod's page on your home WiFi.

  GET  /                                   the page
  GET  /api/status                         everything, as JSON (for the Net later)
  POST /api/action  {"action": ...}        buttons; needs the PIN if one is set
  POST /api/sim     {...}                  simulator only: make it rain, etc.
  GET  /api/v1/safetymonitor/0/issafe      Alpaca-style: true while the pod is
                                           open and fit to observe

The page only ever ASKS. The Pico lid guard still decides whether the lid
may open. Keep this on your home network: don't forward the port on your
router.
"""

import hmac
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "page.html")
MAX_BODY = 4096


class PodServer:
    def __init__(self, controller, lock, port, pin="", sim=None):
        self.controller = controller
        self.lock = lock
        self.pin = pin or ""
        self.sim = sim               # a Simulator, or None on the real pod
        self.port = port
        self.alpaca_tx = 0
        handler = self._make_handler()
        self.httpd = ThreadingHTTPServer(("0.0.0.0", port), handler)  # LAN page by design
        self.httpd.daemon_threads = True

    def serve_in_background(self):
        t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        t.start()
        return t

    def shutdown(self):
        self.httpd.shutdown()

    # ----------------------------------------------------------------------
    def status(self):
        with self.lock:
            s = dict(self.controller.summary)
        s["pin_required"] = bool(self.pin)
        s["sim"] = self.sim.state() if self.sim else None
        return s

    def pin_ok(self, given):
        if not self.pin:
            return True
        return hmac.compare_digest(str(given or "").encode(), self.pin.encode())

    def action(self, body):
        action = str(body.get("action", ""))
        kw = {k: body.get(k) for k in ("ms", "name", "value")}
        with self.lock:
            ok, msg = self.controller.request(action, **kw)
        return {"ok": ok, "message": msg}

    def issafe(self, query):
        self.alpaca_tx += 1
        s = self.controller.summary
        client_tx = 0
        for part in query.split("&"):
            if part.lower().startswith("clienttransactionid="):
                try:
                    client_tx = int(part.split("=", 1)[1])
                except ValueError:
                    pass
        return {"Value": bool(s.get("observing_ok")), "ClientTransactionID": client_tx,
                "ServerTransactionID": self.alpaca_tx, "ErrorNumber": 0, "ErrorMessage": ""}

    def _make_handler(self):
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):   # keep the journal quiet
                pass

            def _send(self, code, body, ctype="application/json"):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                if n <= 0 or n > MAX_BODY:
                    return {}
                try:
                    data = json.loads(self.rfile.read(n).decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    return {}
                return data if isinstance(data, dict) else {}

            def do_GET(self):
                path, _, query = self.path.partition("?")
                if path in ("/", "/index.html"):
                    with open(PAGE, "rb") as f:
                        return self._send(200, f.read(), "text/html; charset=utf-8")
                if path == "/api/status":
                    return self._send(200, server.status())
                if path.lower() == "/api/v1/safetymonitor/0/issafe":
                    return self._send(200, server.issafe(query))
                return self._send(404, {"error": "not found"})

            def do_POST(self):
                body = self._body()
                if not server.pin_ok(self.headers.get("X-Pod-Pin")):
                    return self._send(403, {"ok": False, "message": "Wrong or missing PIN"})
                if self.path == "/api/action":
                    return self._send(200, server.action(body))
                if self.path == "/api/sim":
                    if not server.sim:
                        return self._send(404, {"error": "only in the simulator"})
                    return self._send(200, server.sim.set(body))
                return self._send(404, {"error": "not found"})

        return Handler
