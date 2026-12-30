"""Narrow ITFlow API client and ticket workflow.

Only endpoint and field allowlists in this file can reach the network. The API
key is never included in an exception, URL, or output object. ITFlow accepts it
in a JSON body when the web server does not forward X-API-Key.
"""

from __future__ import annotations

import hmac
import html
import http.client
import json
import os
import re
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from typing import Any


class VaultFlowError(Exception):
    """A safe error suitable for the CLI to show."""


WRITE_WARNING = "The write may have succeeded. Check ITFlow before retrying."
TRANSPORT_ERRORS = (OSError, http.client.HTTPException)
RETRYABLE_READ_ERRORS = (TimeoutError, ConnectionError, http.client.IncompleteRead)
RETRYABLE_READ_STATUS = frozenset({500, 502, 503, 504})
READ_RETRY_DELAY = 0.2
EMPTY_READ_MESSAGE = "No resource (for this client and company) with the specified parameter(s)."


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
    "contacts/read.php",
}
GET_FIELDS = {
    # Client reads exist only to turn a name into an ID; see safe_client().
    "clients/read.php": frozenset({"client_name", "limit", "offset"}),
    "tickets/read.php": frozenset({"ticket_id", "client_id", "limit", "offset"}),
    "ticket_replies/read.php": frozenset({"ticket_id", "client_id", "type", "limit", "offset"}),
    # Contact reads are always one client's list; see safe_contact().
    "contacts/read.php": frozenset({"client_id", "contact_id", "limit", "offset"}),
}
READ_ID_FIELDS = {
    "tickets/read.php": ("ticket_id", "ticket_client_id", "ticket_status"),
    "ticket_replies/read.php": ("ticket_reply_id",),
    "clients/read.php": ("client_id",),
    "contacts/read.php": ("contact_id", "contact_client_id"),
}
READ_TEXT_FIELDS = {
    "tickets/read.php": "ticket_subject",
    "ticket_replies/read.php": "ticket_reply_type",
    "clients/read.php": "client_name",
    "contacts/read.php": "contact_name",
}
POST_FIELDS = {
    # No rate, net terms, tax, currency, or notes: rate/terms also create a billing contract.
    "clients/create.php": frozenset({"client_name", "client_type", "client_website", "client_referral", "client_abbreviation", "client_lead"}),
    # Basic identity only: no notes, primary/billing/technical flags, locations, or portal access.
    "contacts/create.php": frozenset({"client_id", "contact_name", "contact_email", "contact_title", "contact_phone", "contact_mobile"}),
    # ticket_people links client contacts the ticket is about; ITFlow never emails them.
    "tickets/create.php": frozenset({"client_id", "ticket_subject", "ticket_details", "ticket_priority", "ticket_people"}),
    "tickets/update.php": frozenset({"client_id", "ticket_id", "ticket_subject", "ticket_details", "ticket_priority", "ticket_people"}),
    # Time worked on an internal note is allowed; billable flags and invoicing are not.
    "ticket_replies/create.php": frozenset({"client_id", "ticket_id", "ticket_reply", "ticket_reply_type", "ticket_status", "ticket_reply_time_worked"}),
}

# ITFlow's fixed status IDs; custom statuses use other IDs and count as open.
STATUS_RESOLVED = "4"
STATUS_CLOSED = "5"
BUILTIN_STATUSES = {1: "New", 2: "Open", 3: "On Hold", 4: "Resolved", 5: "Closed"}
# A note may never move a ticket to New or Closed (ITFlow refuses both too; this also covers older servers).
UNSETTABLE_STATUSES = frozenset({1, 5})
# The original --status values, kept so existing callers and their output don't change.
STATUS_ALIASES = {"open": 2, "on-hold": 3, "resolved": 4}
STATUS_NAME_LIMIT = 100
STATUS_SCAN_MAX = 10_000
STATUS_SAMPLES = 3
STATUS_CACHE_FILE = "status_cache.json"
BRIEF_TEXT_LIMIT = 500
MAX_NOTE_MINUTES = 24 * 60
WIRE_TIME = re.compile(r"\d{2}:[0-5]\d:00")
EMAIL = re.compile(r"[^@\s<>,;\"']+@[^@\s<>,;\"']+\.[^@\s<>,;\"']+")


def time_worked(value: str) -> str:
    """Turn H:MM (or H:MM:00) into ITFlow's HH:MM:SS; ITFlow silently zeroes a bad value."""
    match = re.fullmatch(r"(\d{1,2}):([0-5]\d)(?::00)?", value.strip()) if isinstance(value, str) else None
    if not match:
        raise VaultFlowError("time must be H:MM, e.g. 0:45 or 1:30")
    minutes = int(match[1]) * 60 + int(match[2])
    if not 0 < minutes <= MAX_NOTE_MINUTES:
        raise VaultFlowError("time must be more than 0:00 and at most 24:00 per note")
    return f"{minutes // 60:02d}:{minutes % 60:02d}:00"


def _is_response_id(value: Any, *, allow_zero: bool = False) -> bool:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
        value = int(value)
    return type(value) is int and value >= (0 if allow_zero else 1)


def _settable_status_id(value: Any) -> bool:
    """A status ID a note may set: a real int (not bool or str), positive, not New or Closed."""
    return type(value) is int and value >= 2 and value not in UNSETTABLE_STATUSES


