"""Connections: the local store, token masking and the site probe."""

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from coopagents.connections import (
    Connection,
    ConnectionStore,
    SERVICES,
    mask,
    probe,
)


class ProfileEndpoint:
    """A site's profile route that records the Authorization header it saw."""

    def __init__(self, status: int = 200, body=None):
        self.status = status
        self.body = body if body is not None else {"login": "octocat"}
        self.auth: list[str] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                stub.auth.append(self.headers.get("Authorization") or "")
                data = json.dumps(stub.body).encode("utf-8")
                try:
                    self.send_response(stub.status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class ConnectionStoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "connections.json"

    def tearDown(self):
        self.dir.cleanup()

    def test_add_edit_remove_round_trips_through_the_file(self):
        store = ConnectionStore(self.path)
        saved = store.upsert(Connection(
            id="", service="github", label="work", account="octocat",
            token="ghp_secret_value",
        ))
        self.assertTrue(saved.id.startswith("github-"))

        reloaded = ConnectionStore(self.path)
        self.assertEqual([c.id for c in reloaded.all()], [saved.id])
        self.assertEqual(reloaded.get(saved.id).token, "ghp_secret_value")

        saved.account = "octocat-2"
        reloaded.upsert(saved)
        self.assertEqual(ConnectionStore(self.path).get(saved.id).account, "octocat-2")

        self.assertTrue(reloaded.remove(saved.id))
        self.assertFalse(reloaded.remove(saved.id))
        self.assertEqual(ConnectionStore(self.path).all(), [])

    def test_the_stored_token_is_never_exposed_in_public_form(self):
        connection = Connection(id="github-1", token="ghp_abcdef123456")
        public = connection.public()
        self.assertEqual(public["token"], mask("ghp_abcdef123456"))
        self.assertNotIn("abcdef", public["token"])
        self.assertTrue(public["has_token"])

    def test_a_corrupt_file_reads_as_empty(self):
        self.path.write_text("{not json", encoding="utf-8")
        self.assertEqual(ConnectionStore(self.path).all(), [])


class ConnectionProbeTest(unittest.TestCase):
    def setUp(self):
        self.stub: ProfileEndpoint | None = None

    def tearDown(self):
        if self.stub is not None:
            self.stub.close()

    def test_probe_sends_the_token_and_reads_the_account(self):
        self.stub = ProfileEndpoint(body={"login": "octocat", "id": 1})
        connection = Connection(
            id="github-1", service="github", base_url=self.stub.url,
            token="ghp_test",
        )
        result = probe(connection, timeout=5)

        self.assertTrue(result["ok"])
        self.assertEqual(result["account"], "octocat")
        self.assertEqual(self.stub.auth, ["Bearer ghp_test"])
        self.assertTrue(SERVICES["github"].base_url.startswith("https://"))

    def test_probe_reports_a_rejected_token(self):
        self.stub = ProfileEndpoint(status=401, body={"message": "Bad credentials"})
        result = probe(
            Connection(id="github-1", service="github", base_url=self.stub.url,
                       token="bad"),
            timeout=5,
        )

        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], 401)
        self.assertIn("Bad credentials", result["error"])

    def test_probe_without_a_base_url_says_so(self):
        result = probe(Connection(id="custom-1", service="custom", token="x"))
        self.assertFalse(result["ok"])
        self.assertIn("base URL", result["error"])


if __name__ == "__main__":
    unittest.main()
