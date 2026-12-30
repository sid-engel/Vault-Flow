"""JSON-first command line interface for people and local agents."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .core import STATUS_CACHE_FILE, Config, ITFlowAPI, StatusCache, TicketService, VaultFlowError, plain_text


DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / "config.toml"


def _client_selector(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--client", help="Client name: local alias, exact ITFlow name, or words in it")
    group.add_argument("--client-id", type=int, help="ITFlow client ID; 0 means an internal ticket")


PERSON_HELP = "Client contact the ticket is about: contact ID, email, or name (repeatable). Linked, never emailed"


def _text_selector(parser: argparse.ArgumentParser, label: str) -> None:
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(f"--{label}", help=f"{label.capitalize()} as plain text")
    group.add_argument(f"--{label}-file", metavar="PATH", help="Read text from PATH, or - for stdin")


def _brief(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--brief", action="store_true", help="Plain-text details and notes, cut to 500 characters")


def _briefed(rows, field):
    return [{**row, field: plain_text(row.get(field))} if field in row else row for row in rows]


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="vault-flow", description="Ticket-only ITFlow CLI. Writes require --apply; output is JSON.")
    root.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="Local TOML config file")
    sub = root.add_subparsers(dest="area", required=True)

    clients = sub.add_parser("clients", help="Find client IDs by name (ID and name only)")
    client_sub = clients.add_subparsers(dest="command", required=True)
    find = client_sub.add_parser("find", help="Resolve a client name to one ITFlow client ID")
    find.add_argument("name")
    client_list = client_sub.add_parser("list", help="List clients visible to this API key")
    client_list.add_argument("--archived", action="store_true", help="Include archived clients")
    client_create = client_sub.add_parser("create", help="Create a client (name and basic profile only), after a duplicate check")
    client_create.add_argument("--name", required=True)
    client_create.add_argument("--type", dest="client_type", help="Industry, e.g. Mortgage")
    client_create.add_argument("--website")
    client_create.add_argument("--referral", help="Who referred them")
    client_create.add_argument("--abbreviation", help="Up to 6 characters")
    client_create.add_argument("--lead", action="store_true", help="Mark as a lead (prospect) instead of a client")
    client_create.add_argument("--allow-duplicate", action="store_true", help="Allow an exact-name match")
    client_create.add_argument("--apply", action="store_true", help="Perform the write; otherwise preview")

    contacts = sub.add_parser("contacts", help="Find or create a client's contacts (ID, name, title, email only)")
    contact_sub = contacts.add_subparsers(dest="command", required=True)
    contact_list = contact_sub.add_parser("list", help="List a client's contacts")
    _client_selector(contact_list)
    contact_list.add_argument("--archived", action="store_true", help="Include archived contacts")
    contact_find = contact_sub.add_parser("find", help="Resolve a contact ID, email, or name to one contact")
    _client_selector(contact_find)
    contact_find.add_argument("query")
    contact_create = contact_sub.add_parser("create", help="Create a contact at a client, after a duplicate check")
    _client_selector(contact_create)
    contact_create.add_argument("--name", required=True, help="Full name")
    contact_create.add_argument("--email", required=True, help="ITFlow requires an email; never guess one")
    contact_create.add_argument("--title")
    contact_create.add_argument("--phone")
    contact_create.add_argument("--mobile")
    contact_create.add_argument("--allow-duplicate", action="store_true", help="Allow an exact-name match (never a duplicate email)")
    contact_create.add_argument("--apply", action="store_true", help="Perform the write; otherwise preview")

    tickets = sub.add_parser("tickets", help="Read and manage tickets")
    ticket_sub = tickets.add_subparsers(dest="command", required=True)
    listing = ticket_sub.add_parser("list", help="List a client's tickets")
    _client_selector(listing)
    listing.add_argument("--limit", type=int, default=50, help="Number to show; default 50")
    listing.add_argument("--open", action="store_true", help="Leave out Resolved and Closed tickets")
    listing.add_argument("--newest", action="store_true", help="Newest first (ITFlow returns oldest first)")
    _brief(listing)
    show = ticket_sub.add_parser("show", help="Show one ticket")
    show.add_argument("ticket_id", type=int)
    _brief(show)
    create = ticket_sub.add_parser("create", help="Create a ticket, after a duplicate check")
    _client_selector(create)
    create.add_argument("--subject", required=True)
    _text_selector(create, "details")
    create.add_argument("--priority", choices=["Low", "Medium", "High", "Urgent"], default="Medium")
    create.add_argument("--person", action="append", metavar="CONTACT", help=PERSON_HELP)
    create.add_argument("--allow-duplicate", action="store_true", help="Allow an exact-subject open/resolved match")
    create.add_argument("--apply", action="store_true", help="Perform the write; otherwise preview")
    update = ticket_sub.add_parser("update", help="Change subject, details, priority, or the people it's about")
    update.add_argument("ticket_id", type=int)
    update.add_argument("--subject")
    details_group = update.add_mutually_exclusive_group()
    details_group.add_argument("--details")
    details_group.add_argument("--details-file", metavar="PATH")
    update.add_argument("--priority", choices=["Low", "Medium", "High", "Urgent"])
    update.add_argument("--add-person", action="append", metavar="CONTACT", help=PERSON_HELP + "; keeps those already linked")
    update.add_argument("--remove-person", action="append", metavar="CONTACT", help="Unlink a contact (repeatable)")
    update.add_argument("--clear-people", action="store_true", help="Unlink every contact")
    update.add_argument("--apply", action="store_true")
    update.add_argument("--preview-token", metavar="TOKEN", help="Token from the approved preview; required with --apply")

    statuses = sub.add_parser("statuses", help="Ticket statuses ITFlow has (found from tickets; ITFlow has no status list)")
    status_sub = statuses.add_subparsers(dest="command", required=True)
    status_list = status_sub.add_parser("list", help="Scan visible tickets for their statuses and show every known status")
    status_list.add_argument("--cached", action="store_true", help="Show built-in and remembered statuses without scanning")

    notes = sub.add_parser("notes", help="Internal ticket notes only")
    note_sub = notes.add_subparsers(dest="command", required=True)
    note_list = note_sub.add_parser("list", help="List internal notes on a ticket")
    note_list.add_argument("ticket_id", type=int)
    _brief(note_list)
    add = note_sub.add_parser("add", help="Add an internal note, optionally moving ticket status")
    add.add_argument("ticket_id", type=int)
    _text_selector(add, "text")
    add.add_argument("--status", metavar="STATUS",
                     help="Status to set with this note: open, on-hold, resolved, or any status name or ID from statuses list "
                          "(not New or Closed)")
    add.add_argument("--time", metavar="H:MM", help="Time worked to record on this note, e.g. 0:45 or 1:30")
    add.add_argument("--apply", action="store_true")
    add.add_argument("--preview-token", metavar="TOKEN", help="Token from the approved preview; required with --apply")

    return root


def _file_or_text(args, name: str) -> str | None:
    value = getattr(args, name, None)
    file_name = getattr(args, f"{name}_file", None)
    if file_name is None:
        return value
    try:
        if file_name == "-":
            value = sys.stdin.read(20_001)
        else:
            with Path(file_name).open(encoding="utf-8") as source:
                value = source.read(20_001)
    except (OSError, UnicodeError) as exc:
        raise VaultFlowError(f"Could not read {name} file: {exc}") from exc
    if len(value) > 20_000:
        raise VaultFlowError(f"{name} file exceeds 20000 characters")
    return value


def execute(args, service: TicketService):
    if args.area == "clients":
        if args.command == "list":
            return {"clients": service.client_list(include_archived=args.archived)}
        if args.command == "create":
            return service.create_client(
                args.name, client_type=args.client_type, website=args.website, referral=args.referral,
                abbreviation=args.abbreviation, lead=args.lead, apply=args.apply, allow_duplicate=args.allow_duplicate,
            )
        return {"client": service.client(client_name=args.name)}
    if args.area == "contacts":
        client = service.client(client_id=args.client_id, client_name=args.client)
        if client["client_id"] == 0:
            raise VaultFlowError("Internal (client 0) has no contacts")
        if args.command == "list":
            return {"client": client, "contacts": service.contact_list(client["client_id"], include_archived=args.archived)}
        if args.command == "find":
            return {"client": client, "contact": service.contact(client["client_id"], args.query)}
        if args.command == "create":
            result = service.create_contact(
                client["client_id"], args.name, args.email, title=args.title, phone=args.phone, mobile=args.mobile,
                apply=args.apply, allow_duplicate=args.allow_duplicate,
            )
            return {"client": client, **result}
    if args.area == "tickets":
        if args.command == "list":
            if not 1 <= args.limit <= 1000:
                raise VaultFlowError("limit must be between 1 and 1000")
            client = service.client(client_id=args.client_id, client_name=args.client)
            listing = service.ticket_listing(client["client_id"], limit=args.limit, open_only=args.open, newest=args.newest)
            if args.brief:
                listing["tickets"] = _briefed(listing["tickets"], "ticket_details")
            return {"client": client, **listing}
        if args.command == "show":
            ticket = service.ticket(args.ticket_id)
            return {"ticket": _briefed([ticket], "ticket_details")[0] if args.brief else ticket}
        if args.command == "create":
            client = service.client(client_id=args.client_id, client_name=args.client)
            result = service.create_ticket(
                client["client_id"], args.subject, _file_or_text(args, "details"), args.priority,
                apply=args.apply, allow_duplicate=args.allow_duplicate, people=args.person,
            )
            return {"client": client, **result}
        if args.command == "update":
            return service.update_ticket(
                args.ticket_id, subject=args.subject, details=_file_or_text(args, "details"), priority=args.priority,
                add_people=args.add_person, remove_people=args.remove_person, clear_people=args.clear_people,
                apply=args.apply, preview_token=args.preview_token,
            )
    if args.area == "statuses":
        return service.status_list(refresh=not args.cached)
    if args.area == "notes":
        if args.command == "list":
            notes = service.notes(args.ticket_id)
            return {"notes": _briefed(notes, "ticket_reply") if args.brief else notes}
        if args.command == "add":
            return service.add_note(
                args.ticket_id, _file_or_text(args, "text"), apply=args.apply, status=args.status,
                time=args.time, preview_token=args.preview_token,
            )
    raise VaultFlowError("Unknown command")


def main(argv=None, service: TicketService | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if service is None:
            config = Config.load(args.config)
            cache = StatusCache(config, args.config.resolve().parent / STATUS_CACHE_FILE)
            service = TicketService(ITFlowAPI(config), clients=config.clients, status_cache=cache)
        result = execute(args, service)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 3 if "blocked" in result else 0
    except VaultFlowError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
