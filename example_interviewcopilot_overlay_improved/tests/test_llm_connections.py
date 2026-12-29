"""Checks for the kept connections to OpenAI (llm_service.OpenAIConnections), against a small
local server. No real request.

    python tests/test_llm_connections.py
"""

from __future__ import annotations

import http.client
import http.server
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from llm_service import OpenAIConnections  # noqa: E402


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    served_on: list[int] = []  # client port of each request: the same port means the same connection
    close_after = False

    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers["Content-Length"]))
        close = Handler.close_after  # read before the reply: the test changes it right after
        Handler.served_on.append(self.client_address[1])
        status = 400 if body == b"bad" else 200
        reply = b'data: {"n": 1}\n\ndata: [DONE]\n\ntrailing\n'
        self.send_response(status)
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)
        if close:
            self.close_connection = True  # as a server does with a connection that sat idle

    def log_message(self, *args) -> None:
        pass


def main() -> None:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    class Local(OpenAIConnections):
        def _connect(self, timeout: float) -> http.client.HTTPConnection:
            connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=timeout)
            connection.connect()
            self.opened += 1
            return connection

    pool = Local()

    def ask(payload: bytes = b"{}", read_all: bool = True) -> int:
        with pool.post(payload, 5) as response:
            if read_all:
                response.read()
            else:
                response.readline()  # stop at the first event, as the stream reader does at [DONE]
            return response.status

    # The second and third requests go out on the first connection, also when the reader stopped early.
    assert ask() == 200 and ask(read_all=False) == 200 and ask() == 200
    assert pool.opened == 1 and pool.reused == 2 and len(set(Handler.served_on)) == 1
    # An error reply is a complete reply: the connection is still good.
    assert ask(b"bad") == 400 and ask() == 200 and pool.opened == 1
    # A failure while reading closes the connection: the next request gets a new one.
    try:
        with pool.post(b"{}", 5):
            raise RuntimeError("reader failed")
    except RuntimeError:
        pass
    assert pool.idle() == 0 and ask() == 200 and pool.opened == 2
    # The server closed a kept connection without telling: the request is sent again, unseen.
    Handler.close_after = True
    assert ask() == 200  # this reply is the last one on that connection
    Handler.close_after = False
    before = pool.opened
    status = ask()
    assert status == 200 and pool.opened == before + 1, (status, pool.opened, before, Handler.served_on)
    # Two requests at the same time use two connections, and both are kept afterwards.
    with pool.post(b"{}", 5) as first, pool.post(b"{}", 5) as second:
        first.read(), second.read()
    assert pool.idle() == 2
    # Ahead of time: connections are opened until `count` wait; old ones are replaced.
    pool.close()
    opened = pool.opened
    pool.prepare(2)
    assert pool.idle() == 2 and pool.opened == opened + 2
    pool.prepare(2)
    assert pool.opened == opened + 2
    pool.MAX_IDLE_SECONDS = -1.0  # everything counts as old
    pool.prepare(2)
    assert pool.idle() == 2 and pool.opened == opened + 4
    assert ask() == 200 and pool.opened == opened + 5  # too old to be trusted: not used
    pool.close()
    server.shutdown()
    print("all connection checks passed")


if __name__ == "__main__":
    main()
