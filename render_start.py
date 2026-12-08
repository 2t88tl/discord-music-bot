# -*- coding: utf-8 -*-
"""Render entrypoint: tiny HTTP server (keeps the free Web Service reachable) + the Discord bot."""
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer


class _Handler(BaseHTTPRequestHandler):
    def _respond(self, with_body: bool) -> None:
        body = b"OK"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if with_body:
            self.wfile.write(body)

    def do_GET(self) -> None:
        self._respond(True)

    def do_HEAD(self) -> None:
        self._respond(False)

    def log_message(self, *args) -> None:  # keep logs clean
        pass


def _serve() -> None:
    port = int(os.environ.get("PORT", "10000"))
    HTTPServer(("0.0.0.0", port), _Handler).serve_forever()


threading.Thread(target=_serve, daemon=True).start()

import main  # noqa: E402

main.main()
