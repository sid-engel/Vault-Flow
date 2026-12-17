"""Narrow ITFlow API client and ticket workflow.

Only endpoint and field allowlists in this file can reach the network. The API
key is never included in an exception, URL, or output object. ITFlow accepts it
in a JSON body when the web server does not forward X-API-Key.
"""

from __future__ import annotations

import html
import http.client
import json
import re
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class VaultFlowError(Exception):
    """A safe error suitable for the CLI to show."""


WRITE_WARNING = "The write may have succeeded. Check ITFlow before retrying."
TRANSPORT_ERRORS = (OSError, http.client.HTTPException)


@dataclass(frozen=True)
class Config:
    base_url: str
    api_key: str
    clients: dict[str, int] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> "Config":
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise VaultFlowError(
                f"Missing {path}. Copy config.example.toml to config.toml and fill it in."
            ) from exc
        except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
            raise VaultFlowError(f"Could not read config: {exc}") from exc
        section = data.get("itflow")
        if not isinstance(section, dict):
            raise VaultFlowError("Config needs an [itflow] section")
        base_url = section.get("base_url")
        api_key = section.get("api_key")
        if not isinstance(base_url, str) or not isinstance(api_key, str):
            raise VaultFlowError("Config needs string base_url and api_key values")
        parsed = urllib.parse.urlsplit(base_url.strip())
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise VaultFlowError("base_url must be an HTTPS ITFlow URL without credentials, query, or fragment")
        if not api_key.strip() or api_key == "YOUR_ITFLOW_API_KEY":
            raise VaultFlowError("Enter a real ITFlow API key in config.toml")
        clients = data.get("clients", {})
        if not isinstance(clients, dict):
            raise VaultFlowError("[clients] must map names to numeric client IDs")
        for name, client_id in clients.items():
            if not isinstance(name, str) or not name.strip() or type(client_id) is not int or client_id < 1:
                raise VaultFlowError("[clients] must map nonempty names to positive numeric client IDs")
        if len({name.casefold() for name in clients}) != len(clients):
            raise VaultFlowError("[clients] names must be unique ignoring case")
        return cls(base_url=base_url.rstrip("/"), api_key=api_key.strip(), clients=clients)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        raise VaultFlowError("ITFlow redirected the API request; check base_url and server configuration")


GET_ENDPOINTS = {
    "tickets/read.php",
    "ticket_replies/read.php",
    "clients/read.php",
}
GET_FIELDS = {
    # Client reads exist only to turn a name into an ID; see safe_client().
    "clients/read.php": frozenset({"client_name", "limit", "offset"}),
    "tickets/read.php": frozenset({"ticket_id", "client_id", "limit", "offset"}),
    "ticket_replies/read.php": frozenset({"ticket_id", "client_id", "type", "limit", "offset"}),
}
POST_FIELDS = {
    # No rate, net terms, tax, currency, or notes: rate/terms also create a billing contract.
    "clients/create.php": frozenset({"client_name", "client_type", "client_website", "client_referral", "client_abbreviation", "client_lead"}),
    "tickets/create.php": frozenset({"client_id", "ticket_subject", "ticket_details", "ticket_priority"}),
    "tickets/update.php": frozenset({"client_id", "ticket_id", "ticket_subject", "ticket_details", "ticket_priority"}),
    # Time worked on an internal note is allowed; billable flags and invoicing are not.
    "ticket_replies/create.php": frozenset({"client_id", "ticket_id", "ticket_reply", "ticket_reply_type", "ticket_status", "ticket_reply_time_worked"}),
}
COUNT_ONLY_WRITES = frozenset({"tickets/update.php"})

# ITFlow's fixed status IDs; custom statuses use other IDs and count as open.
STATUS_RESOLVED = "4"
STATUS_CLOSED = "5"
BRIEF_TEXT_LIMIT = 500
MAX_NOTE_MINUTES = 24 * 60
WIRE_TIME = re.compile(r"\d{2}:[0-5]\d:00")


