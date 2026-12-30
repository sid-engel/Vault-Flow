import contextlib
import http.client
import io
import json
import tempfile
import unittest
import urllib.error
from urllib.parse import parse_qs, urlsplit
from pathlib import Path
from unittest.mock import patch

from vault_flow.cli import main
from vault_flow.core import READ_RETRY_DELAY, WRITE_WARNING, Config, ITFlowAPI, StatusCache, TicketService, VaultFlowError, plain_text


def ticket(ticket_id, subject, status="2", client_id="7"):
    return {
        "ticket_id": str(ticket_id), "ticket_prefix": "TCK-", "ticket_number": str(ticket_id),
        "ticket_client_id": client_id, "ticket_subject": subject, "ticket_status": status,
        "ticket_priority": "Medium", "ticket_billable": "1", "ticket_invoice_id": "999",
        "ticket_url_key": "guest-secret",
    }


class FakeAPI:
    def __init__(self):
        self.calls = []
        self.config = Config("https://itflow.example.com", "fake-key-123")
        self.ticket_rows = [ticket(11, "Printer offline")]
        self.post_response = None

    def request(self, method, endpoint, *, params=None, payload=None):
        self.calls.append((method, endpoint, params, payload))
        if endpoint == "tickets/read.php":
            if "ticket_id" in params:
                rows = [row for row in self.ticket_rows if row["ticket_id"] == str(params["ticket_id"])]
            else:
                rows = self.ticket_rows[params["offset"]:params["offset"] + params["limit"]]
            return {"data": rows}
        if endpoint == "ticket_replies/read.php":
            return {"data": [{"ticket_reply_id": "4", "ticket_reply": "<p>Done</p>", "ticket_reply_type": "Internal", "ticket_reply_time_worked": "01:00:00"}]}
        if method == "POST":
            if self.post_response is not None:
                return self.post_response
            return {"success": "True", "data": [{"insert_id": 88}], "ticket_reference": "TCK-88", "ticket_url": "https://guest.example/secret"}
        raise AssertionError((method, endpoint))


class WireResponse:
    def __init__(self, data):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        pass

    def read(self, *_):
        if isinstance(self.data, Exception):
            raise self.data
        return self.data


class FakeOpener:
    def __init__(self, response=b'{"success":"True","data":[{"insert_id":12}]}'):
        self.requests = []
        self.response = response

    def open(self, request, timeout):
        self.requests.append(request)
        response = self.response(request) if callable(self.response) else self.response
        return WireResponse(response)


def wire_answer(data):
    return json.dumps({"success": "True", "data": data}).encode()


EMPTY_WIRE_ANSWER = b'{"success":"False","message":"No resource (for this client and company) with the specified parameter(s)."}'
CREATE = ["tickets", "create", "--client", "Example Dental", "--subject", "Printer offline", "--details", "Needs help"]
UPDATE = ["tickets", "update", "1042", "--subject", "Printer repaired", "--priority", "High"]
NOTE = ["notes", "add", "1042", "--text", "Checked", "--status", "resolved"]
LIST = ["tickets", "list", "--client", "Example Dental"]


