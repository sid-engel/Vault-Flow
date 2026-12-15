import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from vault_flow.cli import main
from vault_flow.core import Config, ITFlowAPI, TicketService, VaultFlowError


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
        pass

    def read(self, *_):
        return self.data


class FakeOpener:
    def __init__(self, response=b'{"success":"True","data":[{"insert_id":12}]}'):
        self.requests = []
        self.response = response

    def open(self, request, timeout):
        self.requests.append(request)
        return WireResponse(self.response)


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
        result = self.service.add_note(11, "Checked and fixed", status="resolved", apply=True)
        sent = self.api.calls[-1][3]
        self.assertEqual(sent["ticket_reply_type"], "Internal")
        self.assertEqual(sent["ticket_status"], 4)
        self.assertNotIn("ticket_reply_time_worked", sent)
        self.assertEqual(result["added"]["note_id"], 88)
        notes = self.service.notes(11)
        self.assertEqual(notes[0]["ticket_reply_id"], "4")
        self.assertNotIn("ticket_reply_time_worked", notes[0])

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
            code = main(["notes", "add", "11", "--text", "Checked", "--apply"], service=self.service)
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
