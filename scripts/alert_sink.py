"""A webhook receiver for Alertmanager in the Compose stack, so the notification path is exercised.

Alertmanager posts every notification here (deploy/observability/alertmanager/alertmanager.yml).
The sink prints one JSON line per notification to stdout (``docker compose logs alert-sink``) and
keeps the payloads in memory:

    POST /alerts      what Alertmanager calls; answers 200
    POST /watchdog    the always-firing Watchdog heartbeat (its own Alertmanager route); counted,
                      not added to /received, so real notifications are not buried under it
    GET  /watchdog    {"count": n, "seconds_since_last": s or null}: how many heartbeats arrived
                      and how long ago the last one did
    GET  /received    every payload received so far, as a JSON list
    GET  /healthz     liveness

It listens inside the Compose network only (no published port). It is not a notifier: replace the
receiver with Slack, e-mail or PagerDuty to page someone, and drop this service.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RECEIVED: list[dict] = []
WATCHDOG: dict[str, float | int | None] = {"count": 0, "last": None}
LOCK = threading.Lock()
MAX_BODY_BYTES = 1_000_000
MAX_KEPT = 500


class Handler(BaseHTTPRequestHandler):
    def _reply(
        self, status: int, body: bytes = b"{}", content_type: str = "application/json"
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802 (http.server API)
        if self.path not in ("/alerts", "/watchdog"):
            self._reply(404)
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY_BYTES:
            self._reply(413)
            return
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self._reply(400)
            return
        if self.path == "/watchdog":
            with LOCK:
                WATCHDOG["count"] = int(WATCHDOG["count"] or 0) + 1
                WATCHDOG["last"] = time.monotonic()
            print(json.dumps({"event": "watchdog"}), flush=True)
            self._reply(200)
            return
        with LOCK:
            RECEIVED.append(payload)
            del RECEIVED[:-MAX_KEPT]
        alerts = payload.get("alerts", []) if isinstance(payload, dict) else []
        print(
            json.dumps(
                {
                    "event": "notification",
                    "status": payload.get("status") if isinstance(payload, dict) else None,
                    "alerts": [
                        {
                            "alertname": alert.get("labels", {}).get("alertname"),
                            "status": alert.get("status"),
                        }
                        for alert in alerts
                    ],
                }
            ),
            flush=True,
        )
        self._reply(200)

    def do_GET(self) -> None:  # noqa: N802 (http.server API)
        if self.path == "/healthz":
            self._reply(200)
        elif self.path == "/watchdog":
            with LOCK:
                last = WATCHDOG["last"]
                body = json.dumps(
                    {
                        "count": WATCHDOG["count"],
                        "seconds_since_last": None if last is None else time.monotonic() - last,
                    }
                ).encode()
            self._reply(200, body)
        elif self.path == "/received":
            with LOCK:
                body = json.dumps(RECEIVED).encode()
            self._reply(200, body)
        else:
            self._reply(404)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return  # the notification line above is the log


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 5001
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)  # noqa: S104 (container network)
    print(json.dumps({"event": "listening", "port": port}), flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