class WireTestCase(unittest.TestCase):
    """Real service and API client over a fake opener; shared helpers."""

    def setUp(self):
        self.config = Config("https://itflow.example.com", "fake-key-123", {"Example Dental": 7})
        self.ticket = {**ticket(1042, "Printer offline"), "ticket_prefix": "TKT-"}
        self.rows = [self.ticket]
        self.read_failure = None
        self.post_response = None
        self.status_names = {2: "Open", 3: "On Hold", 4: "Resolved"}
        self.opener = FakeOpener(self.response_for)
        self.api = ITFlowAPI(self.config, self.opener)
        self.service = TicketService(self.api, clients=self.config.clients)
        sleep_patch = patch("vault_flow.core.time.sleep")
        self.sleep = sleep_patch.start()
        self.addCleanup(sleep_patch.stop)

    def response_for(self, request):
        parsed = urlsplit(request.full_url)
        if request.get_method() == "POST":
            if isinstance(self.post_response, urllib.error.HTTPError):
                raise self.post_response
            if self.post_response is not None:
                return self.post_response
            if parsed.path.endswith("/tickets/update.php"):
                return b'{"success":"True","count":1}'
            sent = json.loads(request.data)
            if parsed.path.endswith("/ticket_replies/create.php") and "ticket_status" in sent:
                # Like ITFlow: a note's status change shows on the next ticket read.
                self.ticket["ticket_status"] = str(sent["ticket_status"])
                if "ticket_status_name" in self.ticket:
                    self.ticket["ticket_status_name"] = self.status_names.get(sent["ticket_status"])
            return wire_answer([{"insert_id": 12}])
        if self.read_failure is not None:
            if isinstance(self.read_failure, urllib.error.HTTPError):
                raise self.read_failure
            return self.read_failure
        if parsed.path.endswith("/ticket_replies/read.php"):
            return EMPTY_WIRE_ANSWER
        self.assertTrue(parsed.path.endswith("/tickets/read.php"))
        query = parse_qs(parsed.query)
        if "ticket_id" in query:
            rows = [self.ticket]
        else:
            offset = int(query.get("offset", ["0"])[0])
            limit = int(query.get("limit", ["100"])[0])
            client_id = query.get("client_id", [None])[0]
            rows = [row for row in self.rows if client_id is None or str(row["ticket_client_id"]) == client_id]
            rows = rows[offset:offset + limit]
        return wire_answer(rows) if rows else EMPTY_WIRE_ANSWER

    def cli(self, args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(args, service=self.service)
        return code, stdout.getvalue(), stderr.getvalue()

    def success(self, args):
        code, stdout, stderr = self.cli(args)
        self.assertEqual((code, stderr), (0, ""))
        return json.loads(stdout)

    def approved_args(self, args):
        if args[:2] in (["tickets", "update"], ["notes", "add"]):
            token = self.success(args)["preview"]["preview_token"]
            return [*args, "--apply", "--preview-token", token]
        return [*args, "--apply"]

    def error(self, args):
        code, stdout, stderr = self.cli(args)
        self.assertEqual((code, stdout), (2, ""))
        self.assertNotIn(self.config.api_key, stderr)
        result = json.loads(stderr)
        self.assertEqual(set(result), {"error"})
        return result["error"]

    def methods(self):
        return [request.get_method() for request in self.opener.requests]

    def http_error(self, status, body=b'{"success":"False","message":"Server rejected the request"}'):
        error = urllib.error.HTTPError(self.config.base_url, status, "", {}, WireResponse(body))
        self.addCleanup(error.close)
        return error


class HardeningTests(WireTestCase):
    def test_large_text_file_is_rejected_before_api_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "large.txt"
            path.write_text("x" * 100_000, encoding="utf-8")
            error = self.error(["notes", "add", "1042", "--text-file", str(path), "--apply"])
        self.assertIn("exceeds 20000 characters", error)
        self.assertEqual(self.opener.requests, [])

    def test_update_preview_shows_current_subject_priority_and_missing_field(self):
        for priority in ("Medium", None):
            with self.subTest(priority=priority):
                if priority is None:
                    del self.ticket["ticket_priority"]
                self.opener.requests.clear()
                preview = self.success(UPDATE)["preview"]
                self.assertRegex(preview.pop("preview_token"), r"^[0-9a-f]{64}$")
                self.assertEqual(preview, {
                    "action": "update_ticket", "ticket_id": 1042, "client_id": "7",
                    "target": {"reference": "TKT-1042", "subject": "Printer offline"},
                    "changes": {"ticket_subject": "Printer repaired", "ticket_priority": "High"},
                    "current": {"ticket_subject": "Printer offline", "ticket_priority": priority},
                })
                self.assertEqual(self.methods(), ["GET"])

    def test_details_preview_shows_full_original_and_rendered_replacement(self):
        original = "<p>" + ("Printer offline. " * 1500) + "</p>"
        self.ticket["ticket_details"] = original
        preview = self.success(["tickets", "update", "1042", "--details", "<check>\nDone"])["preview"]
        self.assertEqual(preview["current"], {"ticket_details": original})
        self.assertEqual(preview["changes"], {"ticket_details": "<p>&lt;check&gt;<br>Done</p>"})
        self.assertEqual(self.methods(), ["GET"])

    def test_note_time_flag_reaches_preview_and_wire(self):
        args = [*NOTE, "--time", "2:15"]
        preview = self.success(args)["preview"]
        self.assertEqual(preview["time_worked"], "02:15:00")
        self.assertEqual(self.methods(), ["GET"])
        self.opener.requests.clear()
        self.assertEqual(self.success([*args, "--apply", "--preview-token", preview["preview_token"]])["added"]["time_worked"], "02:15:00")
        posted = [r for r in self.opener.requests if r.get_method() == "POST"]
        self.assertEqual(json.loads(posted[-1].data)["ticket_reply_time_worked"], "02:15:00")

    def test_note_preview_preserves_existing_keys_and_shows_target(self):
        preview = self.success(NOTE)["preview"]
        self.assertRegex(preview.pop("preview_token"), r"^[0-9a-f]{64}$")
        self.assertEqual(preview, {
            "action": "add_internal_note", "ticket_id": 1042, "client_id": "7",
            "note": "Checked", "status": "resolved", "status_id": 4, "status_name": "Resolved",
            "current_status": {"id": 2, "name": None},
            "target": {"reference": "TKT-1042", "subject": "Printer offline"},
        })
        self.assertEqual(self.methods(), ["GET"])

    def test_apply_preserves_update_and_note_payloads_and_results(self):
        cases = [
            (UPDATE, {"updated": {"ticket_id": 1042, "reference": "TKT-1042"}},
             {"ticket_subject": "Printer repaired", "ticket_priority": "High"}, ["GET", "POST"]),
            # A status change is read back once after the write.
            (NOTE, {"added": {"ticket_id": 1042, "note_id": 12, "status": "resolved", "status_id": 4,
                              "status_name": "Resolved", "ticket_status": {"id": 4, "name": "Resolved"}}},
             {"ticket_reply": "<p>Checked</p>", "ticket_reply_type": "Internal", "ticket_status": 4}, ["GET", "POST", "GET"]),
        ]
        self.ticket["ticket_status_name"] = "Open"
        for args, result, fields, methods in cases:
            with self.subTest(command=args[:2]):
                approved = self.approved_args(args)
                self.opener.requests.clear()
                self.assertEqual(self.success(approved), result)
                self.assertEqual(self.methods(), methods)
                posted = [r for r in self.opener.requests if r.get_method() == "POST"]
                self.assertEqual(json.loads(posted[-1].data), {
                    "ticket_id": 1042, "client_id": "7", "api_key": self.config.api_key, **fields,
                })

    def test_bound_writes_require_a_well_formed_token_before_any_requests(self):
        for command in (UPDATE, NOTE):
            for flags in (["--apply"], ["--apply", "--preview-token", "é" * 64],
                          ["--preview-token", "0" * 64]):
                with self.subTest(command=command[:2], flags=flags):
                    self.assertIn("--preview-token", self.error([*command, *flags]))
        self.assertEqual(self.methods(), [])

    def test_preview_rejects_changed_file_status_time_and_ticket_state(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "note.txt"
            path.write_text("Checked", encoding="utf-8")
            args = ["notes", "add", "1042", "--text-file", str(path)]
            approved = self.approved_args([*args, "--status", "on-hold", "--time", "1:30"])
            suffix = approved[-3:]
            for changed in ([*args, "--status", "resolved", "--time", "1:30", *suffix],
                            [*args, "--status", "on-hold", "--time", "1:45", *suffix]):
                self.opener.requests.clear()
                self.assertIn("differs from the approved preview", self.error(changed))
                self.assertEqual(self.methods(), ["GET"])

            path.write_text("Different text", encoding="utf-8")
            self.opener.requests.clear()
            self.assertIn("differs from the approved preview", self.error(approved))
            self.assertEqual(self.methods(), ["GET"])

            path.write_text("Checked", encoding="utf-8")
            self.ticket["ticket_status"] = "3"
            self.opener.requests.clear()
            self.assertIn("differs from the approved preview", self.error(approved))
            self.assertEqual(self.methods(), ["GET"])

    def test_update_preview_is_reusable_across_processes_but_bound_to_payload_and_instance(self):
        args = self.approved_args(UPDATE)
        self.opener.requests.clear()
        different_update = [*UPDATE[:-1], "Urgent", *args[-3:]]
        self.assertIn("differs from the approved preview", self.error(different_update))
        self.assertEqual(self.methods(), ["GET"])

        self.opener.requests.clear()
        other_instance = Config("https://other-itflow.example", self.config.api_key, self.config.clients)
        self.service = TicketService(ITFlowAPI(other_instance, self.opener), clients=other_instance.clients)
        self.assertIn("differs from the approved preview", self.error(args))
        self.assertEqual(self.methods(), ["GET"])

        self.opener.requests.clear()
        self.service = TicketService(ITFlowAPI(self.config, self.opener), clients=self.config.clients)
        self.assertIn("updated", self.success(args))
        self.assertEqual(self.methods(), ["GET", "POST"])

    def test_update_preview_rejects_concurrent_change_to_reviewed_ticket_fields(self):
        approved = self.approved_args(UPDATE)
        self.ticket["ticket_priority"] = "Low"
        self.opener.requests.clear()
        self.assertIn("differs from the approved preview", self.error(approved))
        self.assertEqual(self.methods(), ["GET"])

    def test_uncertain_writes_warn_after_exactly_one_post(self):
        self.rows = []
        cases = [
            (CREATE, self.http_error(500, b'{"success":"False","message":"failed fake-key-123"}')),
            (UPDATE, self.http_error(503)),
            (NOTE, self.http_error(502, TimeoutError("read failed"))),
            (NOTE, TimeoutError("read failed fake-key-123")),
            (UPDATE, http.client.IncompleteRead(b"partial")),
            (UPDATE, b"x" * 2_000_001),
            (UPDATE, b"<html>failure</html>"),
            (UPDATE, b"[" * 10_000),
            (UPDATE, b"[]"),
            (UPDATE, b'{"message":"No resource"}'),
            (UPDATE, b'{"success":true}'),
            (UPDATE, b'{"success":"Unknown"}'),
            (UPDATE, b'{"success":"True"}'),
            (UPDATE, b'{"success":"True","data":{}}'),
            (CREATE, wire_answer([])),
            (NOTE, wire_answer([{"insert_id": "bad"}])),
            (NOTE, wire_answer([{"insert_id": 2.5}])),
        ]
        for index, (args, response) in enumerate(cases):
            with self.subTest(case=index, command=args[:2]):
                approved = self.approved_args(args)
                self.opener.requests.clear()
                self.post_response = response
                self.assertTrue(self.error(approved).endswith(WRITE_WARNING))
                self.assertEqual(self.methods(), ["GET", "POST"])

    def test_connection_refused_warns_after_one_post(self):
        def fail_to_open(request):
            if request.get_method() == "POST":
                raise urllib.error.URLError(ConnectionRefusedError("offline"))
            return self.response_for(request)

        approved = self.approved_args(UPDATE)
        self.opener.requests.clear()
        self.opener.response = fail_to_open
        self.assertTrue(self.error(approved).endswith(WRITE_WARNING))
        self.assertEqual(self.methods(), ["GET", "POST"])

    def test_definite_write_failures_do_not_warn(self):
        approved = self.approved_args(UPDATE)
        for response in (self.http_error(400), self.http_error(400, TimeoutError("read failed")),
                         self.http_error(401), self.http_error(302),
                         b'{"success":"False","message":"No resource"}'):
            with self.subTest(response=response):
                self.opener.requests.clear()
                self.post_response = response
                self.assertNotIn(WRITE_WARNING, self.error(approved))
                self.assertEqual(self.methods(), ["GET", "POST"])
        self.opener.requests.clear()
        self.assertIn("--preview-token", self.error(["tickets", "update", "1042", "--apply"]))
        self.assertEqual(self.methods(), [])

    def test_read_failures_do_not_warn_or_send_post(self):
        commands = (LIST, [*CREATE, "--apply"], self.approved_args(UPDATE), self.approved_args(NOTE))
        for failure in (TimeoutError("read failed"), http.client.IncompleteRead(b"partial"),
                        self.http_error(503, TimeoutError("read failed"))):
            self.read_failure = failure
            for args in commands:
                with self.subTest(failure=failure, command=args[:2]):
                    self.opener.requests.clear()
                    self.assertNotIn(WRITE_WARNING, self.error(args))
                    self.assertEqual(self.methods(), ["GET", "GET"])

    def test_transient_reads_recover_after_one_retry(self):
        for failure in (urllib.error.URLError(TimeoutError("connect timed out")),
                        http.client.IncompleteRead(b"partial"), self.http_error(503)):
            with self.subTest(failure=failure):
                self.opener.requests.clear()
                self.sleep.reset_mock()

                def respond(request):
                    if len(self.opener.requests) == 1:
                        if isinstance(failure, urllib.error.URLError):
                            raise failure
                        return failure
                    return self.response_for(request)

                self.opener.response = respond
                result = self.success(LIST)
                self.assertEqual(result["tickets"][0]["ticket_id"], "1042")
                self.assertEqual(self.methods(), ["GET", "GET"])
                self.assertEqual(self.opener.requests[0].full_url, self.opener.requests[1].full_url)
                self.sleep.assert_called_once_with(READ_RETRY_DELAY)

    def test_permanent_read_errors_are_not_retried(self):
        for status in (302, 400, 401, 403, 429):
            with self.subTest(status=status):
                self.opener.requests.clear()
                self.read_failure = self.http_error(status)
                self.assertNotIn(WRITE_WARNING, self.error(LIST))
                self.assertEqual(self.methods(), ["GET"])
        self.sleep.assert_not_called()

    def test_invalid_ticket_rows_block_create_without_post(self):
        cases = (
            (wire_answer([None]), "invalid row"),
            (wire_answer([{**self.ticket, "ticket_id": True}]), "invalid ticket_id"),
            (wire_answer([{**self.ticket, "ticket_status": 4.2}]), "invalid ticket_status"),
            (wire_answer([{**self.ticket, "ticket_subject": None}]), "invalid ticket_subject"),
            (wire_answer([{**self.ticket, "ticket_client_id": "8"}]), "outside the requested client"),
            (json.dumps({"success": "True", "count": 2, "data": [self.ticket]}).encode(), "invalid row count"),
            (b'{"message":"No resource (for this client and company) with the specified parameter(s)."}',
             "invalid success flag"),
        )
        for response, message in cases:
            with self.subTest(message=message):
                self.opener.requests.clear()
                self.opener.response = response
                self.assertIn(message, self.error([*CREATE, "--apply"]))
                self.assertEqual(self.methods(), ["GET"])
        self.sleep.assert_not_called()

    def test_wrong_ticket_id_blocks_update(self):
        approved = self.approved_args(UPDATE)
        self.opener.requests.clear()
        self.opener.response = wire_answer([{**self.ticket, "ticket_id": "1043"}])
        self.assertIn("unexpected ticket_id", self.error(approved))
        self.assertEqual(self.methods(), ["GET"])

    def test_invalid_note_row_returns_json_error(self):
        base = self.response_for
        self.opener.response = lambda request: (
            wire_answer([{"ticket_reply_id": 12}])
            if "/ticket_replies/read.php" in request.full_url else base(request)
        )
        self.assertIn("invalid ticket_reply_type", self.error(["notes", "list", "1042"]))
        self.assertEqual(self.methods(), ["GET", "GET"])

    def test_list_accuracy_at_page_and_limit_boundaries(self):
        for limit, total in ((50, 0), (50, 49), (50, 50), (50, 51), (100, 100), (100, 101), (1000, 1001)):
            with self.subTest(limit=limit, total=total):
                self.opener.requests.clear()
                self.rows = [ticket(i, f"Example issue {i}") for i in range(1, total + 1)]
                args = LIST if limit == 50 else [*LIST, "--limit", str(limit)]
                result = self.success(args)
                self.assertEqual(set(result), {"client", "tickets", "limit", "has_more"})
                self.assertEqual(result["client"], {"client_id": 7, "client_name": "Example Dental"})
                self.assertEqual(result["limit"], limit)
                self.assertIs(result["has_more"], total > limit)
                self.assertEqual([int(row["ticket_id"]) for row in result["tickets"]],
                                 list(range(1, min(total, limit) + 1)))
                queries = [parse_qs(urlsplit(request.full_url).query) for request in self.opener.requests]
                offsets = list(range(0, min(total, limit) + 1, 100))
                self.assertEqual([int(query["offset"][0]) for query in queries], offsets)
                self.assertEqual([int(query["limit"][0]) for query in queries],
                                 [min(100, limit + 1 - offset) for offset in offsets])

    def test_list_extra_page_failure_discards_partial_output(self):
        def fail_extra_page(request):
            if parse_qs(urlsplit(request.full_url).query)["offset"] == ["100"]:
                raise self.http_error(503)
            return self.response_for(request)

        self.opener.response = fail_extra_page
        self.rows = [ticket(i, f"Example issue {i}") for i in range(1, 101)]
        self.assertNotIn(WRITE_WARNING, self.error([*LIST, "--limit", "100"]))
        self.assertEqual(self.methods(), ["GET", "GET", "GET"])

    def test_duplicate_check_blocks_match_beyond_first_page(self):
        self.rows = [ticket(i, f"Example issue {i}") for i in range(1, 101)] + [self.ticket]
        code, stdout, stderr = self.cli([*CREATE, "--apply"])
        self.assertEqual((code, stderr), (3, ""))
        result = json.loads(stdout)
        self.assertEqual(result["blocked"], "possible_duplicate")
        self.assertEqual([row["reference"] for row in result["matches"]], ["TKT-1042"])
        self.assertEqual(self.methods(), ["GET", "GET"])

    def test_duplicate_override_skips_ticket_reads_in_preview_and_apply(self):
        self.read_failure = TimeoutError("Unexpected ticket lookup")
        args = [*CREATE, "--allow-duplicate"]
        self.assertIn("preview", self.success(args))
        self.assertEqual(self.methods(), [])
        self.assertEqual(self.success([*args, "--apply"])["created"]["ticket_id"], 12)
        self.assertEqual(self.methods(), ["POST"])

    def test_empty_reads_use_itflow_no_resource_shortcut(self):
        self.rows = []
        self.assertEqual(self.api.request("GET", "tickets/read.php", params={"client_id": 7}), {"data": []})
        self.assertEqual(self.success(LIST)["tickets"], [])
        self.assertEqual(self.success(["notes", "list", "1042"]), {"notes": []})


class ITFlow2612Tests(WireTestCase):
    """Behavior added for ITFlow 26.12 response shapes and agent-friendly listing."""

    def test_count_only_update_acknowledgement_is_success(self):
        approved = self.approved_args(UPDATE)
        for body in (b'{"success":"True","count":1}', b'{"success":"True","count":"1"}'):
            with self.subTest(body=body):
                self.opener.requests.clear()
                self.post_response = body
                result = self.success(approved)
                self.assertEqual(result, {"updated": {"ticket_id": 1042, "reference": "TKT-1042"}})
                self.assertEqual(self.methods(), ["GET", "POST"])

    def test_count_only_acknowledgement_stays_uncertain_when_not_positive_or_not_update(self):
        cases = [
            (UPDATE, b'{"success":"True","count":0}'),
            (UPDATE, b'{"success":"True","count":"0"}'),
            (UPDATE, b'{"success":"True","count":true}'),
            (UPDATE, b'{"success":"True","count":-1}'),
            (UPDATE, b'{"success":"True","count":"1","data":{}}'),
            (UPDATE, wire_answer([])),
            (UPDATE, wire_answer([None])),
            (UPDATE, wire_answer([{"insert_id": 12}])),
            (CREATE, b'{"success":"True","count":1}'),
            (NOTE, b'{"success":"True","count":1}'),
        ]
        self.rows = []
        for args, body in cases:
            with self.subTest(command=args[:2], body=body):
                approved = self.approved_args(args)
                self.opener.requests.clear()
                self.post_response = body
                self.assertTrue(self.error(approved).endswith(WRITE_WARNING))
                self.assertEqual(self.methods(), ["GET", "POST"])

    def test_open_newest_listing_filters_resolved_closed_and_sorts(self):
        self.rows = [ticket(1, "a", "5"), ticket(2, "b", "2"), ticket(3, "c", "4"),
                     ticket(4, "d", "9"), ticket(5, "e", "1"), ticket(6, "f", "3")]
        result = self.success([*LIST, "--open", "--newest"])
        self.assertEqual([t["ticket_id"] for t in result["tickets"]], ["6", "5", "4", "2"])
        self.assertEqual((result["has_more"], result["open_only"], result["newest_first"]), (False, True, True))
        result = self.success([*LIST, "--open", "--newest", "--limit", "2"])
        self.assertEqual([t["ticket_id"] for t in result["tickets"]], ["6", "5"])
        self.assertIs(result["has_more"], True)
        result = self.success([*LIST, "--newest", "--limit", "3"])
        self.assertEqual([t["ticket_id"] for t in result["tickets"]], ["6", "5", "4"])
        self.assertIs(result["has_more"], True)

    def test_open_listing_scans_past_first_page(self):
        self.rows = [ticket(i, f"Old {i}", "5") for i in range(1, 151)] + [ticket(151, "Live", "2")]
        result = self.success([*LIST, "--open"])
        self.assertEqual([t["ticket_id"] for t in result["tickets"]], ["151"])
        self.assertEqual(self.methods(), ["GET", "GET"])

    def test_open_listing_stops_after_one_extra_open_ticket(self):
        self.rows = [ticket(i, "Closed", "5") for i in range(1, 101)]
        self.rows.extend(ticket(i, "Open") for i in range(101, 301))
        result = self.success([*LIST, "--open", "--limit", "50"])
        self.assertEqual([int(t["ticket_id"]) for t in result["tickets"]], list(range(101, 151)))
        self.assertIs(result["has_more"], True)
        self.assertEqual(self.methods(), ["GET", "GET"])

        self.opener.requests.clear()
        self.rows = self.rows[:150] + [ticket(i, "Resolved", "4") for i in range(151, 220)]
        result = self.success([*LIST, "--open", "--limit", "50"])
        self.assertIs(result["has_more"], False)
        self.assertEqual(self.methods(), ["GET", "GET", "GET"])

    def test_default_listing_unchanged(self):
        self.rows = [ticket(1, "a", "5"), ticket(2, "b", "2")]
        result = self.success(LIST)
        self.assertEqual(set(result), {"client", "tickets", "limit", "has_more"})
        self.assertEqual([t["ticket_id"] for t in result["tickets"]], ["1", "2"])

    def test_brief_show_strips_html_and_truncates(self):
        self.ticket = {**self.ticket, "ticket_details": "<p>Printer &amp; scanner</p><br><p>" + "x" * 600 + "</p>"}
        details = self.success(["tickets", "show", "1042", "--brief"])["ticket"]["ticket_details"]
        self.assertTrue(details.startswith("Printer & scanner\nxxx"))
        self.assertNotIn("<", details)
        self.assertEqual(len(details), 501)
        self.assertTrue(details.endswith("…"))
        full = self.success(["tickets", "show", "1042"])["ticket"]["ticket_details"]
        self.assertTrue(full.startswith("<p>Printer &amp; scanner</p>"))

    def test_plain_text_handles_non_strings_and_short_text(self):
        self.assertIsNone(plain_text(None))
        self.assertEqual(plain_text("<p>Done</p>"), "Done")
        self.assertEqual(plain_text("a<br/>b<BR>c"), "a\nb\nc")


class VaultFlowTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI()
        self.service = TicketService(self.api, clients={"Example Co": 7})

    def test_config_requires_real_key_and_https(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            path.write_text('[itflow]\nbase_url="https://itflow.example.com"\napi_key="YOUR_ITFLOW_API_KEY"\n')
            with self.assertRaises(VaultFlowError):
                Config.load(path)
            path.write_text('[itflow]\nbase_url="http://itflow.example.com"\napi_key="test-key"\n')
            with self.assertRaises(VaultFlowError):
                Config.load(path)
            path.write_text('[itflow]\nbase_url="https://itflow.example.com"\napi_key="test-key"\n')
            self.assertEqual(Config.load(path).api_key, "test-key")
            path.write_text('[itflow]\nbase_url="https://itflow.example.com"\napi_key="test-key"\n[clients]\n"Example Co"=7\n')
            self.assertEqual(Config.load(path).clients, {"Example Co": 7})

    def test_wire_allowlist_and_key_header(self):
        opener = FakeOpener()
        api = ITFlowAPI(Config("https://itflow.example.com", "test-key"), opener)
        api.request("POST", "tickets/create.php", payload={"client_id": 7, "ticket_subject": "Test"})
        request = opener.requests[0]
        self.assertEqual(request.full_url, "https://itflow.example.com/api/v1/tickets/create.php")
        self.assertEqual(request.get_header("X-api-key"), "test-key")
        self.assertEqual(request.get_header("User-agent"), "Vault-Flow/0.1")
        self.assertNotIn("test-key", request.full_url)
        self.assertEqual(json.loads(request.data)["api_key"], "test-key")
        self.assertEqual(json.loads(request.data)["ticket_subject"], "Test")
        with self.assertRaises(VaultFlowError):
            api.request("POST", "invoices/create.php", payload={"client_id": 7})
        with self.assertRaises(VaultFlowError):
            api.request("POST", "tickets/create.php", payload={"client_id": 7, "ticket_billable": 1})
        with self.assertRaises(VaultFlowError):
            api.request("POST", "ticket_replies/create.php", payload={"ticket_reply_time_worked": "01:00:00"})
        for worked in ("1:00", "01:00:30", "00:00:00", 60):
            with self.assertRaises(VaultFlowError):
                api.request("POST", "ticket_replies/create.php", payload={
                    "ticket_id": 11, "ticket_reply": "Hi", "ticket_reply_type": "Internal", "ticket_reply_time_worked": worked})
        with self.assertRaises(VaultFlowError):
            api.request("POST", "ticket_replies/create.php", payload={
                "ticket_id": 11, "ticket_reply": "Hi", "ticket_reply_type": "Internal", "ticket_reply_billable": 1})
        with self.assertRaises(VaultFlowError):
            api.request("POST", "ticket_replies/create.php", payload={"ticket_id": 11, "ticket_reply": "Hi", "ticket_reply_type": "Public"})
        with self.assertRaises(VaultFlowError):
            api.request("GET", "ticket_replies/read.php", params={"ticket_id": 11, "type": "Public"})
        with self.assertRaises(VaultFlowError):
            api.request("GET", "credentials/read.php", params={"client_id": 7})
        with self.assertRaises(VaultFlowError):
            api.request("GET", "clients/read.php", params={"client_id": 7})
        with self.assertRaises(VaultFlowError):
            api.request("GET", "tasks/read.php", params={"ticket_id": 11})
        self.assertEqual(len(opener.requests), 1)
        opener.response = wire_answer([ticket(11, "Test")])
        api.request("GET", "tickets/read.php", params={"ticket_id": 11})
        self.assertEqual(opener.requests[1].get_method(), "GET")
        self.assertEqual(json.loads(opener.requests[1].data), {"api_key": "test-key"})

    def test_client_lookup_is_local_only(self):
        self.assertEqual(self.service.client(client_name="example co"), {"client_id": 7, "client_name": "Example Co"})
        self.assertEqual(self.service.client(client_id=7), {"client_id": 7, "client_name": "Example Co"})
        self.assertEqual(self.api.calls, [])

    def test_ticket_reads_drop_billing_and_guest_link(self):
        result = self.service.ticket(11)
        self.assertEqual(result["reference"], "TCK-11")
        self.assertNotIn("ticket_billable", result)
        self.assertNotIn("ticket_invoice_id", result)
        self.assertNotIn("ticket_url_key", result)

    def test_api_error_redacts_key_and_empty_list_is_safe(self):
        opener = FakeOpener(b'{"success":"False","message":"bad test-key"}')
        api = ITFlowAPI(Config("https://itflow.example.com", "test-key"), opener)
        with self.assertRaises(VaultFlowError) as caught:
            api.request("GET", "tickets/read.php", params={"ticket_id": 1})
        self.assertNotIn("test-key", str(caught.exception))
        self.assertIn("[redacted]", str(caught.exception))
        opener.response = b'{"success":"False","message":"No resource (for this client and company) with the specified parameter(s)."}'
        self.assertEqual(api.request("GET", "tickets/read.php", params={"client_id": 7})["data"], [])

    def test_duplicate_check_pages_and_blocks_nonclosed_match(self):
        self.api.ticket_rows = [ticket(i, f"Other {i}") for i in range(1, 101)] + [ticket(101, "Printer offline")]
        result = self.service.create_ticket(7, "PRINTER OFFLINE", "It is down", apply=True)
        self.assertEqual(result["blocked"], "possible_duplicate")
        self.assertEqual(result["matches"][0]["ticket_id"], "101")
        self.assertEqual(len([call for call in self.api.calls if call[0] == "POST"]), 0)
        self.assertEqual([call[2]["offset"] for call in self.api.calls if call[1] == "tickets/read.php"], [0, 100])

    def test_create_only_allowed_fields_and_no_guest_link(self):
        result = self.service.create_ticket(7, "New issue", "<script>bad</script>\n\nNext", apply=True)
        sent = self.api.calls[-1][3]
        self.assertEqual(set(sent), {"client_id", "ticket_subject", "ticket_details", "ticket_priority"})
        self.assertIn("&lt;script&gt;", sent["ticket_details"])
        self.assertNotIn("ticket_notify", sent)
        self.assertNotIn("ticket_billable", sent)
        self.assertEqual(result, {"created": {"ticket_id": 88, "reference": "TCK-88"}})

    def test_internal_note_can_resolve_without_email_or_time(self):
        args = (11, "Checked and fixed")
        preview = self.service.add_note(*args, status="resolved")["preview"]
        result = self.service.add_note(*args, status="resolved", apply=True, preview_token=preview["preview_token"])
        sent = [call for call in self.api.calls if call[0] == "POST"][-1][3]
        self.assertEqual(sent["ticket_reply_type"], "Internal")
        self.assertEqual(sent["ticket_status"], 4)
        self.assertNotIn("ticket_reply_time_worked", sent)
        self.assertEqual(result["added"]["note_id"], 88)
        notes = self.service.notes(11)
        self.assertEqual(notes[0]["ticket_reply_id"], "4")
        self.assertEqual(notes[0]["ticket_reply_time_worked"], "01:00:00")

    def test_internal_note_records_time_worked(self):
        preview = self.service.add_note(11, "Checked", time="1:30")
        self.assertEqual(preview["preview"]["time_worked"], "01:30:00")
        self.assertFalse(any(call[0] == "POST" for call in self.api.calls))
        token = self.service.add_note(11, "Checked", time="0:45")["preview"]["preview_token"]
        result = self.service.add_note(11, "Checked", time="0:45", apply=True, preview_token=token)
        sent = self.api.calls[-1][3]
        self.assertEqual(sent["ticket_reply_time_worked"], "00:45:00")
        self.assertEqual(sent["ticket_reply_type"], "Internal")
        self.assertNotIn("ticket_billable", sent)
        self.assertEqual(result["added"]["time_worked"], "00:45:00")

    def test_bad_time_worked_is_rejected_before_any_write(self):
        for value in ("90", "1.5", "1:60", "0:00", "24:01", "100:00", "1:30:15", "-1:00", ""):
            with self.subTest(value=value):
                with self.assertRaises(VaultFlowError):
                    self.service.add_note(11, "Checked", time=value, apply=True, preview_token="0" * 64)
        self.assertFalse(any(call[0] == "POST" for call in self.api.calls))
        self.assertEqual(self.service.add_note(11, "Checked", time="24:00")["preview"]["time_worked"], "24:00:00")

    def test_brief_notes_list(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["notes", "list", "11", "--brief"], service=self.service)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())["notes"][0]["ticket_reply"], "Done")

    def test_cli_previews_then_applies(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["tickets", "create", "--client", "Example Co", "--subject", "New issue", "--details", "Needs help"], service=self.service)
        self.assertEqual(code, 0)
        self.assertIn("preview", json.loads(output.getvalue()))
        self.assertFalse(any(call[0] == "POST" for call in self.api.calls))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["tickets", "create", "--client", "Example Co", "--subject", "New issue", "--details", "Needs help", "--apply"], service=self.service)
        self.assertEqual(code, 0)
        self.assertIn("created", json.loads(output.getvalue()))

    def test_malformed_create_acknowledgement_does_not_suggest_retry(self):
        for data in ([], [{}], [{"insert_id": "bad"}], [None]):
            with self.subTest(data=data):
                self.api.post_response = {"success": "True", "data": data}
                with self.assertRaises(VaultFlowError) as caught:
                    self.service.create_ticket(7, "New issue", "Needs help", apply=True)
                self.assertIn("may have succeeded", str(caught.exception))
                self.assertIn("Check ITFlow before retrying", str(caught.exception))

    def test_malformed_note_acknowledgement_is_safe_cli_error(self):
        self.api.post_response = {"success": "True", "data": []}
        output = io.StringIO()
        with contextlib.redirect_stderr(output):
            token = self.service.add_note(11, "Checked")["preview"]["preview_token"]
            code = main(["notes", "add", "11", "--text", "Checked", "--apply", "--preview-token", token],
                        service=self.service)
        self.assertEqual(code, 2)
        self.assertIn("may have succeeded", json.loads(output.getvalue())["error"])
        self.assertEqual(len([call for call in self.api.calls if call[0] == "POST"]), 1)

    def test_wire_rejects_malformed_successful_post_with_check_before_retry(self):
        for answer in ({"success": "True"}, {"success": "True", "data": None}, {"success": "True", "data": {}}):
            with self.subTest(answer=answer):
                opener = FakeOpener(json.dumps(answer).encode())
                api = ITFlowAPI(Config("https://itflow.example.com", "test-key"), opener)
                with self.assertRaises(VaultFlowError) as caught:
                    api.request("POST", "tickets/create.php", payload={"client_id": 7, "ticket_subject": "Test"})
                self.assertIn("may have succeeded", str(caught.exception))
                self.assertIn("Check ITFlow before retrying", str(caught.exception))
                self.assertEqual(len(opener.requests), 1)