def time_worked(value: str) -> str:
    """Turn H:MM (or H:MM:00) into ITFlow's HH:MM:SS; ITFlow silently zeroes a bad value."""
    match = re.fullmatch(r"(\d{1,2}):([0-5]\d)(?::00)?", value.strip()) if isinstance(value, str) else None
    if not match:
        raise VaultFlowError("time must be H:MM, e.g. 0:45 or 1:30")
    minutes = int(match[1]) * 60 + int(match[2])
    if not 0 < minutes <= MAX_NOTE_MINUTES:
        raise VaultFlowError("time must be more than 0:00 and at most 24:00 per note")
    return f"{minutes // 60:02d}:{minutes % 60:02d}:00"


def positive_count(value: Any) -> bool:
    if type(value) is int:
        return value > 0
    return isinstance(value, str) and value.isdigit() and int(value) > 0


def plain_text(value: Any, limit: int = BRIEF_TEXT_LIMIT) -> Any:
    """Reduce ITFlow's HTML to short plain text for agent-friendly output."""
    if not isinstance(value, str):
        return value
    text = re.sub(r"(?i)<br\s*/?>|</p\s*>|</div\s*>|</li\s*>", "\n", value)
    text = html.unescape(re.sub(r"<[^>]*>", "", text))
    text = "\n".join(" ".join(line.split()) for line in text.splitlines())
    text = re.sub(r"\n{2,}", "\n", text).strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


class ITFlowAPI:
    def __init__(self, config: Config, opener=None):
        self.config = config
        self.opener = opener or urllib.request.build_opener(_NoRedirect())

    def request(self, method: str, endpoint: str, *, params=None, payload=None) -> dict[str, Any]:
        if method == "GET":
            if endpoint not in GET_ENDPOINTS or payload is not None or (params and set(params) - GET_FIELDS[endpoint]):
                raise VaultFlowError("Endpoint or method is outside Vault-Flow's ticket-only allowlist")
            if endpoint == "tickets/read.php" and (not params or not ({"ticket_id", "client_id"} & set(params))):
                raise VaultFlowError("Ticket read requires a ticket or client ID")
            if endpoint == "ticket_replies/read.php" and (not params or params.get("type") != "Internal"):
                raise VaultFlowError("Only internal ticket notes may be read")
            if endpoint == "ticket_replies/read.php" and "ticket_id" not in params:
                raise VaultFlowError("Internal note read requires a ticket ID")
            if endpoint == "clients/read.php" and (not params or not ({"client_name", "limit"} & set(params))):
                raise VaultFlowError("Client read requires a name or a page size")
        elif method == "POST":
            allowed = POST_FIELDS.get(endpoint)
            if allowed is None or params is not None or not isinstance(payload, dict) or set(payload) - allowed:
                raise VaultFlowError("Endpoint or field is outside Vault-Flow's ticket-only allowlist")
            if endpoint == "ticket_replies/create.php" and (
                payload.get("ticket_reply_type") != "Internal" or payload.get("ticket_status", 2) not in (2, 3, 4)
            ):
                raise VaultFlowError("Only internal notes and supported ticket statuses are allowed")
            worked = payload.get("ticket_reply_time_worked")
            if worked is not None and (not isinstance(worked, str) or not WIRE_TIME.fullmatch(worked) or worked == "00:00:00"):
                raise VaultFlowError("Time worked must be HH:MM:00 and more than zero")
        else:
            raise VaultFlowError("Unsupported HTTP method")
        url = self.config.base_url + "/api/v1/" + endpoint
        if params:
            url += "?" + urllib.parse.urlencode(params)
        # ITFlow's JSON-body auth fallback is needed when a proxy drops X-API-Key.
        # Validate caller fields first, then add the transport-only API key.
        body = json.dumps({**(payload or {}), "api_key": self.config.api_key}).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=body,
            method=method,
            headers={
                "X-API-Key": self.config.api_key,
                "Accept": "application/json",
                "User-Agent": "Vault-Flow/0.1",
                "Content-Type": "application/json",
            },
        )
        write_warning = f". {WRITE_WARNING}" if method == "POST" else ""
        try:
            with self.opener.open(request, timeout=20) as response:
                raw = response.read(2_000_001)
        except VaultFlowError:
            raise
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                raise VaultFlowError("ITFlow redirected the API request; check base_url") from exc
            if exc.code == 403 and endpoint == "clients/read.php":
                raise VaultFlowError("ITFlow denied the client lookup (HTTP 403): give the API key's role Clients = Read, or use --client-id") from exc
            if exc.code == 403 and endpoint == "clients/create.php":
                raise VaultFlowError(
                    "ITFlow denied client creation (HTTP 403): the key's role needs Clients = Modify, and the agent must not "
                    "have an 'Only' client-access list (ITFlow blocks creates for restricted agents). No client was created."
                ) from exc
            if exc.code == 401:
                raise VaultFlowError("ITFlow returned HTTP 401: check that config.toml has the API key (not the credential-decryption password) and that the key is active") from exc
            detail = ""
            try:
                detail = json.loads(exc.read(4096)).get("message", "")
            except (ValueError, AttributeError, RecursionError, *TRANSPORT_ERRORS):
                pass
            detail = str(detail).replace(self.config.api_key, "[redacted]")
            warning = write_warning if 500 <= exc.code < 600 else ""
            cause = f"ITFlow API returned HTTP {exc.code}: {detail or 'request failed'}"
            raise VaultFlowError(cause.rstrip(".") + warning if warning else cause) from exc
        except TRANSPORT_ERRORS as exc:
            reason = str(getattr(exc, "reason", exc)).replace(self.config.api_key, "[redacted]")
            cause = f"Could not reach ITFlow: {reason}"
            raise VaultFlowError(cause.rstrip(".") + write_warning if write_warning else cause) from exc
        if len(raw) > 2_000_000:
            raise VaultFlowError("ITFlow response was unexpectedly large" + write_warning)
        try:
            answer = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise VaultFlowError("ITFlow returned a non-JSON response" + write_warning) from exc
        if not isinstance(answer, dict):
            raise VaultFlowError("ITFlow returned an invalid response" + write_warning)
        success = answer.get("success")
        if method == "POST" and success not in ("True", "False"):
            raise VaultFlowError("ITFlow returned an invalid success flag" + write_warning)
        if success != "True":
            message = str(answer.get("message") or "request failed").replace(self.config.api_key, "[redacted]")
            if method == "GET" and "No resource" in message:
                return {"data": []}
            raise VaultFlowError(f"ITFlow API rejected request: {message}")
        if not isinstance(answer.get("data"), list):
            # ITFlow 26.12+ answers a successful update with a row count and no data list.
            if endpoint in COUNT_ONLY_WRITES and "data" not in answer and positive_count(answer.get("count")):
                return answer
            if method == "POST":
                raise VaultFlowError(
                    f"ITFlow acknowledged the write but returned an invalid result. {WRITE_WARNING}"
                )
            raise VaultFlowError("ITFlow response is missing data list")
        return answer


