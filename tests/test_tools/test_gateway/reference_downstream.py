"""Independent TLS reference that journals writes before answering."""

from __future__ import annotations

import json
import socket
import ssl
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock
from urllib.parse import parse_qs, urlsplit

from hecate_governance.action import tool_arguments_digest


class ReferenceHandler(BaseHTTPRequestHandler):
    """Apply test writes and serve immutable causal receipts over HTTPS."""

    lock = Lock()
    ledger: dict[str, dict] = {}
    writes = 0
    eligible: bool | None = None
    mode = "lost"

    def log_message(self, format, *args):
        """Keep the subprocess diagnostic output bounded."""

    def reply(self, data: dict, *, code: int = 200) -> None:
        """Return a JSON response."""
        payload = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_PATCH(self):
        """Write a record and persist its causal receipt before returning."""
        key = self.headers["Idempotency-Key"]
        args = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        arguments = {"record": self.path.rsplit("/", 1)[-1], **args}
        state = type(self)
        with self.lock:
            if key in self.ledger:
                self.reply(self.ledger[key])
                return
            state.writes += 1
            state.eligible = args["eligible"]
            receipt = {
                "action_key": key,
                "receipt_id": f"change-{state.writes}",
                "arguments_digest": tool_arguments_digest(arguments),
            }
            self.ledger[key] = receipt
            lose_reply = state.writes == 1
        if lose_reply:
            self.connection.shutdown(socket.SHUT_RDWR)
            self.connection.close()
            return
        self.reply(receipt)

    def do_GET(self):
        """Read an action receipt or the test service's current state."""
        url = urlsplit(self.path)
        state = type(self)
        with self.lock:
            if url.path == "/state":
                self.reply({"eligible": state.eligible, "writes": state.writes})
                return
            if url.path != "/journal":
                self.reply({}, code=404)
                return
            key = parse_qs(url.query)["action_key"][0]
            if state.mode == "unproven":
                # A matching resource state and echoed key are insufficient.
                self.reply(
                    {
                        "eligible": state.eligible,
                        "action_key": key,
                        "receipt_id": "unproven",
                        "arguments_digest": "0" * 64,
                    }
                )
                return
            if key not in self.ledger:
                self.reply({}, code=404)
                return
            self.reply(self.ledger[key])


def main() -> None:
    """Start the independent reference server and publish its ephemeral port."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(sys.argv[1], sys.argv[2])
    ReferenceHandler.mode = sys.argv[3]
    with ThreadingHTTPServer(("127.0.0.1", 0), ReferenceHandler) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        print(server.server_port, flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