if __name__ == "__main__":
    unittest.main()


def client_row(client_id, name, archived=None):
    return {
        "client_id": str(client_id), "client_name": name, "client_archived_at": archived,
        "client_tax_id_number": "12-3456789", "client_notes": "gate code 1234", "tags": [],
    }


class ClientLookupTests(WireTestCase):
    def setUp(self):
        super().setUp()
        self.client_rows = [
            client_row(45, "Northwind Lending"),
            client_row(31, "Example Dental Group"),
            client_row(32, "Example Dental Lab"),
            client_row(40, "Old Bakery", archived="2025-01-01 00:00:00"),
        ]
        self.client_failure = None
        base = self.response_for

        def respond(request):
            parsed = urlsplit(request.full_url)
            if not parsed.path.endswith("/clients/read.php"):
                return base(request)
            if self.client_failure is not None:
                raise self.client_failure
            query = parse_qs(parsed.query)
            self.assertNotIn("client_id", query)
            offset, limit = int(query["offset"][0]), int(query["limit"][0])
            rows = self.client_rows[offset:offset + limit]
            return wire_answer(rows) if rows else EMPTY_WIRE_ANSWER

        self.opener.response = respond

    def test_find_by_partial_name_returns_id_and_name_only(self):
        result = self.success(["clients", "find", "northwind"])
        self.assertEqual(result, {"client": {"client_id": 45, "client_name": "Northwind Lending"}})
        self.assertEqual(self.methods(), ["GET"])

    def test_ticket_commands_accept_itflow_name(self):
        result = self.success(["tickets", "list", "--client", "Northwind Lending"])
        self.assertEqual(result["client"], {"client_id": 45, "client_name": "Northwind Lending"})
        ticket_query = parse_qs(urlsplit(self.opener.requests[-1].full_url).query)
        self.assertEqual(ticket_query["client_id"], ["45"])

    def test_local_alias_wins_without_api_call(self):
        self.assertEqual(self.service.client(client_name="example dental"), {"client_id": 7, "client_name": "Example Dental"})
        self.assertEqual(self.opener.requests, [])

    def test_ambiguous_name_lists_candidates_and_never_guesses(self):
        message = self.error(["clients", "find", "Example Dent"])
        self.assertIn("Example Dental Group (31)", message)
        self.assertIn("Example Dental Lab (32)", message)

    def test_exact_name_beats_partial_matches(self):
        self.client_rows.append(client_row(33, "Example Dental Group West"))
        self.assertEqual(self.service.client(client_name="example dental group")["client_id"], 31)

    def test_archived_and_missing_clients_are_errors(self):
        self.assertIn("archived", self.error(["clients", "find", "bakery"]))
        self.assertIn("No client", self.error(["clients", "find", "nobody here"]))

    def test_list_drops_tax_and_notes_and_hides_archived(self):
        clients = self.success(["clients", "list"])["clients"]
        self.assertEqual([c["client_id"] for c in clients], [31, 32, 45])
        self.assertEqual(set(clients[0]), {"client_id", "client_name", "archived"})
        self.assertNotIn("12-3456789", json.dumps(clients))
        self.assertEqual(len(self.success(["clients", "list", "--archived"])["clients"]), 4)

    def test_directory_pages_past_100(self):
        self.client_rows = [client_row(i, f"Client {i}") for i in range(1, 151)]
        self.assertEqual(self.service.client(client_name="Client 150")["client_id"], 150)
        self.assertEqual(len(self.opener.requests), 2)

    def test_known_client_id_skips_directory_even_without_local_alias(self):
        result = self.success(["tickets", "list", "--client-id", "45"])
        self.assertEqual(result["client"], {"client_id": 45, "client_name": None})
        self.assertEqual(self.methods(), ["GET"])
        self.assertIn("/tickets/read.php", self.opener.requests[0].full_url)
        self.assertEqual(self.service.client(client_id=7), {"client_id": 7, "client_name": "Example Dental"})
        self.assertEqual(self.service.client(client_id=0), {"client_id": 0, "client_name": "Internal"})
        self.assertEqual(self.methods(), ["GET"])

    def test_denied_name_lookup_explains_role_fix(self):
        self.client_failure = self.http_error(403, b"{}")
        self.assertIn("Clients = Read", self.error(["clients", "find", "north"]))

    def test_client_read_allowlist(self):
        with self.assertRaises(VaultFlowError):
            self.api.request("GET", "clients/read.php", params={"client_id": 45})
        with self.assertRaises(VaultFlowError):
            self.api.request("GET", "clients/read.php", params={})
        for field in ("client_rate", "client_net_terms", "client_tax_id_number", "client_notes", "client_currency_code", "client_id"):
            with self.subTest(field=field), self.assertRaises(VaultFlowError):
                self.api.request("POST", "clients/create.php", payload={"client_name": "X", field: "1"})
        for endpoint in ("clients/update.php", "clients/archive.php", "clients/delete.php"):
            with self.subTest(endpoint=endpoint), self.assertRaises(VaultFlowError):
                self.api.request("POST", endpoint, payload={"client_name": "X"})
        self.assertEqual(self.opener.requests, [])

    def created_payloads(self):
        return [json.loads(r.data) for r in self.opener.requests
                if r.get_method() == "POST" and r.full_url.endswith("/clients/create.php")]

    def test_invalid_client_row_blocks_create(self):
        self.client_rows = [client_row(45, "Northwind Lending"), client_row("invalid", "Potential duplicate")]
        error = self.error(["clients", "create", "--name", "Potential duplicate", "--apply"])
        self.assertIn("invalid client_id", error)
        self.assertEqual(self.methods(), ["GET"])

    def test_create_previews_without_writing_and_flags_similar_names(self):
        result = self.success(["clients", "create", "--name", "Northwind Credit", "--type", "Mortgage", "--lead"])
        self.assertEqual(result["preview"]["fields"], {"client_name": "Northwind Credit", "client_lead": 1, "client_type": "Mortgage"})
        self.assertEqual(result["preview"]["similar_clients"], [])
        self.assertEqual(self.methods(), ["GET"])
        similar = self.success(["clients", "create", "--name", "Example Dental"])["preview"]["similar_clients"]
        self.assertEqual([c["client_id"] for c in similar], [31, 32])

    def test_create_blocks_exact_name_including_archived(self):
        for name in ("northwind lending", "OLD BAKERY"):
            code, stdout, _ = self.cli(["clients", "create", "--name", name, "--apply"])
            self.assertEqual(code, 3)
            self.assertEqual(json.loads(stdout)["blocked"], "possible_duplicate")
        self.assertEqual(self.created_payloads(), [])

    def test_create_applies_allowed_fields_and_confirms_visibility(self):
        self.post_response = wire_answer([{"insert_id": 50}])
        original = self.opener.response

        def respond(request):
            if request.get_method() == "POST":
                self.client_rows.append(client_row(50, "New Co"))
            return original(request)

        self.opener.response = respond
        result = self.success(["clients", "create", "--name", "New Co", "--website", "https://new.example", "--referral", "Ryan", "--abbreviation", "NEWCO", "--apply"])
        self.assertEqual(result, {"created": {"client_id": 50, "client_name": "New Co"}})
        payload = self.created_payloads()[0]
        payload.pop("api_key")
        self.assertEqual(payload, {"client_name": "New Co", "client_lead": 0, "client_website": "https://new.example",
                                   "client_referral": "Ryan", "client_abbreviation": "NEWCO"})

    def test_create_warns_when_new_client_is_not_visible(self):
        self.post_response = wire_answer([{"insert_id": 51}])
        result = self.success(["clients", "create", "--name", "Hidden Co", "--apply"])
        self.assertEqual(result["created"]["client_id"], 51)
        self.assertIn("client access", result["warning"])

    def test_create_denied_explains_access_list(self):
        self.post_response = self.http_error(403, b"{}")
        message = self.error(["clients", "create", "--name", "Blocked Co", "--apply"])
        self.assertIn("Only", message)
        self.assertNotIn(WRITE_WARNING, message)

    def test_create_rejects_long_abbreviation_and_blank_name(self):
        self.assertIn("abbreviation", self.error(["clients", "create", "--name", "X Co", "--abbreviation", "TOOLONG"]))
        self.assertIn("client name", self.error(["clients", "create", "--name", "  "]))


