#!/usr/bin/env python3
"""YTsavio self-hosted backend entry point (stdlib WSGI server).

Run behind Caddy (HTTPS) on the VPS; binds localhost by default.
Env: HOST, PORT, PUBLIC_BASE_URL, MAX_DURATION_SECONDS, MAX_FILE_BYTES,
INFO_RATE_PER_MIN, DOWNLOAD_RATE_PER_MIN, MAX_CONCURRENT_DOWNLOADS,
DOWNLOAD_TMP_DIR. See README.md / .env.example.
"""
import os
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIServer, make_server

from ytsavio_server.http_app import make_app


class ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    with make_server(host, port, make_app(),
                     server_class=ThreadingWSGIServer) as server:
        print("ytsavio-api listening on %s:%d" % (host, port), flush=True)
        server.serve_forever()