def clean_status_name(value: Any) -> str | None:
    """ITFlow status names are untrusted text: one plain line, capped, or None when unusable."""
    if not isinstance(value, str):
        return None
    text = " ".join("".join(ch for ch in value if ch.isprintable() or ch.isspace()).split())
    if not text or len(text) > STATUS_NAME_LIMIT:
        return None
    return text


def _validate_read_rows(endpoint: str, answer: dict[str, Any], params: dict[str, Any]) -> None:
    rows = answer["data"]
    if "count" in answer:
        count = answer["count"]
        if not _is_response_id(count, allow_zero=True) or int(count) != len(rows):
            raise VaultFlowError(f"ITFlow returned an invalid row count for {endpoint}")
    for row in rows:
        if not isinstance(row, dict):
            raise VaultFlowError(f"ITFlow returned an invalid row for {endpoint}")
        id_fields = READ_ID_FIELDS[endpoint]
        for field in id_fields:
            if not _is_response_id(row.get(field), allow_zero=field in {"ticket_client_id", "contact_client_id"}):
                raise VaultFlowError(f"ITFlow returned an invalid {field} for {endpoint}")
        text_field = READ_TEXT_FIELDS[endpoint]
        if not isinstance(row.get(text_field), str):
            raise VaultFlowError(f"ITFlow returned an invalid {text_field} for {endpoint}")
        if endpoint == "contacts/read.php" and row.get("contact_email") is not None and not isinstance(row["contact_email"], str):
            raise VaultFlowError(f"ITFlow returned an invalid contact_email for {endpoint}")
        for field in id_fields:
            if field in params and int(row[field]) != int(params[field]):
                raise VaultFlowError(f"ITFlow returned a row with an unexpected {field} for {endpoint}")
        if endpoint == "tickets/read.php" and "client_id" in params and int(row["ticket_client_id"]) != int(params["client_id"]):
            raise VaultFlowError("ITFlow returned a ticket outside the requested client")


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

    def _read_once(self, request: urllib.request.Request) -> bytes:
        with self.opener.open(request, timeout=20) as response:
            return response.read(2_000_001)

    def _read_body(self, request: urllib.request.Request) -> bytes:
        if request.get_method() != "GET":
            return self._read_once(request)
        try:
            return self._read_once(request)
        except urllib.error.HTTPError as exc:
            if exc.code not in RETRYABLE_READ_STATUS:
                raise
            exc.close()
        except TRANSPORT_ERRORS as exc:
            if not isinstance(getattr(exc, "reason", exc), RETRYABLE_READ_ERRORS):
                raise
        time.sleep(READ_RETRY_DELAY)
        return self._read_once(request)

    def request(self, method: str, endpoint: str, *, params=None, payload=None) -> dict[str, Any]:
        if method == "GET":
            if endpoint not in GET_ENDPOINTS or payload is not None or (params and set(params) - GET_FIELDS[endpoint]):
                raise VaultFlowError("Endpoint or method is outside Vault-Flow's ticket-only allowlist")
            if endpoint == "tickets/read.php":
                selectors = {"ticket_id", "client_id"} & (params or {}).keys()
                # The one selector-free ticket read: a bounded page for status discovery (TicketService.scan_statuses).
                discovery = (
                    params is not None and set(params) == {"limit", "offset"}
                    and type(params["limit"]) is int and 1 <= params["limit"] <= 100
                    and type(params["offset"]) is int and 0 <= params["offset"] <= STATUS_SCAN_MAX
                )
                if not discovery and (not selectors or any(not _is_response_id(params[field], allow_zero=field == "client_id") for field in selectors)):
                    raise VaultFlowError("Ticket read requires a valid ticket or client ID")
            if endpoint == "ticket_replies/read.php" and (not params or params.get("type") != "Internal"):
                raise VaultFlowError("Only internal ticket notes may be read")
            if endpoint == "ticket_replies/read.php" and "ticket_id" not in params:
                raise VaultFlowError("Internal note read requires a ticket ID")
            if endpoint == "clients/read.php" and (not params or not ({"client_name", "limit"} & set(params))):
                raise VaultFlowError("Client read requires a name or a page size")
            if endpoint == "contacts/read.php":
                if not params or type(params.get("client_id")) is not int or params["client_id"] < 1:
                    raise VaultFlowError("Contact read requires one client ID")
                if "contact_id" in params and (type(params["contact_id"]) is not int or params["contact_id"] < 1):
                    raise VaultFlowError("Contact read requires a positive contact ID")
        elif method == "POST":
            allowed = POST_FIELDS.get(endpoint)
            if allowed is None or params is not None or not isinstance(payload, dict) or set(payload) - allowed:
                raise VaultFlowError("Endpoint or field is outside Vault-Flow's ticket-only allowlist")
            if endpoint == "ticket_replies/create.php" and (
                payload.get("ticket_reply_type") != "Internal"
                or ("ticket_status" in payload and not _settable_status_id(payload["ticket_status"]))
            ):
                raise VaultFlowError("Only internal notes and settable ticket statuses (not New or Closed) are allowed")
            people = payload.get("ticket_people")
            if "ticket_people" in payload and (
                not isinstance(people, list) or any(type(i) is not int or i < 1 for i in people) or len(set(people)) != len(people)
            ):
                raise VaultFlowError("ticket_people must be a list of distinct positive contact IDs")
            if endpoint == "contacts/create.php" and (type(payload.get("client_id")) is not int or payload["client_id"] < 1):
                raise VaultFlowError("Contact create requires one client ID")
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
            raw = self._read_body(request)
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
            if exc.code == 403 and endpoint == "contacts/read.php":
                raise VaultFlowError("ITFlow denied the contact lookup (HTTP 403): give the API key's role Clients = Read") from exc
            if exc.code == 403 and endpoint == "contacts/create.php":
                raise VaultFlowError(
                    "ITFlow denied contact creation (HTTP 403): the key's role needs Clients = Modify and access to this client. "
                    "No contact was created."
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
        if success not in ("True", "False"):
            raise VaultFlowError("ITFlow returned an invalid success flag" + write_warning)
        if success != "True":
            message = str(answer.get("message") or "request failed").replace(self.config.api_key, "[redacted]")
            if method == "GET" and message == EMPTY_READ_MESSAGE and answer.get("data") in (None, []):
                return {"data": []}
            raise VaultFlowError(f"ITFlow API rejected request: {message}")
        if endpoint == "tickets/update.php":
            # ITFlow acknowledges ticket updates with a positive row count and no data list.
            if "data" not in answer and _is_response_id(answer.get("count")):
                return answer
            raise VaultFlowError(f"ITFlow acknowledged the update but returned an invalid result. {WRITE_WARNING}")
        if not isinstance(answer.get("data"), list):
            if method == "POST":
                raise VaultFlowError(f"ITFlow acknowledged the write but returned an invalid result. {WRITE_WARNING}")
            raise VaultFlowError("ITFlow response is missing data list")
        if method == "GET":
            _validate_read_rows(endpoint, answer, params or {})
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
    if isinstance(row.get("ticket_people"), list):
        out["ticket_people"] = sorted({int(i) for i in row["ticket_people"] if _is_response_id(i)})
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


def safe_contact(row: dict[str, Any]) -> dict[str, Any] | None:
    """Keep a contact's ID, name, title, email, client, and archived flag; drop phones, notes, PINs, and portal fields."""
    try:
        contact_id = positive_id(row.get("contact_id"), "contact_id")
        client_id = positive_id(row.get("contact_client_id"), "contact_client_id")
    except VaultFlowError:
        return None
    name = row.get("contact_name")
    if not isinstance(name, str) or not name.strip():
        return None
    def text(key):
        value = row.get(key)
        return value.strip() if isinstance(value, str) and value.strip() else None
    return {"contact_id": contact_id, "contact_name": name.strip(), "contact_title": text("contact_title"),
            "contact_email": text("contact_email"), "client_id": client_id, "archived": bool(row.get("contact_archived_at"))}


def _words(value: str) -> list[str]:
    return re.findall(r"[0-9a-z]+", value.casefold())


def safe_note(row: dict[str, Any]) -> dict[str, Any]:
    keys = ("ticket_reply_id", "ticket_reply", "ticket_reply_type", "ticket_reply_time_worked", "ticket_reply_created_at", "ticket_reply_by_name")
    return {key: row.get(key) for key in keys if key in row}


def _check_preview_flag(apply: bool, preview_token: str | None) -> None:
    if apply and (not isinstance(preview_token, str) or not re.fullmatch(r"[0-9a-f]{64}", preview_token)):
        raise VaultFlowError("Run a fresh preview and pass its preview_token with --apply --preview-token TOKEN")
    if not apply and preview_token is not None:
        raise VaultFlowError("--preview-token requires --apply")


class StatusCache:
    """Custom status names (IDs 6 and up) Vault-Flow has seen in ITFlow, kept between runs.

    ITFlow has no status-list endpoint, so a status no ticket is in right now can only be
    known from an earlier sighting. Entries are scoped to base_url and signed with the API
    key: a hand-edited file, or one from another instance or key, is ignored. Built-in
    statuses (1-5) come from code and are never stored. A cached ID only names a status;
    ITFlow still refuses a note that sets an inactive one.
    """

    def __init__(self, config: Config, path: Path | None):
        self.config = config
        self.path = path
        self.statuses: dict[int, dict[str, str]] = {}
        self.warning: str | None = None
        self._others: dict[str, Any] = {}
        self._dirty = False
        self._load()

    def _mac(self, entries: dict[str, Any]) -> str:
        message = json.dumps(["vault-flow-status-cache-v1", self.config.base_url, entries],
                             sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hmac.digest(self.config.api_key.encode("utf-8"), message, "sha256").hex()

    def _load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("instances"), dict):
                raise ValueError("unknown format")
            # Other instances' entries are kept on save (their signatures need their keys), but only if well formed.
            foreign = {url: entry for url, entry in data["instances"].items() if url != self.config.base_url}
            self._others = {url: entry for url, entry in foreign.items() if isinstance(url, str) and self._well_formed(entry)}
            notes = []
            if len(self._others) != len(foreign):
                notes.append(f"dropped {len(foreign) - len(self._others)} malformed entry(ies) for other ITFlow instances")
            if self.config.base_url not in data["instances"]:
                # Kept for the other instances (Vault-Flow may serve more than one); nothing known for this one yet.
                notes.append("no entry for this ITFlow instance yet; run statuses list to build it")
                self.warning = "Status cache: " + "; ".join(notes)
                return
            if notes:
                self.warning = "Status cache: " + "; ".join(notes)
            mine = data["instances"][self.config.base_url]
            if not self._well_formed(mine):
                raise ValueError("invalid entry for this ITFlow instance")
            if not hmac.compare_digest(mine["mac"], self._mac(mine["statuses"])):
                raise ValueError("signature does not match this ITFlow instance and API key")
            self.statuses = {int(key): {"name": e["name"], "last_seen": e["last_seen"]} for key, e in mine["statuses"].items()}
        except (OSError, UnicodeError, ValueError, RecursionError, AttributeError) as exc:
            self.statuses = {}
            self.warning = f"Status cache ignored ({exc}); run statuses list to rebuild it"

    @staticmethod
    def _well_formed(entry: Any) -> bool:
        """An instance entry: a signature string and custom-status IDs mapped to clean names and a date."""
        if not isinstance(entry, dict) or set(entry) != {"statuses", "mac"} or not isinstance(entry["mac"], str):
            return False
        if not re.fullmatch(r"[0-9a-f]{64}", entry["mac"]) or not isinstance(entry["statuses"], dict):
            return False
        for key, status in entry["statuses"].items():
            if not (isinstance(key, str) and re.fullmatch(r"[1-9][0-9]{0,9}", key) and int(key) not in BUILTIN_STATUSES):
                return False
            if not isinstance(status, dict) or set(status) != {"name", "last_seen"}:
                return False
            if clean_status_name(status["name"]) != status["name"]:
                return False
            if not isinstance(status["last_seen"], str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", status["last_seen"]):
                return False
        return True

    def learn(self, status_id: int, name: str | None) -> None:
        """Record a status seen on a ticket read. Live sightings replace older names."""
        if status_id in BUILTIN_STATUSES or status_id < 1 or name is None:
            return
        # Two IDs may share a name (or one was deleted and recreated). Keep both: the name is then
        # ambiguous and the caller must pick by ID, rather than Vault-Flow silently choosing one.
        today = time.strftime("%Y-%m-%d")
        if self.statuses.get(status_id) != {"name": name, "last_seen": today}:
            self.statuses[status_id] = {"name": name, "last_seen": today}
            self._dirty = True

    def save(self) -> None:
        """Best effort, atomic, owner-only. A failed save never blocks a ticket action."""
        if self.path is None or not self._dirty:
            return
        entries = {str(i): e for i, e in sorted(self.statuses.items())}
        data = {"version": 1, "instances": {**self._others, self.config.base_url: {"statuses": entries, "mac": self._mac(entries)}}}
        temp = None
        try:
            fd, temp = tempfile.mkstemp(prefix=".status_cache.", dir=self.path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                os.fchmod(handle.fileno(), 0o600)
                json.dump(data, handle, indent=2, sort_keys=True)
            os.replace(temp, self.path)
            temp = None
            self._dirty = False
        except OSError as exc:
            self.warning = f"Could not save the status cache: {exc}"
        finally:
            if temp is not None:
                try:
                    os.unlink(temp)
                except OSError:
                    pass


class TicketService:
    def __init__(self, api: ITFlowAPI, clients: dict[str, int] | None = None, status_cache: StatusCache | None = None):
        self.api = api
        self.clients = clients or {}
        self._directory: list[dict[str, Any]] | None = None
        self._contacts: dict[int, list[dict[str, Any]]] = {}
        self.status_cache = status_cache or StatusCache(api.config, None)
        self._scanned = False

    def _preview_token(self, endpoint: str, ticket: dict[str, Any], payload: dict[str, Any],
                       expected: str | None, extra: dict[str, Any] | None = None) -> str:
        config = self.api.config
        parts = ["vault-flow-preview-v1", config.base_url, endpoint, ticket, payload]
        if extra is not None:
            parts.append(extra)
        message = json.dumps(parts, sort_keys=True, separators=(",", ":")).encode("utf-8")
        token = hmac.digest(config.api_key.encode("utf-8"), message, "sha256").hex()
        if expected is not None and not hmac.compare_digest(token, expected):
            raise VaultFlowError("The ticket or requested change differs from the approved preview. Run a fresh preview.")
        return token

    def _paged_rows(self, endpoint: str, params: dict[str, Any], *, label: str,
                    limit: int | None = None, max_records: int = 10_000) -> Iterator[dict[str, Any]]:
        offset = 0
        while limit is None or offset < limit:
            # At the cap, probe for one more row to distinguish exactly full from incomplete.
            requested = min(100, max_records - offset + 1)
            if limit is not None:
                requested = min(requested, limit - offset)
            rows = self.api.request(
                "GET", endpoint, params={**params, "limit": requested, "offset": offset},
            )["data"]
            for index, row in enumerate(rows, start=offset):
                if index >= max_records:
                    raise VaultFlowError(f"{label} exceeds safe paging limit")
                yield row
            if len(rows) < requested:
                return
            offset += len(rows)

    def directory(self, max_records: int = 10_000) -> list[dict[str, Any]]:
        """Every client the key can see, reduced to ID, name, and archived flag."""
        if self._directory is None:
            rows = self._paged_rows("clients/read.php", {}, label="Client list", max_records=max_records)
            clients = (safe_client(row) for row in rows if isinstance(row, dict))
            self._directory = [client for client in clients if client is not None]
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

    def contacts(self, client_id: int, *, max_records: int = 10_000) -> list[dict[str, Any]]:
        """One client's contacts (archived included), reduced by safe_contact()."""
        client_id = positive_id(client_id, "client_id")
        if client_id not in self._contacts:
            rows = self._paged_rows(
                "contacts/read.php", {"client_id": client_id}, label="Contact list", max_records=max_records,
            )
            contacts = (safe_contact(row) for row in rows if isinstance(row, dict))
            self._contacts[client_id] = sorted(
                (contact for contact in contacts if contact and contact["client_id"] == client_id),
                key=lambda contact: contact["contact_name"].casefold(),
            )
        return self._contacts[client_id]

    def contact_list(self, client_id: int, *, include_archived: bool = False) -> list[dict[str, Any]]:
        return [c for c in self.contacts(client_id) if include_archived or not c["archived"]]

    def _contact_by_id(self, client_id: int, contact_id: int) -> dict[str, Any] | None:
        client_id = positive_id(client_id, "client_id")
        if client_id in self._contacts:
            return next((c for c in self._contacts[client_id] if c["contact_id"] == contact_id), None)
        rows = self.api.request(
            "GET", "contacts/read.php", params={"client_id": client_id, "contact_id": contact_id},
        )["data"]
        if len(rows) > 1:
            raise VaultFlowError("ITFlow returned multiple rows for one contact ID")
        contact = safe_contact(rows[0]) if rows else None
        if contact and contact["client_id"] == client_id:
            return contact
        return None

    def find_contacts(self, client_id: int, query: str) -> list[dict[str, Any]]:
        """By contact ID, by email (exact), else exact name, then every name containing all the words given."""
        query = required_text(query, "contact", 255)
        if query.isdecimal():
            contact = self._contact_by_id(client_id, int(query)) if _is_response_id(query) else None
            return [contact] if contact else []
        contacts = self.contacts(client_id)
        if "@" in query:
            return [c for c in contacts if (c["contact_email"] or "").casefold() == query.casefold()]
        exact = [c for c in contacts if c["contact_name"].casefold() == query.casefold()]
        if exact:
            return exact
        words = _words(query)
        if not words:
            return []
        return [c for c in contacts if all(any(w.startswith(word) for w in _words(c["contact_name"])) for word in words)]

    def contact(self, client_id: int, query: str) -> dict[str, Any]:
        """Exactly one active contact of this client, or an error listing the candidates."""
        matches = self.find_contacts(client_id, query)
        active = [c for c in matches if not c["archived"]]
        if len(active) == 1:
            return active[0]
        if len(active) > 1:
            options = "; ".join(f'{c["contact_name"]} <{c["contact_email"] or "no email"}> ({c["contact_id"]})' for c in active[:10])
            raise VaultFlowError(f"Contact matches more than one person: {options}. Use their email or contact ID")
        if matches:
            options = "; ".join(f'{c["contact_name"]} ({c["contact_id"]})' for c in matches[:10])
            raise VaultFlowError(f"Contact matches only archived contacts: {options}. Unarchive in ITFlow or pick someone else")
        raise VaultFlowError(f"No contact at client {client_id} matches {query!r}. Check the vault Contact note or ask; create with contacts create")

    def create_contact(self, client_id: int, name: str, email: str, *, title: str | None = None, phone: str | None = None,
                       mobile: str | None = None, apply: bool = False, allow_duplicate: bool = False) -> dict[str, Any]:
        client_id = positive_id(client_id, "client_id")
        name = required_text(name, "contact name", 200)
        email = required_text(email, "email", 200)
        if not EMAIL.fullmatch(email):
            raise VaultFlowError("email must be one plain address, e.g. pat@example.com")
        fields: dict[str, Any] = {"client_id": client_id, "contact_name": name, "contact_email": email}
        for key, value in (("contact_title", title), ("contact_phone", phone), ("contact_mobile", mobile)):
            if value is not None:
                fields[key] = required_text(value, key.removeprefix("contact_"), 200)
        for key in ("contact_phone", "contact_mobile"):
            if key in fields and not re.fullmatch(r"[0-9+().\- ]{7,30}", fields[key]):
                raise VaultFlowError(f"{key.removeprefix('contact_')} must be a phone number")
        contacts = self.contacts(client_id)
        same_email = [c for c in contacts if (c["contact_email"] or "").casefold() == email.casefold()]
        if same_email:
            # ITFlow refuses a second contact with the same email at a client, so this is never overridable.
            return {"blocked": "duplicate_email", "matches": same_email}
        same_name = [c for c in contacts if c["contact_name"].casefold() == name.casefold()]
        if same_name and not allow_duplicate:
            return {"blocked": "possible_duplicate", "matches": same_name}
        similar = [c for c in self.find_contacts(client_id, name) if c not in same_name]
        plan = {"action": "create_contact", "fields": fields, "similar_contacts": similar[:10]}
        if not apply:
            return {"preview": plan}
        answer = self.api.request("POST", "contacts/create.php", payload=fields)
        contact_id = write_insert_id(answer, "contact_id")
        self._contacts.pop(client_id, None)
        result: dict[str, Any] = {"created": {"contact_id": contact_id, "contact_name": name, "client_id": client_id}}
        try:
            visible = self._contact_by_id(client_id, contact_id) is not None
        except VaultFlowError:
            visible = False
        if not visible:
            result["warning"] = "Contact created but not visible in this client's contact list. Check ITFlow before linking it."
        return result

    def people(self, client_id: int, refs: list[str]) -> list[dict[str, Any]]:
        """Resolve contact IDs, emails, or names to this client's active contacts, for ticket_people."""
        if client_id == 0:
            raise VaultFlowError("Internal tickets have no client contacts to link")
        found: dict[int, dict[str, Any]] = {}
        for ref in refs:
            person = self.contact(client_id, ref)
            found[person["contact_id"]] = {"contact_id": person["contact_id"], "contact_name": person["contact_name"]}
        return sorted(found.values(), key=lambda c: c["contact_id"])

    def ticket(self, ticket_id: int) -> dict[str, Any]:
        ticket_id = positive_id(ticket_id, "ticket_id")
        rows = self.api.request("GET", "tickets/read.php", params={"ticket_id": ticket_id})["data"]
        if len(rows) != 1:
            raise VaultFlowError("Ticket was not found or is not visible to this API key")
        ticket = safe_ticket(rows[0])
        # Every single-ticket read also teaches the status cache its status name, at no extra cost.
        self.status_cache.learn(int(ticket["ticket_status"]), clean_status_name(ticket.get("ticket_status_name")))
        self.status_cache.save()
        return ticket

    def known_statuses(self) -> dict[int, str]:
        return {**BUILTIN_STATUSES, **{i: e["name"] for i, e in self.status_cache.statuses.items()}}

    def scan_statuses(self, max_records: int = STATUS_SCAN_MAX) -> dict[str, Any]:
        """Find every status a visible ticket is in: one paged list read, then one ticket read per status for its name.

        Read-only. Only counts leave this method, never ticket rows.
        """
        counts: dict[int, int] = {}
        samples: dict[int, list[int]] = {}
        scanned = offset = last_id = 0
        complete = True
        while True:
            if scanned >= max_records:
                # At the cap, probe for one more row to tell exactly full from incomplete.
                complete = not self.api.request("GET", "tickets/read.php", params={"limit": 1, "offset": offset})["data"]
                break
            requested = min(100, max_records - scanned)
            rows = self.api.request("GET", "tickets/read.php", params={"limit": requested, "offset": offset})["data"]
            if len(rows) > requested:
                raise VaultFlowError("ITFlow returned more tickets than requested during the status scan")
            for row in rows:
                ticket_id = int(row["ticket_id"])
                if ticket_id <= last_id:
                    raise VaultFlowError("The ticket list changed during the status scan (repeated or out-of-order IDs); run it again")
                last_id = ticket_id
                status_id = int(row["ticket_status"])
                counts[status_id] = counts.get(status_id, 0) + 1
                if len(samples.setdefault(status_id, [])) < STATUS_SAMPLES:
                    samples[status_id].append(ticket_id)
            scanned += len(rows)
            offset += len(rows)
            if len(rows) < requested:
                break
        live: dict[int, dict[str, Any]] = {}
        for status_id in sorted(counts):
            name = None
            for ticket_id in samples[status_id]:
                rows = self.api.request("GET", "tickets/read.php", params={"ticket_id": ticket_id})["data"]
                if len(rows) != 1:
                    continue
                if "ticket_status_name" not in rows[0]:
                    raise VaultFlowError("This ITFlow server doesn't return ticket_status_name on ticket reads; status discovery needs a newer ITFlow")
                if int(rows[0]["ticket_status"]) != status_id:
                    continue  # The ticket moved since the list read; its new name belongs to another ID.
                name = clean_status_name(rows[0]["ticket_status_name"])
                break
            if name is None and status_id in BUILTIN_STATUSES:
                name = BUILTIN_STATUSES[status_id]
            self.status_cache.learn(status_id, name)
            live[status_id] = {"name": name, "tickets": counts[status_id]}
        self.status_cache.save()
        self._scanned = True
        return {"complete": complete, "tickets_scanned": scanned, "live": live}

    def status_list(self, *, refresh: bool = True) -> dict[str, Any]:
        scan = self.scan_statuses() if refresh else None
        live = scan["live"] if scan else {}
        cached = self.status_cache.statuses
        statuses = []
        for status_id in sorted(set(BUILTIN_STATUSES) | set(cached) | set(live)):
            entry = live.get(status_id)
            name = (entry or {}).get("name") or cached.get(status_id, {}).get("name") or BUILTIN_STATUSES.get(status_id)
            if entry:
                tickets, source = entry["tickets"], "live"
            else:
                tickets = 0 if scan and scan["complete"] else None
                source = "built-in" if status_id in BUILTIN_STATUSES else "cached"
            row = {"status_id": status_id, "status_name": name, "tickets": tickets,
                   "settable": status_id not in UNSETTABLE_STATUSES and name is not None, "source": source}
            if status_id in cached:
                row["last_seen"] = cached[status_id]["last_seen"]
            statuses.append(row)
        result: dict[str, Any] = {"statuses": statuses}
        if scan:
            result.update(complete=scan["complete"], tickets_scanned=scan["tickets_scanned"])
        result["note"] = ("Lists built-in statuses plus every status a ticket visible to this key is in, or was in when "
                          "Vault-Flow last read it. Missing one? Put any ticket in it in ITFlow, then run statuses list.")
        if self.status_cache.warning:
            result["cache_warning"] = self.status_cache.warning
        return result

    def resolve_status(self, value: str, *, allow_scan: bool) -> tuple[int, str]:
        """Turn --status (alias, ID, or exact name ignoring case) into one settable status. Never guesses."""
        query = " ".join(required_text(value, "status", STATUS_NAME_LIMIT).split())
        if query in STATUS_ALIASES:
            status_id = STATUS_ALIASES[query]
            return status_id, BUILTIN_STATUSES[status_id]

        def matches() -> list[int]:
            known = self.known_statuses()
            if query.isdecimal():
                return [int(query)] if int(query) in known else []
            return [i for i, name in known.items() if name.casefold() == query.casefold()]

        found = matches()
        if not found and allow_scan and not self._scanned:
            self.scan_statuses()
            found = matches()
        known = self.known_statuses()
        if len(found) > 1:
            options = "; ".join(f"{known[i]} ({i})" for i in found)
            raise VaultFlowError(f"Status {query!r} matches more than one status: {options}. Use the status ID")
        if not found:
            options = "; ".join(f"{name} ({i})" for i, name in sorted(known.items()) if i not in UNSETTABLE_STATUSES)
            hint = ("Run statuses list to refresh, then preview again." if not allow_scan else
                    "It may exist but no ticket visible to this key is in it: put any ticket in it in ITFlow, then run statuses list.")
            raise VaultFlowError(f"Unknown status {query!r}. Known settable statuses: {options}. {hint}")
        status_id = found[0]
        if status_id in UNSETTABLE_STATUSES:
            raise VaultFlowError(f"A note can't set a ticket to {known[status_id]}")
        return status_id, known[status_id]

    def tickets(self, client_id: int, *, limit: int | None = None, max_records: int = 10_000,
                open_only: bool = False) -> list[dict[str, Any]]:
        client_id = positive_id(client_id, "client_id", allow_zero=True)
        rows = self._paged_rows(
            "tickets/read.php", {"client_id": client_id}, label="Ticket list",
            limit=None if open_only else limit, max_records=max_records,
        )
        if open_only:
            rows = (row for row in rows if str(row.get("ticket_status")) not in (STATUS_RESOLVED, STATUS_CLOSED))
            rows = islice(rows, limit)
        return [safe_ticket(row) for row in rows]

    def ticket_listing(self, client_id: int, *, limit: int, open_only: bool = False, newest: bool = False) -> dict[str, Any]:
        # ITFlow returns oldest first, so newest-first requires reading to the end.
        tickets = self.tickets(client_id, limit=None if newest else limit + 1, open_only=open_only)
        if newest:
            tickets.sort(key=lambda t: int(t["ticket_id"]) if str(t.get("ticket_id", "")).isdigit() else 0, reverse=True)
        result = {"tickets": tickets[:limit], "limit": limit, "has_more": len(tickets) > limit}
        if open_only or newest:
            result.update(open_only=open_only, newest_first=newest)
        return result

    def notes(self, ticket_id: int) -> list[dict[str, Any]]:
        ticket = self.ticket(ticket_id)
        params = {"ticket_id": ticket_id, "type": "Internal", "client_id": ticket["ticket_client_id"]}
        rows = self._paged_rows("ticket_replies/read.php", params, label="Note list")
        return [safe_note(row) for row in rows if row.get("ticket_reply_type") == "Internal"]

    def create_ticket(self, client_id: int, subject: str, details: str, priority: str = "Medium", *, apply: bool = False,
                      allow_duplicate: bool = False, people: list[str] | None = None) -> dict[str, Any]:
        client_id = positive_id(client_id, "client_id", allow_zero=True)
        subject = required_text(subject, "subject", 255)
        details = required_text(details, "details")
        if priority not in {"Low", "Medium", "High", "Urgent"}:
            raise VaultFlowError("priority must be Low, Medium, High, or Urgent")
        if not allow_duplicate:
            matches = [
                ticket for ticket in self.tickets(client_id)
                if ticket.get("ticket_subject", "").strip().casefold() == subject.casefold()
                and str(ticket.get("ticket_status")) != STATUS_CLOSED
            ]
            if matches:
                return {"blocked": "possible_duplicate", "matches": matches}
        linked = self.people(client_id, people) if people else []
        plan = {"action": "create_ticket", "client_id": client_id, "subject": subject, "details": details, "priority": priority}
        if linked:
            plan["people"] = linked
        if not apply:
            return {"preview": plan}
        payload = {"client_id": client_id, "ticket_subject": subject, "ticket_details": render_text(details), "ticket_priority": priority}
        if linked:
            payload["ticket_people"] = [c["contact_id"] for c in linked]
        answer = self.api.request("POST", "tickets/create.php", payload=payload)
        return {"created": {"ticket_id": write_insert_id(answer, "ticket_id"), "reference": answer.get("ticket_reference")}}

    def update_ticket(self, ticket_id: int, *, subject: str | None = None, details: str | None = None, priority: str | None = None,
                      add_people: list[str] | None = None, remove_people: list[str] | None = None, clear_people: bool = False,
                      apply: bool = False, preview_token: str | None = None) -> dict[str, Any]:
        _check_preview_flag(apply, preview_token)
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
        if add_people or remove_people or clear_people:
            if clear_people and (add_people or remove_people):
                raise VaultFlowError("Use clear_people alone, not with people to add or remove")
            if "ticket_people" not in ticket:
                raise VaultFlowError("ITFlow did not return this ticket's people; it needs ITFlow 26.12.13 (database 4.8.6) or later")
            client_id = positive_id(ticket["ticket_client_id"], "client_id", allow_zero=True)
            current = set(ticket["ticket_people"])
            added = {c["contact_id"] for c in self.people(client_id, add_people)} if add_people else set()
            removed = set()
            for ref in remove_people or []:
                query = required_text(ref, "contact", 255)
                if query.isdecimal() and int(query) in current:
                    removed.add(int(query))
                else:
                    removed.add(self.contact(client_id, query)["contact_id"])
            wanted = set() if clear_people else (current | added) - removed
            if wanted == current:
                raise VaultFlowError("The ticket's people would not change")
            changes["ticket_people"] = sorted(wanted)
        if not changes:
            raise VaultFlowError("Specify at least one ticket field to update")
        endpoint = "tickets/update.php"
        payload = {"ticket_id": ticket_id, "client_id": ticket["ticket_client_id"], **changes}
        token = self._preview_token(endpoint, ticket, payload, preview_token)
        if not apply:
            plan = {"action": "update_ticket", "ticket_id": ticket_id, "client_id": ticket["ticket_client_id"],
                    "changes": changes, "preview_token": token}
            plan["target"] = {"reference": ticket["reference"], "subject": ticket.get("ticket_subject")}
            plan["current"] = {field: ticket.get(field) for field in changes}
            if "ticket_people" in changes:
                names = {c["contact_id"]: c["contact_name"] for c in self.contacts(positive_id(ticket["ticket_client_id"], "client_id"))}
                plan["people_names"] = {str(i): names.get(i) for i in sorted(set(changes["ticket_people"]) | set(ticket["ticket_people"]))}
            return {"preview": plan}
        self.api.request("POST", endpoint, payload=payload)
        return {"updated": {"ticket_id": ticket_id, "reference": ticket["reference"]}}

    def add_note(self, ticket_id: int, text: str, *, apply: bool = False, status: str | None = None,
                 time: str | None = None, preview_token: str | None = None) -> dict[str, Any]:
        _check_preview_flag(apply, preview_token)
        ticket = self.ticket(ticket_id)
        if str(ticket.get("ticket_status")) == "5":
            raise VaultFlowError("Closed tickets cannot take notes")
        text = required_text(text, "note")
        # Apply never scans: a name must resolve from what the preview already saw, or the token check fails.
        status_id, status_name = self.resolve_status(status, allow_scan=not apply) if status is not None else (None, None)
        worked = time_worked(time) if time is not None else None
        endpoint = "ticket_replies/create.php"
        payload = {"ticket_id": ticket_id, "client_id": ticket["ticket_client_id"],
                   "ticket_reply": render_text(text), "ticket_reply_type": "Internal"}
        if status_id is not None:
            payload["ticket_status"] = status_id
        if worked is not None:
            payload["ticket_reply_time_worked"] = worked
        # Bind the status name too, so a rename between preview and apply needs a fresh preview.
        extra = {"status_name": status_name} if status_id is not None else None
        token = self._preview_token(endpoint, ticket, payload, preview_token, extra)
        if not apply:
            plan = {"action": "add_internal_note", "ticket_id": ticket_id, "client_id": ticket["ticket_client_id"],
                    "note": text, "status": status, "preview_token": token}
            if status_id is not None:
                plan.update(status_id=status_id, status_name=status_name,
                            current_status={"id": int(ticket["ticket_status"]), "name": ticket.get("ticket_status_name")})
            if worked is not None:
                plan["time_worked"] = worked
            plan["target"] = {"reference": ticket["reference"], "subject": ticket.get("ticket_subject")}
            return {"preview": plan}
        answer = self.api.request("POST", endpoint, payload=payload)
        added = {"ticket_id": ticket_id, "note_id": write_insert_id(answer, "note_id"), "status": status}
        if worked is not None:
            added["time_worked"] = worked
        result: dict[str, Any] = {"added": added}
        if status_id is None:
            return result
        added.update(status_id=status_id, status_name=status_name)
        # Read back so the caller sees the status ITFlow actually holds. The note exists either way: never retry.
        try:
            after = self.ticket(ticket_id)
        except VaultFlowError as exc:
            result["warning"] = f"Note {added['note_id']} was added; do not retry. Could not read the ticket back to confirm its status: {exc}"
            return result
        added["ticket_status"] = {"id": int(after["ticket_status"]), "name": after.get("ticket_status_name")}
        read_name = clean_status_name(after.get("ticket_status_name"))
        if read_name is None and int(after["ticket_status"]) == status_id:
            result["warning"] = (f"Note {added['note_id']} was added; do not retry. The status ID reads back as {status_id}, "
                                 f"but ITFlow returned no usable status name, so {status_name!r} is unconfirmed. Check ITFlow.")
        elif int(after["ticket_status"]) != status_id or read_name.casefold() != status_name.casefold():
            result["warning"] = (f"Note {added['note_id']} was added; do not retry. The ticket's status reads back as "
                                 f"{after.get('ticket_status_name')!r} ({after['ticket_status']}), not {status_name!r} ({status_id}). Check ITFlow.")
        return result