def contact_row(contact_id, name, email, client_id=7, archived=None, title="Office Manager"):
    return {
        "contact_id": str(contact_id), "contact_name": name, "contact_email": email, "contact_title": title,
        "contact_client_id": str(client_id), "contact_archived_at": archived, "contact_phone": "5551234567",
        "contact_notes": "alarm code 4321", "contact_pin": "9876", "contact_password_hash": "$2y$hash", "tags": [],
    }


class ContactAndPeopleTests(WireTestCase):
    def setUp(self):
        super().setUp()
        self.contact_rows = [
            contact_row(21, "Pat Rivera", "pat@dental.example"),
            contact_row(22, "Sam Rivera", "sam@dental.example"),
            contact_row(23, "Lee Old", "lee@dental.example", archived="2025-01-01 00:00:00"),
            contact_row(99, "Other Client", "other@else.example", client_id=8),
        ]
        self.ticket["ticket_people"] = [21]
        base = self.response_for

        def respond(request):
            parsed = urlsplit(request.full_url)
            if request.get_method() == "GET" and parsed.path.endswith("/contacts/read.php"):
                query = parse_qs(parsed.query)
                self.assertEqual(query["client_id"], ["7"])
                if "contact_id" in query:
                    rows = [row for row in self.contact_rows if row["contact_id"] == query["contact_id"][0]]
                else:
                    offset, limit = int(query["offset"][0]), int(query["limit"][0])
                    rows = self.contact_rows[offset:offset + limit]
                return wire_answer(rows) if rows else EMPTY_WIRE_ANSWER
            return base(request)

        self.opener.response = respond

    def posted(self, endpoint):
        payloads = [json.loads(r.data) for r in self.opener.requests
                    if r.get_method() == "POST" and r.full_url.endswith("/" + endpoint)]
        for payload in payloads:
            payload.pop("api_key")
        return payloads

    def test_list_keeps_identity_only_and_hides_archived_and_other_clients(self):
        contacts = self.success(["contacts", "list", "--client", "Example Dental"])["contacts"]
        self.assertEqual([c["contact_id"] for c in contacts], [21, 22])
        self.assertEqual(set(contacts[0]), {"contact_id", "contact_name", "contact_title", "contact_email", "client_id", "archived"})
        dumped = json.dumps(contacts)
        for secret in ("4321", "9876", "$2y$hash", "5551234567"):
            self.assertNotIn(secret, dumped)
        archived = self.success(["contacts", "list", "--client-id", "7", "--archived"])["contacts"]
        self.assertEqual([c["contact_id"] for c in archived], [23, 21, 22])

    def test_contact_scan_budget_counts_filtered_rows_and_allows_exact_boundary(self):
        wrong_client = contact_row(99, "Other Client", "other@else.example", client_id=8)
        self.contact_rows = [wrong_client] * 300
        with self.assertRaisesRegex(VaultFlowError, "Contact list exceeds safe paging limit"):
            self.service.contacts(7, max_records=100)
        self.assertEqual(self.methods(), ["GET", "GET"])

        self.opener.requests.clear()
        self.contact_rows = [wrong_client] * 100
        self.assertEqual(self.service.contacts(7, max_records=100), [])
        self.assertEqual(self.methods(), ["GET", "GET"])

    def test_find_by_email_name_and_id(self):
        for query in ("PAT@dental.example", "pat", "Pat Rivera", "21"):
            with self.subTest(query=query):
                self.assertEqual(self.success(["contacts", "find", "--client-id", "7", query])["contact"]["contact_id"], 21)

    def test_contact_id_lookup_uses_one_targeted_read_and_checks_client(self):
        self.contact_rows.extend(
            contact_row(i, "Example Person", f"person{i}@dental.example") for i in range(100, 300)
        )
        args = ["contacts", "find", "--client-id", "7"]
        self.assertEqual(self.success([*args, "299"])["contact"]["contact_id"], 299)
        self.assertEqual(self.methods(), ["GET"])
        query = parse_qs(urlsplit(self.opener.requests[0].full_url).query)
        self.assertEqual(query, {"contact_id": ["299"], "client_id": ["7"]})
        self.assertIn("No contact", self.error([*args, "99"]))
        self.assertIn("archived", self.error([*args, "23"]))

    def test_find_ambiguous_archived_and_missing_are_errors(self):
        self.assertIn("Pat Rivera <pat@dental.example> (21)", self.error(["contacts", "find", "--client-id", "7", "rivera"]))
        self.assertIn("archived", self.error(["contacts", "find", "--client-id", "7", "lee"]))
        self.assertIn("No contact", self.error(["contacts", "find", "--client-id", "7", "nobody"]))
        self.assertIn("No contact", self.error(["contacts", "find", "--client-id", "7", "other@else.example"]))
        self.assertIn("no contacts", self.error(["contacts", "list", "--client-id", "0"]))

    def test_contact_allowlist(self):
        with self.assertRaises(VaultFlowError):
            self.api.request("GET", "contacts/read.php", params={"limit": 100})
        with self.assertRaises(VaultFlowError):
            self.api.request("GET", "contacts/read.php", params={"client_id": 7, "contact_email": "pat@dental.example"})
        base = {"client_id": 7, "contact_name": "X", "contact_email": "x@dental.example"}
        for field in ("contact_notes", "contact_primary", "contact_billing", "contact_technical", "contact_important", "contact_location_ids", "contact_pin"):
            with self.subTest(field=field), self.assertRaises(VaultFlowError):
                self.api.request("POST", "contacts/create.php", payload={**base, field: "1"})
        for endpoint in ("contacts/update.php", "contacts/archive.php", "contacts/delete.php"):
            with self.subTest(endpoint=endpoint), self.assertRaises(VaultFlowError):
                self.api.request("POST", endpoint, payload=base)
        with self.assertRaises(VaultFlowError):
            self.api.request("POST", "contacts/create.php", payload={**base, "client_id": 0})
        for people in ([0], ["21"], [21, 21], "21"):
            with self.subTest(people=people), self.assertRaises(VaultFlowError):
                self.api.request("POST", "tickets/update.php", payload={"ticket_id": 1, "client_id": 7, "ticket_people": people})
        self.assertEqual(self.opener.requests, [])

    def test_create_contact_previews_then_applies_allowed_fields(self):
        args = ["contacts", "create", "--client-id", "7", "--name", "Jo Rivera", "--email", "jo@dental.example", "--title", "Assistant"]
        preview = self.success(args)["preview"]
        self.assertEqual(preview["fields"], {"client_id": 7, "contact_name": "Jo Rivera", "contact_email": "jo@dental.example", "contact_title": "Assistant"})
        self.assertEqual([c["contact_id"] for c in preview["similar_contacts"]], [])
        self.assertEqual(self.posted("contacts/create.php"), [])
        self.post_response = wire_answer([{"insert_id": 30}])
        original = self.opener.response

        def respond(request):
            if request.get_method() == "POST":
                self.contact_rows.append(contact_row(30, "Jo Rivera", "jo@dental.example"))
            return original(request)

        self.opener.response = respond
        result = self.success(args + ["--phone", "(555) 123-4567", "--apply"])
        self.assertEqual(result["created"], {"contact_id": 30, "contact_name": "Jo Rivera", "client_id": 7})
        self.assertNotIn("warning", result)
        query = parse_qs(urlsplit(self.opener.requests[-1].full_url).query)
        self.assertEqual(query, {"contact_id": ["30"], "client_id": ["7"]})
        self.assertEqual(self.posted("contacts/create.php"), [{**preview["fields"], "contact_phone": "(555) 123-4567"}])

    def test_create_contact_blocks_duplicates_and_bad_input(self):
        code, stdout, _ = self.cli(["contacts", "create", "--client-id", "7", "--name", "Someone", "--email", "LEE@dental.example", "--apply", "--allow-duplicate"])
        self.assertEqual((code, json.loads(stdout)["blocked"]), (3, "duplicate_email"))
        code, stdout, _ = self.cli(["contacts", "create", "--client-id", "7", "--name", "pat rivera", "--email", "pat2@dental.example", "--apply"])
        self.assertEqual((code, json.loads(stdout)["blocked"]), (3, "possible_duplicate"))
        self.assertIn("preview", self.success(["contacts", "create", "--client-id", "7", "--name", "pat rivera", "--email", "pat2@dental.example", "--allow-duplicate"]))
        self.assertEqual(self.posted("contacts/create.php"), [])
        self.assertIn("email", self.error(["contacts", "create", "--client-id", "7", "--name", "X", "--email", "a@b.c, d@e.f"]))
        self.assertIn("phone", self.error(["contacts", "create", "--client-id", "7", "--name", "X", "--email", "x@d.example", "--phone", "call me"]))

    def test_invalid_contact_row_blocks_create(self):
        self.contact_rows = [contact_row(21, "Pat Rivera", ["pat@dental.example"])]
        args = ["contacts", "create", "--client-id", "7", "--name", "Pat Rivera", "--email", "pat@dental.example"]
        self.assertIn("invalid contact_email", self.error([*args, "--apply"]))
        self.assertEqual(self.methods(), ["GET"])

    def test_create_contact_warns_when_not_visible(self):
        self.post_response = wire_answer([{"insert_id": 31}])
        result = self.success(["contacts", "create", "--client-id", "7", "--name", "Ghost", "--email", "ghost@dental.example", "--apply"])
        self.assertIn("warning", result)

    def test_ticket_show_includes_people(self):
        self.ticket["ticket_people"] = [22, 21, "x"]
        self.assertEqual(self.success(["tickets", "show", "1042"])["ticket"]["ticket_people"], [21, 22])

    def test_ticket_create_links_people_by_name_and_email(self):
        NEW_TICKET = ["tickets", "create", "--client-id", "7", "--subject", "Email setup", "--details", "New hire"]
        preview = self.success(NEW_TICKET + ["--person", "pat", "--person", "sam@dental.example", "--person", "21"])["preview"]
        self.assertEqual(preview["people"], [{"contact_id": 21, "contact_name": "Pat Rivera"}, {"contact_id": 22, "contact_name": "Sam Rivera"}])
        self.success(NEW_TICKET + ["--person", "pat", "--apply"])
        self.assertEqual(self.posted("tickets/create.php")[0]["ticket_people"], [21])
        self.assertNotIn("ticket_people", json.loads(json.dumps(self.success(NEW_TICKET)["preview"])))
        self.assertIn("No contact", self.error(NEW_TICKET + ["--person", "nobody"]))
        self.assertIn("Internal", self.error(["tickets", "create", "--client-id", "0", "--subject", "X", "--details", "Y", "--person", "pat"]))

    def test_ticket_update_adds_removes_and_clears_people(self):
        self.post_response = b'{"success":"True","count":1}'
        preview = self.success(["tickets", "update", "1042", "--add-person", "sam"])["preview"]
        self.assertEqual(preview["changes"], {"ticket_people": [21, 22]})
        self.assertEqual(preview["current"], {"ticket_people": [21]})
        self.assertEqual(preview["people_names"], {"21": "Pat Rivera", "22": "Sam Rivera"})
        self.success(self.approved_args(["tickets", "update", "1042", "--add-person", "sam"]))
        self.success(self.approved_args(["tickets", "update", "1042", "--remove-person", "pat"]))
        self.success(self.approved_args(["tickets", "update", "1042", "--clear-people"]))
        self.assertEqual([p["ticket_people"] for p in self.posted("tickets/update.php")], [[21, 22], [], []])

    def test_ticket_update_can_unlink_archived_contact_by_id(self):
        self.ticket["ticket_people"] = [21, 23]
        args = ["tickets", "update", "1042", "--remove-person", "23"]
        preview = self.success(args)["preview"]
        self.assertEqual(preview["changes"], {"ticket_people": [21]})
        self.assertEqual(preview["people_names"]["23"], "Lee Old")

        self.opener.requests.clear()
        self.post_response = b'{"success":"True","count":1}'
        self.success([*args, "--apply", "--preview-token", preview["preview_token"]])
        self.assertEqual(self.methods(), ["GET", "POST"])
        self.assertEqual(self.posted("tickets/update.php")[0]["ticket_people"], [21])
        self.assertIn("archived", self.error(["tickets", "update", "1042", "--add-person", "23"]))

    def test_ticket_update_people_errors(self):
        self.assertIn("would not change", self.error(["tickets", "update", "1042", "--add-person", "pat"]))
        self.assertIn("clear_people alone", self.error(["tickets", "update", "1042", "--clear-people", "--add-person", "sam"]))
        del self.ticket["ticket_people"]
        self.assertIn("4.8.6", self.error(["tickets", "update", "1042", "--add-person", "sam"]))
        self.assertEqual(self.posted("tickets/update.php"), [])


