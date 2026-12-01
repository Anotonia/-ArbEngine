"""Local Ethereum JSON-RPC fixture. All market data in this fixture is synthetic."""

from collections import Counter, deque
from dataclasses import dataclass
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Lock, Thread
import time


CHAIN_ID = 1
WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
POOL_A = "0x" + "11" * 20
POOL_B = "0x" + "22" * 20
GET_RESERVES = "0x0902f1ac"
TOKEN_0 = "0x0dfe1681"
TOKEN_1 = "0xd21220a7"
WEI = 10**18
MICRO = 10**6
BASE_FEE = 36 * 10**9
BLOCK_GAS_LIMIT = 30_000_000


def block_hash(tag):
    return "0x" + f"{tag:064x}"


def abi(*values):
    return "0x" + "".join(f"{value:064x}" for value in values)


@dataclass(frozen=True)
class Block:
    height: int
    timestamp: int
    branch: int = 0
    parent: str = ""
    ratio: int = 1300
    base_fee: int = BASE_FEE

    @property
    def hash(self):
        return block_hash(self.height * 256 + self.branch)

    @property
    def parent_hash(self):
        return self.parent or block_hash((self.height - 1) * 256)

    def rpc(self):
        return {
            "number": hex(self.height),
            "hash": self.hash,
            "parentHash": self.parent_hash,
            "timestamp": hex(self.timestamp),
            "baseFeePerGas": hex(self.base_fee),
            "gasLimit": hex(BLOCK_GAS_LIMIT),
        }

    def reserves(self, address):
        reserve_weth = 2_000_000 * WEI
        ratio = 1000 if address == POOL_A else self.ratio
        return (reserve_weth // WEI * ratio) * MICRO, reserve_weth


class RpcFixture:
    METHODS = {"eth_chainId", "eth_getBlockByNumber", "eth_call"}

    def __init__(self, blocks, *, fault=None, chain_id=CHAIN_ID, response_delay=0,
                 pinned_blocks=(), http_failures=None, pinned_changes=None, chain_ids=()):
        self.blocks = tuple(blocks)
        self.chain_id = chain_id
        self.chain_ids = deque(chain_ids)
        self.fault = fault
        self.response_delay = response_delay
        self.request_started = Event()
        self.stopping = Event()
        self.head_polls = 0
        self.head = None
        self.canonical = {block.height: block for block in pinned_blocks}
        self.pinned_reads = Counter()
        self.pinned_changes = pinned_changes or {}
        self.read_headers = {}
        self.http_failures = {key: deque(codes) for key, codes in (http_failures or {}).items()}
        self.http_rejections = []
        self.calls = []
        self.observations = []
        self.violations = []
        self.lock = Lock()
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def log_message(self, _format, *_args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                if self.path != "/rpc" or not 1 <= length <= 256 * 1024:
                    self.send_error(400)
                    return
                try:
                    request = json.loads(self.rfile.read(length))
                except ValueError:
                    self.send_error(400)
                    return
                fixture.request_started.set()
                if fixture.response_delay and fixture.stopping.wait(fixture.response_delay):
                    return
                with fixture.lock:
                    key = fixture.request_key(request)
                    failures = fixture.http_failures.get(key)
                    http_status = failures.popleft() if failures else 200
                    if http_status != 200:
                        fixture.http_rejections.append((key, http_status))
                        response = {"fixture_http_status": http_status}
                    elif isinstance(request, list):
                        # JSON-RPC does not promise response order in a batch.
                        response = [fixture.reply(item) for item in request][::-1]
                        if fixture.fault == "duplicate_batch_id" and len(response) > 1:
                            response[1]["id"] = response[0]["id"]
                    else:
                        response = fixture.reply(request)
                data = json.dumps(response, separators=(",", ":")).encode()
                self.send_response(http_status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_port}/rpc"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.stopping.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    @staticmethod
    def request_key(request):
        if isinstance(request, list):
            return ("batch", request[0]["params"][1]["blockHash"])
        method = request.get("method")
        if method == "eth_getBlockByNumber":
            return (method, request["params"][0])
        return (method,)

    def reply(self, request):
        started = time.monotonic_ns()
        method = request.get("method")
        params = request.get("params")
        request_id = request.get("id")
        self.calls.append((method, params))
        reply = {"jsonrpc": "2.0", "id": request_id}
        try:
            if request.get("jsonrpc") != "2.0" or type(request_id) is not int or request_id < 1:
                raise ValueError("invalid request envelope")
            reply["result"] = self.result(method, params)
        except ValueError as exc:
            self.violations.append(str(exc))
            reply["error"] = {"code": -32602, "message": str(exc)}
        except RuntimeError as exc:
            reply["error"] = {"code": -32000, "message": str(exc)}
        self.observations.append({
            "request_id": request_id,
            "method": method,
            "params": params,
            "result_present": "result" in reply,
            "head_hash": self.head.hash if self.head else None,
            "provider_handling_ns": time.monotonic_ns() - started,
        })
        return reply

    def result(self, method, params):
        if method not in self.METHODS:
            raise ValueError(f"unexpected RPC method {method}")
        if method == "eth_chainId":
            if params != []:
                raise ValueError("eth_chainId params must be empty")
            if self.chain_ids:
                self.chain_id = self.chain_ids.popleft()
            return hex(self.chain_id)
        if method == "eth_getBlockByNumber":
            return self.get_block(params)
        return self.eth_call(params)

    def get_block(self, params):
        if not isinstance(params, list) or len(params) != 2 or params[1] is not False:
            raise ValueError("block reads must omit full transaction data")
        height = params[0]
        if height == "latest":
            self.head = self.blocks[min(self.head_polls, len(self.blocks) - 1)]
            self.head_polls += 1
            self.canonical[self.head.height] = self.head
            self.read_headers[self.head.hash] = self.head
            return self.head.rpc()
        if not isinstance(height, str) or not height.startswith("0x"):
            raise ValueError("height must be latest or Ethereum hex quantity")
        number = int(height, 16)
        if height != hex(number) or number not in self.canonical:
            raise ValueError("unexpected pinned block height")
        self.pinned_reads[number] += 1
        change = self.pinned_changes.get(number)
        if change and self.pinned_reads[number] == change[0]:
            self.canonical[number] = change[1]
        if self.fault == "canonical_changed":
            replacement = self.canonical[number].rpc()
            replacement["hash"] = block_hash(999)
            return replacement
        block = self.canonical[number]
        self.read_headers[block.hash] = block
        return block.rpc()

    def eth_call(self, params):
        if not isinstance(params, list) or len(params) != 2 or self.head is None:
            raise ValueError("eth_call before a valid block read")
        call, anchor = params
        if (not isinstance(anchor, dict) or set(anchor) != {"blockHash", "requireCanonical"}
                or anchor["requireCanonical"] is not True):
            raise ValueError("eth_call must be pinned by canonical block hash")
        block = self.read_headers.get(anchor["blockHash"])
        if block is None or self.canonical.get(block.height) != block:
            raise ValueError("eth_call hash must follow an observed canonical header")
        if not isinstance(call, dict) or set(call) != {"to", "data"}:
            raise ValueError("eth_call must contain only the configured contract and selector")
        address, selector = call["to"], call["data"]
        if address not in {POOL_A, POOL_B}:
            raise ValueError(f"unexpected contract {address}")
        if selector == TOKEN_0:
            if self.fault == "wrong_token":
                return abi(int(WETH, 16))
            return abi(int(USDC, 16))
        if selector == TOKEN_1:
            return abi(int(WETH, 16))
        if selector != GET_RESERVES:
            raise ValueError(f"unexpected selector {selector}")
        if self.fault == "rpc_error":
            raise RuntimeError("synthetic provider refuses reserves")
        reserve0, reserve1 = block.reserves(address)
        if self.fault == "reserve_overflow":
            reserve1 = 1 << 112
        if self.fault == "abi_truncated":
            return abi(reserve0, reserve1)
        return abi(reserve0, reserve1, block.timestamp & 0xFFFFFFFF)
