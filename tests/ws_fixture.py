"""Small RFC 6455 fixture for read-only synthetic newHeads notifications."""

import base64
from dataclasses import dataclass
import hashlib
import json
from socketserver import StreamRequestHandler, ThreadingTCPServer
import struct
from threading import Event, Lock, Thread


GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
SUBSCRIPTION = "0x123"
SUBSCRIBE = {"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe", "params": ["newHeads"]}


def head_hint(block):
    return {
        "jsonrpc": "2.0",
        "method": "eth_subscription",
        "params": {
            "subscription": SUBSCRIPTION,
            "result": {"number": hex(block.height), "hash": block.hash, "parentHash": block.parent_hash},
        },
    }


def server_frame(payload, opcode=1):
    length = len(payload)
    if length <= 125:
        return bytes((0x80 | opcode, length)) + payload
    return bytes((0x80 | opcode, 126)) + struct.pack("!H", length) + payload


@dataclass(frozen=True)
class Script:
    hints: tuple = ()
    close: bool = False
    split: bool = False


class WsFixture:
    def __init__(self, scripts):
        self.scripts = scripts
        self.subscriptions = []
        self.violations = []
        self.stopping = Event()
        self.lock = Lock()
        fixture = self

        class Handler(StreamRequestHandler):
            disable_nagle_algorithm = True
            timeout = 3.0

            def handle(self):
                try:
                    self.upgrade()
                    request = self.subscription()
                    with fixture.lock:
                        index = len(fixture.subscriptions)
                        fixture.subscriptions.append(request)
                    if request != SUBSCRIBE:
                        raise ValueError(f"unexpected WS request: {request!r}")
                    script = fixture.scripts[min(index, len(fixture.scripts) - 1)]
                    self.send_json({"jsonrpc": "2.0", "id": 1, "result": SUBSCRIPTION}, script.split)
                    for hint in script.hints:
                        self.send_json(hint, script.split)
                    if script.close:
                        self.connection.sendall(server_frame(struct.pack("!H", 1000), opcode=8))
                    else:
                        fixture.stopping.wait(3.0)
                except ValueError as exc:
                    with fixture.lock:
                        fixture.violations.append(str(exc))
                except (BrokenPipeError, ConnectionResetError, TimeoutError):
                    pass

            def upgrade(self):
                if self.rfile.readline(4097) != b"GET /ws HTTP/1.1\r\n":
                    raise ValueError("unexpected WebSocket HTTP upgrade request")
                headers = {}
                for _ in range(32):
                    line = self.rfile.readline(4097)
                    if line == b"\r\n":
                        break
                    if not line.endswith(b"\r\n") or b":" not in line:
                        raise ValueError("malformed WebSocket header")
                    name, value = line[:-2].decode("ascii").split(":", 1)
                    headers[name.lower()] = value.strip()
                if (headers.get("upgrade", "").lower() != "websocket" or
                        "upgrade" not in headers.get("connection", "").lower() or
                        headers.get("sec-websocket-version") != "13"):
                    raise ValueError("missing WebSocket upgrade headers")
                key = headers.get("sec-websocket-key", "")
                if len(base64.b64decode(key, validate=True)) != 16:
                    raise ValueError("invalid WebSocket client key")
                accept = base64.b64encode(hashlib.sha1((key + GUID).encode("ascii")).digest()).decode("ascii")
                response = ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                            f"Connection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n")
                self.connection.sendall(response.encode("ascii"))

            def subscription(self):
                header = self.rfile.read(2)
                if len(header) != 2 or header[0] != 0x81 or not header[1] & 0x80:
                    raise ValueError("expected a masked WebSocket text message")
                length = header[1] & 0x7F
                if length == 126:
                    length = int.from_bytes(self.rfile.read(2), "big")
                if not 1 <= length <= 4096 or header[1] == 0xFF:
                    raise ValueError("invalid WebSocket subscription length")
                mask = self.rfile.read(4)
                content = self.rfile.read(length)
                if len(mask) != 4 or len(content) != length:
                    raise ValueError("incomplete WebSocket subscription")
                payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(content))
                return json.loads(payload)

            def send_json(self, value, split):
                frame = server_frame(json.dumps(value, separators=(",", ":")).encode("utf-8"))
                if not split:
                    self.connection.sendall(frame)
                    return
                self.connection.sendall(frame[:5])
                if not fixture.stopping.wait(0.005):
                    self.connection.sendall(frame[5:])

        class Server(ThreadingTCPServer):
            daemon_threads = True

        self.server = Server(("127.0.0.1", 0), Handler)
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})

    @property
    def url(self):
        return f"ws://127.0.0.1:{self.server.server_address[1]}/ws"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.stopping.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