def positive_id(value: Any, name: str, *, allow_zero: bool = False) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise VaultFlowError(f"{name} must be a number") from exc
    if result < (0 if allow_zero else 1):
        raise VaultFlowError(f"{name} must be {'zero or greater' if allow_zero else 'positive'}")
    return result


def write_insert_id(answer: dict[str, Any], name: str) -> int:
    """Validate a write acknowledgement without suggesting a retry on bad data."""
    try:
        rows = answer["data"]
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            raise ValueError("missing result row")
        insert_id = rows[0]["insert_id"]
        if type(insert_id) not in (int, str):
            raise ValueError("invalid insert ID")
        return positive_id(insert_id, name)
    except (KeyError, TypeError, ValueError, VaultFlowError) as exc:
        raise VaultFlowError(
            f"ITFlow acknowledged the write but returned an invalid result. {WRITE_WARNING}"
        ) from exc


def required_text(value: str | None, label: str, max_length: int = 20_000) -> str:
    if not isinstance(value, str):
        raise VaultFlowError(f"{label} must be text")
    value = value.strip()
    if not value:
        raise VaultFlowError(f"{label} cannot be empty")
    if len(value) > max_length:
        raise VaultFlowError(f"{label} exceeds {max_length} characters")
    return value


def render_text(value: str) -> str:
    """Render selected plain text safely as simple HTML for ITFlow."""
    paragraphs = re.split(r"\n\s*\n", value.replace("\r\n", "\n"))
    return "".join("<p>" + html.escape(p).replace("\n", "<br>") + "</p>" for p in paragraphs if p.strip())


