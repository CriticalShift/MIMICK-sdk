"""Runs on the Raspberry Pi, under its own Python and with no other packages.

The tests copy this file to the Pi over SFTP and run it there, for work that
needs to happen on the board. Each command prints one JSON object.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import mmap
import os
import random
import socketserver
import time

BLOCK = 1 << 20


def memory(megabytes: int) -> dict[str, int]:
    """Writes each pattern over a buffer and reads it back. Returns the bad MiB of each."""
    patterns = {"0x00": b"\x00", "0xff": b"\xff", "0xaa": b"\xaa", "0x55": b"\x55"}
    buffer = bytearray(megabytes * BLOCK)
    view = memoryview(buffer)
    bad = {}
    for name, byte in patterns.items():
        bad[name] = _pattern_errors(view, [byte * BLOCK] * megabytes)
    # A different block in each place finds address faults, which one repeated pattern hides.
    seeds = [hashlib.sha256(str(i).encode()).digest() * (BLOCK // 32) for i in range(megabytes)]
    bad["address"] = _pattern_errors(view, seeds)
    return bad


def _pattern_errors(view: memoryview, blocks: list[bytes]) -> int:
    for i, block in enumerate(blocks):
        view[i * BLOCK : (i + 1) * BLOCK] = block
    return sum(view[i * BLOCK : (i + 1) * BLOCK] != block for i, block in enumerate(blocks))


def random_read(path: str, count: int) -> dict[str, list[float]]:
    """Milliseconds for each of `count` random 4 KiB reads that bypass the page cache."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECT)
    try:
        pages = os.fstat(fd).st_size // 4096
        buffer = mmap.mmap(-1, 4096)  # O_DIRECT needs an aligned buffer
        pick = random.Random(1)
        latencies = []
        for _ in range(count):
            offset = pick.randrange(pages) * 4096
            start = time.perf_counter()
            os.preadv(fd, [buffer], offset)
            latencies.append((time.perf_counter() - start) * 1000)
        return {"latency_ms": latencies}
    finally:
        os.close(fd)


class Transfer(socketserver.StreamRequestHandler):
    """One transfer per connection: a JSON request line, the bytes, a JSON reply."""

    def handle(self) -> None:
        request = json.loads(self.rfile.readline())
        if request["op"] == "source":
            block = os.urandom(BLOCK)
            for _ in range(request["bytes"] // BLOCK):
                self.wfile.write(block)
            return
        digest = hashlib.sha256()
        path = request.get("path")
        left = request["bytes"]
        with open(path or os.devnull, "wb") as out:
            while left:
                data = self.rfile.read1(min(left, BLOCK))
                if not data:
                    raise ConnectionError("the sender closed early")
                left -= len(data)
                if path:
                    digest.update(data)
                    out.write(data)
            if path:
                out.flush()
                os.fsync(out.fileno())
        self.wfile.write(json.dumps({"sha256": digest.hexdigest() if path else ""}).encode() + b"\n")


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("memory").add_argument("megabytes", type=int)
    read = commands.add_parser("random-read")
    read.add_argument("path")
    read.add_argument("count", type=int)
    commands.add_parser("serve").add_argument("port", type=int)
    args = parser.parse_args()
    if args.command == "memory":
        print(json.dumps(memory(args.megabytes)))
    elif args.command == "random-read":
        print(json.dumps(random_read(args.path, args.count)))
    else:
        with Server(("", args.port), Transfer) as server:
            print(json.dumps({"listening": args.port}), flush=True)
            server.serve_forever()


if __name__ == "__main__":
    main()
