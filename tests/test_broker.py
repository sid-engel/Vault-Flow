import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path

from vault_flow.broker import TicketBroker, dispatch
from vault_flow.core import TicketService, VaultFlowError


class FakeAPI:
    def __init__(self):
        self.calls = []

    def request(self, method, endpoint, *, params=None, payload=None):
        self.calls.append((method, endpoint, params, payload))
        if endpoint == "tickets/read.php":
            if "ticket_id" in params:
                return {"data": [{"ticket_id": "12", "ticket_client_id": "7", "ticket_subject": "Printer offline", "ticket_status": "2", "ticket_billable": "1", "ticket_url_key": "secret"}]}
            return {"data": []}
        if endpoint == "ticket_replies/read.php":
            return {"data": []}
        if method == "POST":
            return {"data": [{"insert_id": 20}], "ticket_reference": "TCK-20"}
        raise AssertionError(endpoint)


class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI()
        self.service = TicketService(self.api)

    def test_rejects_non_ticket_operations_and_file_paths(self):
        for request in (
            {"op": "credentials.read", "client_id": 7},
            {"op": "tickets.show", "ticket_id": 12, "endpoint": "assets/read.php"},
            {"op": "tickets.create", "client_id": 7, "subject": "X", "details_file": "/etc/vault-flow/config.toml"},
            {"op": "tickets.create", "client_id": True, "subject": "X", "details": "Y"},
            {"op": "tickets.create", "client_id": 7, "subject": "X", "details": "Y", "apply": "true"},
        ):
            with self.subTest(request=request), self.assertRaises(VaultFlowError):
                dispatch(self.service, request)
        self.assertEqual(self.api.calls, [])

    def test_preview_then_apply_uses_ticket_endpoint_only(self):
        request = {"op": "tickets.create", "client_id": 7, "subject": "New issue", "details": "Needs help"}
        self.assertIn("preview", dispatch(self.service, request))
        self.assertFalse(any(call[0] == "POST" for call in self.api.calls))
        result = dispatch(self.service, {**request, "apply": True})
        self.assertEqual(result["created"]["ticket_id"], 20)
        self.assertEqual(self.api.calls[-1][1], "tickets/create.php")
        self.assertEqual(set(self.api.calls[-1][3]), {"client_id", "ticket_subject", "ticket_details", "ticket_priority"})

    def test_unix_socket_protocol_returns_sanitized_ticket(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "broker.sock")
            with TicketBroker(path, self.service) as broker:
                worker = threading.Thread(target=broker.handle_request)
                worker.start()
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                    connection.connect(path)
                    connection.sendall(b'{"op":"tickets.show","ticket_id":12}\n')
                    connection.shutdown(socket.SHUT_WR)
                    response = json.loads(connection.recv(100_000))
                worker.join(timeout=2)
                self.assertFalse(worker.is_alive())
                self.assertTrue(response["ok"])
                self.assertEqual(response["result"]["ticket"]["ticket_subject"], "Printer offline")
                self.assertNotIn("ticket_billable", response["result"]["ticket"])
                self.assertNotIn("ticket_url_key", response["result"]["ticket"])


if __name__ == "__main__":
    unittest.main()