def safe_ticket(row: dict[str, Any]) -> dict[str, Any]:
    """Drop ITFlow's billing, guest-link and other unrelated response fields."""
    keys = (
        "ticket_id", "ticket_prefix", "ticket_number", "ticket_client_id",
        "ticket_subject", "ticket_details", "ticket_priority", "ticket_status",
        "ticket_status_name", "ticket_created_at", "ticket_updated_at",
    )
    out = {key: row.get(key) for key in keys if key in row}
    out["reference"] = str(row.get("ticket_prefix") or "") + str(row.get("ticket_number") or "")
    return out


def safe_client(row: dict[str, Any]) -> dict[str, Any] | None:
    """Keep only a client's ID, name, and archived flag; drop tax, notes, and the rest."""
    try:
        client_id = positive_id(row.get("client_id"), "client_id")
    except VaultFlowError:
        return None
    name = row.get("client_name")
    if not isinstance(name, str) or not name.strip():
        return None
    return {"client_id": client_id, "client_name": name.strip(), "archived": bool(row.get("client_archived_at"))}


def _words(value: str) -> list[str]:
    return re.findall(r"[0-9a-z]+", value.casefold())


def safe_note(row: dict[str, Any]) -> dict[str, Any]:
    keys = ("ticket_reply_id", "ticket_reply", "ticket_reply_type", "ticket_reply_time_worked", "ticket_reply_created_at", "ticket_reply_by_name")
    return {key: row.get(key) for key in keys if key in row}


