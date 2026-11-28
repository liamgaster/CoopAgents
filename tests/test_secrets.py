"""Secrets on disk: provider keys and connection tokens are sealed with DPAPI."""

import json
import tempfile
import unittest
from pathlib import Path

from coopagents import secrets
from coopagents.config import Registry
from coopagents.connections import Connection, ConnectionStore, mask

requires_dpapi = unittest.skipUnless(secrets.available(), "DPAPI is Windows-only")


class SecretEnvelopeTest(unittest.TestCase):
    @requires_dpapi
    def test_a_secret_survives_a_round_trip_without_appearing_in_the_written_form(self):
        sealed = secrets.protect("sk-live-123456")
        self.assertTrue(sealed.startswith(secrets.PREFIX))
        self.assertNotIn("sk-live-123456", sealed)
        self.assertEqual(secrets.unprotect(sealed), "sk-live-123456")

    def test_a_plain_value_is_still_accepted(self):
        self.assertEqual(secrets.unprotect("sk-from-an-older-registry"), "sk-from-an-older-registry")
        self.assertEqual(secrets.unprotect(""), "")
        self.assertEqual(secrets.protect(""), "")

    @requires_dpapi
    def test_an_envelope_that_cannot_be_opened_reads_as_empty(self):
        self.assertEqual(secrets.unprotect(secrets.PREFIX + "bm90LWEtYmxvYg=="), "")


class RegistrySecretTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "registry.json"
        self.registry = Registry(self.path)

    def tearDown(self):
        self.dir.cleanup()

    @requires_dpapi
    def test_the_provider_key_is_encrypted_on_disk_and_usable_after_a_reload(self):
        self.registry.update_agent("builder", provider_key="sk-live-provider-key")

        raw = self.path.read_text(encoding="utf-8")
        self.assertNotIn("sk-live-provider-key", raw)

        reloaded = Registry(self.path)
        self.assertEqual(reloaded.get_agent("builder").provider_key, "sk-live-provider-key")
        public = reloaded.get_agent("builder").public()
        self.assertTrue(public["has_provider_key"])
        self.assertNotIn("provider_key", public)

    @requires_dpapi
    def test_the_api_keys_are_encrypted_on_disk_and_still_authenticate(self):
        builder_key = self.registry.get_agent("builder").access_key
        operator_key = self.registry.operator_key
        self.registry.update_agent("builder", name="Builder 2")

        raw = self.path.read_text(encoding="utf-8")
        self.assertNotIn(builder_key, raw)
        self.assertNotIn(operator_key, raw)

        reloaded = Registry(self.path)
        self.assertEqual(
            reloaded.principal_by_key(builder_key),
            {"kind": "agent", "id": "builder", "name": "Builder 2"},
        )
        self.assertEqual(reloaded.operator_key, operator_key)
        self.assertEqual(
            reloaded.principal_by_key(operator_key)["kind"], "client"
        )

    def test_an_older_plain_text_api_key_is_still_read(self):
        key = self.registry.get_agent("critic").access_key
        data = json.loads(self.path.read_text(encoding="utf-8"))
        for agent in data["agents"]:
            if agent["id"] == "critic":
                agent["access_key"] = key
        self.path.write_text(json.dumps(data), encoding="utf-8")

        self.assertIsNotNone(Registry(self.path).principal_by_key(key))

    def test_an_older_plain_text_provider_key_is_still_read(self):
        self.registry.update_agent("builder", provider_key="sk-legacy")
        data = json.loads(self.path.read_text(encoding="utf-8"))
        for agent in data["agents"]:
            if agent["id"] == "builder":
                agent["provider_key"] = "sk-legacy"
        self.path.write_text(json.dumps(data), encoding="utf-8")

        self.assertEqual(Registry(self.path).get_agent("builder").provider_key, "sk-legacy")


    @requires_dpapi
    def test_an_older_plain_text_registry_is_sealed_on_the_next_load(self):
        self.registry.update_agent("builder", provider_key="sk-legacy")
        data = json.loads(self.path.read_text(encoding="utf-8"))
        for agent in data["agents"]:
            if agent["id"] == "builder":
                agent["provider_key"] = "sk-legacy"
            agent["access_key"] = "plain-agent-key"
        data["clients"][0]["access_key"] = "plain-operator-key"
        self.path.write_text(json.dumps(data), encoding="utf-8")

        reloaded = Registry(self.path)
        raw = self.path.read_text(encoding="utf-8")
        self.assertNotIn("sk-legacy", raw)
        self.assertNotIn("plain-agent-key", raw)
        self.assertNotIn("plain-operator-key", raw)
        self.assertEqual(reloaded.get_agent("builder").provider_key, "sk-legacy")


class ConnectionSecretTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "connections.json"
        self.store = ConnectionStore(self.path)

    def tearDown(self):
        self.dir.cleanup()

    @requires_dpapi
    def test_the_token_is_encrypted_on_disk_while_the_masked_view_is_unchanged(self):
        saved = self.store.upsert(Connection(
            id="", service="github", label="work", token="ghp_secret_value",
        ))

        raw = self.path.read_text(encoding="utf-8")
        self.assertNotIn("ghp_secret_value", raw)

        reloaded = ConnectionStore(self.path).get(saved.id)
        self.assertEqual(reloaded.token, "ghp_secret_value")
        self.assertEqual(reloaded.public()["token"], mask("ghp_secret_value"))
        self.assertEqual(reloaded.public()["token"], "••••alue")

    def test_an_older_plain_text_token_is_still_read(self):
        self.path.write_text(json.dumps({
            "connections": [{
                "id": "github-1", "service": "github", "label": "old",
                "account": "octocat", "base_url": "", "token": "ghp_legacy",
                "created": "2025-01-01T00:00:00+00:00",
            }],
        }), encoding="utf-8")

        self.assertEqual(ConnectionStore(self.path).get("github-1").token, "ghp_legacy")


if __name__ == "__main__":
    unittest.main()
