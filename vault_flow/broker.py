"""Small Unix-socket boundary for ticket operations.

Run this as a separate OS user that alone can read the ITFlow API key. The
untrusted caller sends one JSON request and never supplies an endpoint, URL,
file path, or config path.
"""

from __future__ import annotations

import argparse
import json
import os
import socketserver
from pathlib import Path
from typing import Any

from .core import Config, ITFlowAPI, TicketService, VaultFlowError


MAX_REQUEST = 64_000
MAX_RESPONSE = 2_000_000


def _shape(request: Any, operation: str, required: set[str], optional: set[str] = frozenset()) -> None:
    if not isinstance(request, dict) or request.get("op") != operation:
        raise VaultFlowError("Invalid broker request")
    keys = set(request) - {"op"}
    if not required <= keys or keys - required - optional:
        raise VaultFlowError("Invalid fields for ticket operation")


def _id(value: Any, name: str, *, zero: bool = False) -> int:
    if type(value) is not int or value < (0 if zero else 1):
        raise VaultFlowError(f"{name} must be a {'nonnegative' if zero else 'positive'} integer")
    return value


def _bool(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise VaultFlowError(f"{name} must be true or false")
    return value


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise VaultFlowError(f"{name} must be text")
    return value


def dispatch(service: TicketService, request: Any) -> dict[str, Any]:
    if not isinstance(request, dict):
        raise VaultFlowError("Broker request must be an object")
    op = request.get("op")
    if op == "tickets.show":
        _shape(request, op, {"ticket_id"})
        return {"ticket": service.ticket(_id(request["ticket_id"], "ticket_id"))}
    if op == "tickets.list":
        _shape(request, op, {"client_id"}, {"limit"})
        limit = _id(request.get("limit", 50), "limit")
        if limit > 1000:
            raise VaultFlowError("limit must be at most 1000")
        client_id = _id(request["client_id"], "client_id", zero=True)
        return {"tickets": service.tickets(client_id, limit=limit)}
    if op == "tickets.create":
        _shape(request, op, {"client_id", "subject", "details"}, {"priority", "apply", "allow_duplicate"})
        return service.create_ticket(
            _id(request["client_id"], "client_id", zero=True),
            _text(request["subject"], "subject"), _text(request["details"], "details"),
            _text(request.get("priority", "Medium"), "priority"),
            apply=_bool(request.get("apply", False), "apply"),
            allow_duplicate=_bool(request.get("allow_duplicate", False), "allow_duplicate"),
        )
    if op == "tickets.update":
        _shape(request, op, {"ticket_id"}, {"subject", "details", "priority", "apply"})
        return service.update_ticket(
            _id(request["ticket_id"], "ticket_id"),
            subject=_text(request["subject"], "subject") if "subject" in request else None,
            details=_text(request["details"], "details") if "details" in request else None,
            priority=_text(request["priority"], "priority") if "priority" in request else None,
            apply=_bool(request.get("apply", False), "apply"),
        )
    if op == "notes.list":
        _shape(request, op, {"ticket_id"})
        return {"notes": service.notes(_id(request["ticket_id"], "ticket_id"))}
    if op == "notes.add":
        _shape(request, op, {"ticket_id", "text"}, {"status", "apply"})
        return service.add_note(
            _id(request["ticket_id"], "ticket_id"), _text(request["text"], "text"),
            status=_text(request["status"], "status") if "status" in request else None,
            apply=_bool(request.get("apply", False), "apply"),
        )
    raise VaultFlowError("Operation is outside the ticket-only broker allowlist")


class TicketBroker(socketserver.UnixStreamServer):
    allow_reuse_address = False

    def __init__(self, socket_path: str, service: TicketService):
        self.service = service
        super().__init__(socket_path, BrokerHandler)
        os.chmod(socket_path, 0o660)


class BrokerHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        try:
            raw = self.rfile.readline(MAX_REQUEST + 2)
            if len(raw) > MAX_REQUEST or not raw.endswith(b"\n"):
                raise VaultFlowError("Broker request is too large or incomplete")
            request = json.loads(raw)
            result = {"ok": True, "result": dispatch(self.server.service, request)}
            answer = json.dumps(result, ensure_ascii=False).encode("utf-8")
            if len(answer) > MAX_RESPONSE:
                raise VaultFlowError("Broker response exceeds safe size")
        except (ValueError, UnicodeError):
            answer = json.dumps({"ok": False, "error": "Invalid JSON request"}).encode("utf-8")
        except VaultFlowError as exc:
            answer = json.dumps({"ok": False, "error": str(exc)}).encode("utf-8")
        except Exception:
            answer = json.dumps({"ok": False, "error": "Ticket broker failed; check service logs"}).encode("utf-8")
        try:
            self.wfile.write(answer + b"\n")
        except (BrokenPipeError, ConnectionResetError):
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the Vault-Flow ticket broker as a separate OS user")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--socket", type=Path, required=True)
    args = parser.parse_args(argv)
    if os.geteuid() == 0:
        parser.error("run the broker as a dedicated non-root service user")
    stat = args.config.stat()
    if stat.st_uid != os.geteuid() or stat.st_mode & 0o077:
        parser.error("broker config must be owned by the service user and mode 0600")
    socket_dir = args.socket.parent.stat()
    if socket_dir.st_uid != os.geteuid() or socket_dir.st_mode & 0o022:
        parser.error("socket directory must be service-user-owned and not group/other writable")
    config = Config.load(args.config)
    service = TicketService(ITFlowAPI(config), clients=config.clients)
    if args.socket.exists():
        parser.error("socket already exists; stop the old broker before restarting")
    with TicketBroker(str(args.socket), service) as server:
        server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