STATUS_NAMES = {1: "New", 2: "Open", 3: "On Hold", 4: "Resolved", 5: "Closed", 6: "Waiting Client", 7: "Waiting Vendor"}


class StatusDiscoveryTests(WireTestCase):
    """statuses list, --status by name or ID, the status cache, and the read-back after a status change."""

    def setUp(self):
        super().setUp()
        self.ticket["ticket_status_name"] = "Open"
        self.status_names = dict(STATUS_NAMES)
        statuses = [2] * 120 + [6] * 3 + [4] * 90 + [7]
        self.rows = [self.ticket] + [
            {**ticket(2000 + i, f"Secret subject {i}", status=str(s)), "ticket_details": "secret details"}
            for i, s in enumerate(statuses)
        ]
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.cache_path = Path(self.directory.name) / "status_cache.json"
        self.use_cache_file()

    def use_cache_file(self):
        self.service = TicketService(self.api, clients=self.config.clients,
                                     status_cache=StatusCache(self.config, self.cache_path))

    def response_for(self, request):
        parsed = urlsplit(request.full_url)
        query = parse_qs(parsed.query)
        if request.get_method() == "GET" and parsed.path.endswith("/tickets/read.php") and "ticket_id" in query:
            if self.read_failure is not None:
                return super().response_for(request)
            rows = [row for row in self.rows if row["ticket_id"] == query["ticket_id"][0]]
            rows = [{**row, "ticket_status_name": self.status_names.get(int(row["ticket_status"]))} for row in rows]
            if rows and rows[0] is not None and rows[0]["ticket_id"] == self.ticket["ticket_id"]:
                self.ticket["ticket_status_name"] = rows[0]["ticket_status_name"]
            return wire_answer(rows) if rows else EMPTY_WIRE_ANSWER
        return super().response_for(request)

    def reads(self):
        return [parse_qs(urlsplit(r.full_url).query) for r in self.opener.requests if r.get_method() == "GET"]

    def test_scan_counts_every_status_and_reads_one_ticket_per_status(self):
        result = self.success(["statuses", "list"])
        live = {s["status_id"]: s for s in result["statuses"] if s["source"] == "live"}
        self.assertEqual({i: (s["status_name"], s["tickets"]) for i, s in live.items()},
                         {2: ("Open", 121), 4: ("Resolved", 90), 6: ("Waiting Client", 3), 7: ("Waiting Vendor", 1)})
        self.assertTrue(result["complete"])
        self.assertEqual(result["tickets_scanned"], 215)
        by_id = {s["status_id"]: s for s in result["statuses"]}
        self.assertFalse(by_id[1]["settable"])
        self.assertFalse(by_id[5]["settable"])
        self.assertEqual((by_id[1]["source"], by_id[1]["tickets"]), ("built-in", 0))
        self.assertTrue(by_id[6]["settable"])
        single = [q for q in self.reads() if "ticket_id" in q]
        self.assertEqual(len(single), 4)
        pages = [q for q in self.reads() if "ticket_id" not in q]
        self.assertTrue(all(set(q) == {"limit", "offset"} for q in pages))
        text = json.dumps(result)
        self.assertNotIn("Secret subject", text)
        self.assertNotIn("secret details", text)
        self.assertEqual(self.methods(), ["GET"] * len(self.opener.requests))

    def test_cache_keeps_a_status_after_no_ticket_is_in_it(self):
        self.success(["statuses", "list"])
        self.assertEqual(oct(self.cache_path.stat().st_mode & 0o777), "0o600")
        cached = json.loads(self.cache_path.read_text())["instances"][self.config.base_url]["statuses"]
        self.assertEqual({k: v["name"] for k, v in cached.items()}, {"6": "Waiting Client", "7": "Waiting Vendor"})
        self.assertNotIn("Secret", self.cache_path.read_text())
        self.rows = [row for row in self.rows if row["ticket_status"] != "6"]
        self.use_cache_file()
        by_id = {s["status_id"]: s for s in self.success(["statuses", "list"])["statuses"]}
        self.assertEqual((by_id[6]["status_name"], by_id[6]["source"], by_id[6]["tickets"]), ("Waiting Client", "cached", 0))
        self.opener.requests.clear()
        offline = self.success(["statuses", "list", "--cached"])
        self.assertEqual(self.opener.requests, [])
        self.assertIn(6, {s["status_id"] for s in offline["statuses"]})

    def test_status_by_name_or_id_previews_then_applies_and_reads_back(self):
        self.success(["statuses", "list"])
        for value in ("waiting client", "  Waiting   Client ", "6"):
            with self.subTest(value=value):
                self.ticket["ticket_status"] = "2"
                self.use_cache_file()
                args = ["notes", "add", "1042", "--text", "Asked Tanya", "--status", value]
                preview = self.success(args)["preview"]
                self.assertEqual((preview["status_id"], preview["status_name"], preview["status"]), (6, "Waiting Client", value))
                self.opener.requests.clear()
                self.use_cache_file()
                result = self.success([*args, "--apply", "--preview-token", preview["preview_token"]])
                self.assertEqual(result["added"]["ticket_status"], {"id": 6, "name": "Waiting Client"})
                self.assertNotIn("warning", result)
                self.assertEqual(self.methods(), ["GET", "POST", "GET"])
                self.assertFalse(any("ticket_id" not in q for q in self.reads()))
                self.assertEqual(json.loads(self.posted_requests()[-1].data)["ticket_status"], 6)

    def posted_requests(self):
        return [r for r in self.opener.requests if r.get_method() == "POST"]

    def test_preview_scans_once_on_a_miss_but_apply_never_scans(self):
        preview = self.success(["notes", "add", "1042", "--text", "x", "--status", "Waiting Vendor"])["preview"]
        self.assertEqual(preview["status_id"], 7)
        self.assertTrue(any("ticket_id" not in q for q in self.reads()))
        self.cache_path.unlink()
        self.use_cache_file()
        self.opener.requests.clear()
        error = self.error(["notes", "add", "1042", "--text", "x", "--status", "Waiting Vendor",
                            "--apply", "--preview-token", preview["preview_token"]])
        self.assertIn("Unknown status", error)
        self.assertIn("statuses list", error)
        self.assertEqual(self.methods(), ["GET"])
        self.assertEqual(self.posted_requests(), [])

    def test_unknown_ambiguous_and_unsettable_statuses_are_refused_before_any_write(self):
        self.success(["statuses", "list"])
        cases = {"Nope": "Unknown status", "99": "Unknown status", "New": "can't set", "closed": "can't set",
                 "1": "can't set", "5": "can't set"}
        for value, message in cases.items():
            with self.subTest(value=value):
                self.assertIn(message, self.error(["notes", "add", "1042", "--text", "x", "--status", value]))
        self.assertIn("Waiting Client (6)", self.error(["notes", "add", "1042", "--text", "x", "--status", "Nope"]))
        self.service.status_cache.learn(8, "open")
        self.assertIn("more than one status", self.error(["notes", "add", "1042", "--text", "x", "--status", "Open"]))
        # The original lowercase aliases still map straight to 2, 3 and 4.
        self.assertEqual(self.success(["notes", "add", "1042", "--text", "x", "--status", "open"])["preview"]["status_id"], 2)
        self.assertEqual(self.posted_requests(), [])

    def test_token_breaks_when_a_name_moves_to_another_id_or_is_renamed(self):
        self.success(["statuses", "list"])
        args = ["notes", "add", "1042", "--text", "x", "--status", "Waiting Client"]
        token = self.success(args)["preview"]["preview_token"]
        # Same name under a second ID: ambiguous, refused before any write.
        self.service.status_cache.learn(9, "Waiting Client")
        self.assertIn("more than one status", self.error([*args, "--apply", "--preview-token", token]))
        # The name now means a different ID: the token no longer matches.
        del self.service.status_cache.statuses[6]
        self.assertIn("differs from the approved preview", self.error([*args, "--apply", "--preview-token", token]))
        self.service.status_cache.learn(6, "Waiting Client")
        token = self.success(["notes", "add", "1042", "--text", "x", "--status", "6"])["preview"]["preview_token"]
        self.service.status_cache.learn(6, "Waiting On Client")
        self.assertIn("differs from the approved preview",
                      self.error(["notes", "add", "1042", "--text", "x", "--status", "6", "--apply", "--preview-token", token]))
        self.assertEqual(self.posted_requests(), [])

    def test_read_back_mismatch_or_failure_warns_and_never_posts_twice(self):
        self.success(["statuses", "list"])
        args = ["notes", "add", "1042", "--text", "x", "--status", "Waiting Client"]
        approved = self.approved_args(args)
        self.post_response = wire_answer([{"insert_id": 12}])  # Server ignores the status change.
        result = self.success(approved)
        self.assertEqual(result["added"]["ticket_status"]["id"], 2)
        self.assertIn("do not retry", result["warning"])
        self.assertEqual(len(self.posted_requests()), 1)

        self.ticket["ticket_status"] = "2"
        approved = self.approved_args(args)
        self.opener.requests.clear()
        self.post_response = None
        original = self.response_for

        def fail_after_post(request):
            if self.posted_requests() and request.get_method() == "GET":
                raise self.http_error(404)
            return original(request)
        self.opener.response = fail_after_post
        result = self.success(approved)
        self.assertIn("Note 12 was added; do not retry", result["warning"])
        self.assertEqual(len(self.posted_requests()), 1)

    def test_server_refusal_of_an_inactive_status_is_a_clean_error(self):
        self.success(["statuses", "list"])
        approved = self.approved_args(["notes", "add", "1042", "--text", "x", "--status", "Waiting Vendor"])
        self.post_response = b'{"success":"False","message":"ticket_status must be the id of an active status a reply may set - not New or Closed"}'
        error = self.error(approved)
        self.assertIn("active status", error)
        self.assertNotIn("may have succeeded", error)

    def test_post_guard_takes_only_real_settable_ids(self):
        base = {"ticket_id": 1042, "client_id": 7, "ticket_reply": "<p>x</p>", "ticket_reply_type": "Internal"}
        self.api.request("POST", "ticket_replies/create.php", payload={**base, "ticket_status": 6})
        for bad in (1, 5, 0, -1, True, "6", 6.0, None):
            with self.subTest(status=bad), self.assertRaises(VaultFlowError):
                self.api.request("POST", "ticket_replies/create.php", payload={**base, "ticket_status": bad})
        self.assertEqual(len(self.posted_requests()), 1)

    def test_selector_free_ticket_read_is_only_a_bounded_page(self):
        for params in ({"limit": 5}, {"offset": 0}, {"limit": 5, "offset": 0, "type": "x"}, {"limit": 0, "offset": 0},
                       {"limit": 101, "offset": 0}, {"limit": True, "offset": 0}, {"limit": 5, "offset": -1},
                       {"limit": "5", "offset": 0}, {}, None):
            with self.subTest(params=params), self.assertRaises(VaultFlowError):
                self.api.request("GET", "tickets/read.php", params=params)
        self.assertEqual(self.opener.requests, [])
        self.api.request("GET", "tickets/read.php", params={"limit": 5, "offset": 0})

    def test_scan_cap_reports_incomplete_without_failing(self):
        self.assertFalse(self.service.scan_statuses(max_records=150)["complete"])
        self.assertTrue(self.service.scan_statuses(max_records=len(self.rows))["complete"])

    def test_scan_refuses_repeated_ids_and_old_servers_without_status_names(self):
        self.rows.insert(2, dict(self.rows[1]))
        self.assertIn("changed during the status scan", self.error(["statuses", "list"]))
        del self.rows[2]
        original = self.response_for

        def no_names(request):
            answer = json.loads(original(request))
            for row in answer.get("data") or []:
                row.pop("ticket_status_name", None)
            return json.dumps(answer).encode()
        self.opener.response = no_names
        self.assertIn("needs a newer ITFlow", self.error(["statuses", "list"]))

    def test_scan_tries_another_ticket_when_the_sample_moved(self):
        original = self.response_for

        def moved(request):
            query = parse_qs(urlsplit(request.full_url).query)
            if query.get("ticket_id") == ["2120"]:  # First Waiting Client ticket, now Open.
                return wire_answer([{**ticket(2120, "x", status="2"), "ticket_status_name": "Open"}])
            return original(request)
        self.opener.response = moved
        live = {s["status_id"]: s for s in self.success(["statuses", "list"])["statuses"]}
        self.assertEqual(live[6]["status_name"], "Waiting Client")
        self.assertEqual(live[2]["status_name"], "Open")

    def test_untrusted_names_are_cleaned_and_null_names_are_not_cached(self):
        self.status_names[6] = "  Waiting\x07\n Client  "
        self.status_names[7] = None
        self.success(["statuses", "list"])
        self.assertEqual(self.service.status_cache.statuses[6]["name"], "Waiting Client")
        self.assertNotIn(7, self.service.status_cache.statuses)
        self.assertEqual(self.service.known_statuses().get(7), None)

    def test_ticket_show_teaches_the_cache(self):
        self.ticket["ticket_status"] = "7"
        self.success(["tickets", "show", "1042"])
        self.assertEqual(StatusCache(self.config, self.cache_path).statuses[7]["name"], "Waiting Vendor")

    def test_cache_ignores_tampering_other_instances_and_built_in_ids(self):
        self.success(["statuses", "list"])
        data = json.loads(self.cache_path.read_text())
        data["instances"]["https://other.example.com"] = {"statuses": {"6": {"name": "Theirs", "last_seen": "2026-01-02"}}, "mac": "a" * 64}
        data["instances"]["https://junk.example.com"] = {"statuses": {"6": {"name": "Secret subject", "last_seen": "x", "extra": 1}}, "mac": "0"}
        self.cache_path.write_text(json.dumps(data))
        cache = StatusCache(self.config, self.cache_path)
        self.assertEqual(cache.statuses[6]["name"], "Waiting Client")
        cache.learn(8, "Waiting Parts")
        cache.save()
        saved = json.loads(self.cache_path.read_text())["instances"]
        self.assertIn("https://other.example.com", saved)
        self.assertNotIn("https://junk.example.com", saved)

        data = json.loads(self.cache_path.read_text())
        data["instances"][self.config.base_url]["statuses"]["6"]["name"] = "Open Sesame"
        self.cache_path.write_text(json.dumps(data))
        tampered = StatusCache(self.config, self.cache_path)
        self.assertEqual(tampered.statuses, {})
        self.assertIn("signature", tampered.warning)
        other_key = StatusCache(Config(self.config.base_url, "different-key"), self.cache_path)
        self.assertEqual(other_key.statuses, {})

        self.cache_path.write_text("{not json")
        broken = StatusCache(self.config, self.cache_path)
        self.assertEqual(broken.statuses, {})
        self.assertIn("ignored", broken.warning)

        cache = StatusCache(self.config, None)
        cache.learn(2, "Open")
        cache.learn(5, "Closed")
        self.assertEqual(cache.statuses, {})
        cache.learn(6, "Waiting Client")
        cache.learn(9, "waiting client")
        self.assertEqual(sorted(cache.statuses), [6, 9])  # Both kept; the shared name is ambiguous.

    def test_two_statuses_with_one_name_stay_ambiguous(self):
        self.status_names[7] = "Waiting Client"
        listed = self.success(["statuses", "list"])["statuses"]
        self.assertEqual([s["status_id"] for s in listed if s["status_name"] == "Waiting Client"], [6, 7])
        self.assertIn("more than one status", self.error(["notes", "add", "1042", "--text", "x", "--status", "Waiting Client"]))
        self.assertEqual(self.success(["notes", "add", "1042", "--text", "x", "--status", "7"])["preview"]["status_id"], 7)

    def test_read_back_warns_when_the_status_name_changed(self):
        self.success(["statuses", "list"])
        approved = self.approved_args(["notes", "add", "1042", "--text", "x", "--status", "Waiting Client"])
        self.status_names[6] = "Waiting On Client"
        self.opener.requests.clear()
        result = self.success(approved)
        self.assertIn("Note 12 was added; do not retry", result["warning"])
        self.assertEqual(len(self.posted_requests()), 1)

    def test_selector_free_read_offset_is_bounded_by_the_scan_cap(self):
        self.api.request("GET", "tickets/read.php", params={"limit": 1, "offset": 10_000})
        with self.assertRaises(VaultFlowError):
            self.api.request("GET", "tickets/read.php", params={"limit": 1, "offset": 10_001})

    def test_malformed_entry_for_this_instance_is_ignored_with_a_warning(self):
        for mine in (None, {"statuses": {}, "mac": "0"}, {"statuses": {"2": {"name": "Open", "last_seen": "2026-01-02"}}, "mac": "a" * 64}):
            with self.subTest(entry=mine):
                self.cache_path.write_text(json.dumps({"version": 1, "instances": {self.config.base_url: mine}}))
                cache = StatusCache(self.config, self.cache_path)
                self.assertEqual(cache.statuses, {})
                self.assertIn("ignored", cache.warning)
        self.cache_path.write_text(json.dumps({"version": 1, "instances": {"https://other.example.com": {"statuses": {}, "mac": "a" * 64}}}))
        foreign_only = StatusCache(self.config, self.cache_path)
        self.assertEqual(foreign_only.statuses, {})
        self.assertIn("no entry for this ITFlow instance", foreign_only.warning)
        foreign_only.learn(6, "Waiting Client")
        foreign_only.save()
        self.assertIn("https://other.example.com", json.loads(self.cache_path.read_text())["instances"])
        self.assertIsNone(StatusCache(self.config, self.cache_path).warning)
        data = json.loads(self.cache_path.read_text())
        data["instances"]["https://junk.example.com"] = {"statuses": {}, "mac": "0"}
        self.cache_path.write_text(json.dumps(data))
        self.assertIn("dropped 1 malformed", StatusCache(self.config, self.cache_path).warning)

    def test_read_back_without_a_status_name_is_unconfirmed(self):
        self.success(["statuses", "list"])
        approved = self.approved_args(["notes", "add", "1042", "--text", "x", "--status", "Waiting Client"])
        self.status_names[6] = None
        self.opener.requests.clear()
        result = self.success(approved)
        self.assertIn("unconfirmed", result["warning"])
        self.assertIn("Note 12 was added", result["warning"])
        self.assertEqual(len(self.posted_requests()), 1)