class TicketService:
    def __init__(self, api: ITFlowAPI, clients: dict[str, int] | None = None):
        self.api = api
        self.clients = clients or {}
        self._directory: list[dict[str, Any]] | None = None

    def directory(self, max_records: int = 10_000) -> list[dict[str, Any]]:
        """Every client the key can see, reduced to ID, name, and archived flag."""
        if self._directory is None:
            result: list[dict[str, Any]] = []
            offset = 0
            while True:
                rows = self.api.request("GET", "clients/read.php", params={"limit": 100, "offset": offset})["data"]
                result.extend(c for c in (safe_client(row) for row in rows if isinstance(row, dict)) if c)
                if len(rows) < 100:
                    break
                if len(result) >= max_records:
                    raise VaultFlowError("Client list exceeds safe paging limit")
                offset += 100
            self._directory = result
        return self._directory

    def client_list(self, *, include_archived: bool = False) -> list[dict[str, Any]]:
        clients = [c for c in self.directory() if include_archived or not c["archived"]]
        return sorted(clients, key=lambda c: c["client_name"].casefold())

    def find_clients(self, name: str) -> list[dict[str, Any]]:
        """Exact name first, then every client whose name contains all the words given."""
        name = required_text(name, "client name", 255)
        clients = self.directory()
        exact = [c for c in clients if c["client_name"].casefold() == name.casefold()]
        if exact:
            return exact
        words = _words(name)
        if not words:
            return []
        return [c for c in clients if all(any(w.startswith(word) for w in _words(c["client_name"])) for word in words)]

    def create_client(self, name: str, *, client_type: str | None = None, website: str | None = None,
                      referral: str | None = None, abbreviation: str | None = None, lead: bool = False,
                      apply: bool = False, allow_duplicate: bool = False) -> dict[str, Any]:
        name = required_text(name, "client name", 200)
        fields: dict[str, Any] = {"client_name": name, "client_lead": 1 if lead else 0}
        for key, value, limit in (("client_type", client_type, 200), ("client_website", website, 200),
                                  ("client_referral", referral, 200), ("client_abbreviation", abbreviation, 6)):
            if value is not None:
                fields[key] = required_text(value, key.removeprefix("client_"), limit)
        clients = self.directory()
        exact = [c for c in clients if c["client_name"].casefold() == name.casefold()]
        if exact and not allow_duplicate:
            return {"blocked": "possible_duplicate", "matches": exact}
        similar = [c for c in self.find_clients(name) if c not in exact]
        plan = {"action": "create_client", "fields": fields, "similar_clients": similar[:10]}
        if not apply:
            return {"preview": plan}
        answer = self.api.request("POST", "clients/create.php", payload=fields)
        client_id = write_insert_id(answer, "client_id")
        self._directory = None
        result: dict[str, Any] = {"created": {"client_id": client_id, "client_name": name}}
        try:
            visible = any(c["client_id"] == client_id for c in self.directory())
        except VaultFlowError:
            visible = False
        if not visible:
            result["warning"] = ("Client created but not visible to this API key. Add it to the service account's "
                                 "client access in ITFlow before creating tickets for it.")
        return result

    def client(self, *, client_id: int | None = None, client_name: str | None = None) -> dict[str, Any]:
        if (client_id is None) == (client_name is None):
            raise VaultFlowError("Choose exactly one of client_id or client_name")
        if client_id is not None:
            client_id = positive_id(client_id, "client_id", allow_zero=True)
            if client_id == 0:
                return {"client_id": 0, "client_name": "Internal"}
            name = next((name for name, known_id in self.clients.items() if known_id == client_id), None)
            if name is None:
                try:
                    name = next((c["client_name"] for c in self.directory() if c["client_id"] == client_id), None)
                except VaultFlowError:
                    name = None  # The name is a label only; an ID still works without client read access.
            return {"client_id": client_id, "client_name": name}
        name = required_text(client_name or "", "client name", 255)
        aliases = [(known_name, known_id) for known_name, known_id in self.clients.items() if known_name.casefold() == name.casefold()]
        if len(aliases) == 1:
            return {"client_id": aliases[0][1], "client_name": aliases[0][0]}
        matches = self.find_clients(name)
        active = [c for c in matches if not c["archived"]]
        if len(active) == 1:
            return {"client_id": active[0]["client_id"], "client_name": active[0]["client_name"]}
        if len(active) > 1:
            options = "; ".join(f'{c["client_name"]} ({c["client_id"]})' for c in active[:10])
            raise VaultFlowError(f"Client name matches more than one client: {options}. Use a fuller name or --client-id")
        if matches:
            options = "; ".join(f'{c["client_name"]} ({c["client_id"]})' for c in matches[:10])
            raise VaultFlowError(f"Client name matches only archived clients: {options}. Use --client-id if intended")
        raise VaultFlowError("No client visible to this API key matches that name; check ITFlow client access or use --client-id")

    def ticket(self, ticket_id: int) -> dict[str, Any]:
        ticket_id = positive_id(ticket_id, "ticket_id")
        rows = self.api.request("GET", "tickets/read.php", params={"ticket_id": ticket_id})["data"]
        if len(rows) != 1:
            raise VaultFlowError("Ticket was not found or is not visible to this API key")
        return safe_ticket(rows[0])

    def tickets(self, client_id: int, *, limit: int | None = None, max_records: int = 10_000) -> list[dict[str, Any]]:
        client_id = positive_id(client_id, "client_id", allow_zero=True)
        result: list[dict[str, Any]] = []
        offset = 0
        page_size = 100
        while True:
            requested = min(page_size, limit - len(result)) if limit is not None else page_size
            rows = self.api.request("GET", "tickets/read.php", params={"client_id": client_id, "limit": requested, "offset": offset})["data"]
            result.extend(safe_ticket(row) for row in rows)
            if (limit is not None and len(result) >= limit) or len(rows) < requested:
                return result
            if len(result) >= max_records:
                raise VaultFlowError("Ticket list exceeds safe paging limit; narrow the client scope")
            offset += requested

    def ticket_listing(self, client_id: int, *, limit: int, open_only: bool = False, newest: bool = False) -> dict[str, Any]:
        if not (open_only or newest):
            tickets = self.tickets(client_id, limit=limit + 1)
            return {"tickets": tickets[:limit], "limit": limit, "has_more": len(tickets) > limit}
        # ITFlow lists oldest first with no status filter, so scan everything and filter here.
        tickets = self.tickets(client_id)
        if open_only:
            tickets = [t for t in tickets if str(t.get("ticket_status")) not in (STATUS_RESOLVED, STATUS_CLOSED)]
        if newest:
            tickets.sort(key=lambda t: int(t["ticket_id"]) if str(t.get("ticket_id", "")).isdigit() else 0, reverse=True)
        return {"tickets": tickets[:limit], "limit": limit, "has_more": len(tickets) > limit,
                "open_only": open_only, "newest_first": newest}

    def notes(self, ticket_id: int) -> list[dict[str, Any]]:
        ticket = self.ticket(ticket_id)
        result: list[dict[str, Any]] = []
        offset = 0
        while True:
            rows = self.api.request("GET", "ticket_replies/read.php", params={"ticket_id": ticket_id, "type": "Internal", "client_id": ticket["ticket_client_id"], "limit": 100, "offset": offset})["data"]
            result.extend(safe_note(row) for row in rows if row.get("ticket_reply_type") == "Internal")
            if len(rows) < 100:
                return result
            if len(result) >= 10_000:
                raise VaultFlowError("Note list exceeds safe paging limit")
            offset += 100

    def create_ticket(self, client_id: int, subject: str, details: str, priority: str = "Medium", *, apply: bool = False, allow_duplicate: bool = False) -> dict[str, Any]:
        client_id = positive_id(client_id, "client_id", allow_zero=True)
        subject = required_text(subject, "subject", 255)
        details = required_text(details, "details")
        if priority not in {"Low", "Medium", "High", "Urgent"}:
            raise VaultFlowError("priority must be Low, Medium, High, or Urgent")
        matches = [t for t in self.tickets(client_id) if t.get("ticket_subject", "").strip().casefold() == subject.casefold() and str(t.get("ticket_status")) != "5"]
        if matches and not allow_duplicate:
            return {"blocked": "possible_duplicate", "matches": matches}
        plan = {"action": "create_ticket", "client_id": client_id, "subject": subject, "details": details, "priority": priority}
        if not apply:
            return {"preview": plan}
        answer = self.api.request("POST", "tickets/create.php", payload={"client_id": client_id, "ticket_subject": subject, "ticket_details": render_text(details), "ticket_priority": priority})
        return {"created": {"ticket_id": write_insert_id(answer, "ticket_id"), "reference": answer.get("ticket_reference")}}

    def update_ticket(self, ticket_id: int, *, subject: str | None = None, details: str | None = None, priority: str | None = None, apply: bool = False) -> dict[str, Any]:
        ticket = self.ticket(ticket_id)
        if str(ticket.get("ticket_status")) == "5":
            raise VaultFlowError("Closed tickets cannot be updated")
        changes = {}
        if subject is not None:
            changes["ticket_subject"] = required_text(subject, "subject", 255)
        if details is not None:
            changes["ticket_details"] = render_text(required_text(details, "details"))
        if priority is not None:
            if priority not in {"Low", "Medium", "High", "Urgent"}:
                raise VaultFlowError("priority must be Low, Medium, High, or Urgent")
            changes["ticket_priority"] = priority
        if not changes:
            raise VaultFlowError("Specify at least one ticket field to update")
        plan = {"action": "update_ticket", "ticket_id": ticket_id, "client_id": ticket["ticket_client_id"], "changes": changes}
        if not apply:
            plan["target"] = {"reference": ticket["reference"], "subject": ticket.get("ticket_subject")}
            plan["current"] = {field: ticket.get(field) for field in changes}
            return {"preview": plan}
        self.api.request("POST", "tickets/update.php", payload={"ticket_id": ticket_id, "client_id": ticket["ticket_client_id"], **changes})
        return {"updated": {"ticket_id": ticket_id, "reference": ticket["reference"]}}

    def add_note(self, ticket_id: int, text: str, *, apply: bool = False, status: str | None = None, time: str | None = None) -> dict[str, Any]:
        ticket = self.ticket(ticket_id)
        if str(ticket.get("ticket_status")) == "5":
            raise VaultFlowError("Closed tickets cannot take notes")
        text = required_text(text, "note")
        statuses = {"open": 2, "on-hold": 3, "resolved": 4}
        if status is not None and status not in statuses:
            raise VaultFlowError("status must be open, on-hold, or resolved")
        worked = time_worked(time) if time is not None else None
        plan = {"action": "add_internal_note", "ticket_id": ticket_id, "client_id": ticket["ticket_client_id"], "note": text, "status": status}
        if worked is not None:
            plan["time_worked"] = worked
        if not apply:
            plan["target"] = {"reference": ticket["reference"], "subject": ticket.get("ticket_subject")}
            return {"preview": plan}
        payload = {"ticket_id": ticket_id, "client_id": ticket["ticket_client_id"], "ticket_reply": render_text(text), "ticket_reply_type": "Internal"}
        if status is not None:
            payload["ticket_status"] = statuses[status]
        if worked is not None:
            payload["ticket_reply_time_worked"] = worked
        answer = self.api.request("POST", "ticket_replies/create.php", payload=payload)
        added = {"ticket_id": ticket_id, "note_id": write_insert_id(answer, "note_id"), "status": status}
        if worked is not None:
            added["time_worked"] = worked
        return {"added": added}
