# SPDX-License-Identifier: FSL-1.1-ALv2
"""`freshkey demo-vendor [--port 8765]`: a stand-in vendor key API on this machine, so the local quickstart runs the
whole lifecycle (mint, verify, write, status, revoke) offline. Standard library only; it listens on 127.0.0.1 and
keeps its keys in memory, so stopping it forgets every key it minted.

| Request | Token | Answer |
| --- | --- | --- |
| `POST /v1/keys` | admin | 201 `{"data": {"id": "key_...", "secret": "..."}}` |
| `GET /v1/keys` | admin | 200 `{"data": [{"id": "key_..."}, ...]}` |
| `DELETE /v1/keys/<id>` | admin | 204, or 404 for a key it does not hold |
| `GET /v1/me` | any live key | 200 `{"id": "key_..."}` |

Tokens go in `Authorization: Bearer <token>`; anything else is a 401. It starts with one key, `key_seed`, whose value
is `SEED_KEY`, and accepts `ADMIN_TOKEN` as the admin token. Both are fixed demo strings that grant nothing anywhere
else."""

import argparse
import json
import secrets
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ADMIN_TOKEN = "demo-admin-token"
SEED_ID = "key_seed"
SEED_KEY = "demo-key-seed"
DEFAULT_PORT = 8765
KEY_PATH = "/v1/keys/"


class DemoVendor:
    def __init__(self):
        self._keys = {SEED_ID: SEED_KEY}
        self._lock = threading.Lock()

    def mint(self) -> tuple[str, str]:
        key_id, value = f"key_{secrets.token_hex(4)}", f"demo-key-{secrets.token_hex(16)}"
        with self._lock:
            self._keys[key_id] = value
        return key_id, value

    def ids(self) -> list[str]:
        with self._lock:
            return list(self._keys)

    def delete(self, key_id: str) -> bool:
        with self._lock:
            return self._keys.pop(key_id, None) is not None

    def owner(self, token: str) -> str | None:
        with self._lock:
            return next((key_id for key_id, value in self._keys.items() if secrets.compare_digest(value, token)), None)


def handler(vendor: DemoVendor) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _token(self) -> str:
            return self.headers.get("Authorization", "").removeprefix("Bearer ")

        def _admin(self) -> bool:
            return secrets.compare_digest(self._token(), ADMIN_TOKEN)

        def _answer(self, status: int, document: dict | None = None) -> None:
            body = json.dumps(document).encode() if document is not None else b""
            self.send_response(status)
            if body:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/v1/me":
                key_id = vendor.owner(self._token())
                return self._answer(200, {"id": key_id}) if key_id else self._answer(401)
            if self.path == "/v1/keys":
                if not self._admin():
                    return self._answer(401)
                return self._answer(200, {"data": [{"id": key_id} for key_id in vendor.ids()]})
            self._answer(404)

        def do_POST(self):
            if self.path != "/v1/keys":
                return self._answer(404)
            if not self._admin():
                return self._answer(401)
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            key_id, value = vendor.mint()
            self._answer(201, {"data": {"id": key_id, "secret": value}})

        def do_DELETE(self):
            if not self.path.startswith(KEY_PATH):
                return self._answer(404)
            if not self._admin():
                return self._answer(401)
            self._answer(204 if vendor.delete(self.path.removeprefix(KEY_PATH)) else 404)

        def log_message(self, format, *args):
            print(f"demo-vendor: {format % args}", file=sys.stderr)

    return Handler


def server(port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    return ThreadingHTTPServer(("127.0.0.1", port), handler(DemoVendor()))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="freshkey demo-vendor",
        description="A stand-in vendor key API on 127.0.0.1 for the local quickstart. Keys live in memory only.",
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"default {DEFAULT_PORT}")
    args = parser.parse_args(argv)
    try:
        running = server(args.port)
    except OSError as error:
        print(
            f"freshkey demo-vendor: cannot listen on 127.0.0.1:{args.port} ({error.strerror}); stop what holds it or "
            "pass --port <n>, and point the registry's base_url at the new port",
            file=sys.stderr,
        )
        return 1
    with running:
        print(f"demo-vendor: listening on http://127.0.0.1:{running.server_address[1]}; Ctrl-C stops it", file=sys.stderr)
        try:
            running.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0
