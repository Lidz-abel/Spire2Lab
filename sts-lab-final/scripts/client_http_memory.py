"""Exercise the production HTTP parser/handler without opening network sockets.

This transport does not measure TCP, SSH, Windows latency or service readiness.
"""
import io
import json
from types import SimpleNamespace

from policy_service import make_handler


class MemoryConnection:
    def __init__(self, raw):
        self.raw = raw
        self.response = bytearray()

    def makefile(self, mode, *args):
        if mode != "rb":
            raise ValueError(mode)
        return io.BytesIO(self.raw)

    def sendall(self, data):
        self.response.extend(data)

    def settimeout(self, seconds):
        pass


def request(policy, method, path, payload=None, *, headers=None, body=None):
    body = json.dumps(payload).encode() if body is None and payload is not None else (body or b"")
    fields = {"Host": "localhost", "Content-Type": "application/json", "Content-Length": str(len(body)), **(headers or {})}
    raw = (f"{method} {path} HTTP/1.0\r\n" + "".join(f"{k}: {v}\r\n" for k, v in fields.items()) + "\r\n").encode() + body
    conn = MemoryConnection(raw)
    make_handler(policy)(conn, ("127.0.0.1", 0), SimpleNamespace(server_name="memory", server_port=0))
    head, content = bytes(conn.response).split(b"\r\n\r\n", 1)
    status = int(head.split(b" ", 2)[1])
    return status, json.loads(content)
