"""Unprivileged JSON client for the ticket broker."""

from __future__ import annotations

import argparse
import json
import socket
import sys

from .broker import MAX_REQUEST, MAX_RESPONSE


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Send one ticket request to the isolated Vault-Flow broker")
    parser.add_argument("--socket", default="/run/vault-flow/broker.sock")
    args = parser.parse_args(argv)
    raw = sys.stdin.buffer.readline(MAX_REQUEST + 2)
    if len(raw) > MAX_REQUEST or not raw.endswith(b"\n"):
        parser.error("send one JSON request line, at most 64000 bytes, on stdin")
    try:
        json.loads(raw)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(30)
            connection.connect(args.socket)
            connection.sendall(raw)
            connection.shutdown(socket.SHUT_WR)
            answer = bytearray()
            while len(answer) <= MAX_RESPONSE:
                chunk = connection.recv(min(65536, MAX_RESPONSE + 2 - len(answer)))
                if not chunk:
                    break
                answer.extend(chunk)
            if len(answer) > MAX_RESPONSE:
                raise ValueError("Broker response exceeds safe size")
        result = json.loads(answer)
    except (OSError, ValueError, UnicodeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
