"""The update check reads GitHub, compares versions and caches the answer."""

import hashlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from coopagents import update

RELEASE = {
    "tag_name": "v0.2.0",
    "html_url": "https://github.com/example/CoopAgents/releases/tag/v0.2.0",
    "body": "A faster installer.\r\nNothing else.",
    "published_at": "2026-11-01T10:00:00Z",
}


def latest(**overrides) -> dict:
    found = {
        "version": "0.2.0",
        "tag": "v0.2.0",
        "url": "https://github.com/example/CoopAgents/releases/tag/v0.2.0",
        "notes": "A faster installer.",
        "published_at": "2026-11-01T10:00:00Z",
    }
    found.update(overrides)
    return found


class RepoTest(unittest.TestCase):
    def setUp(self):
        for patcher in (
            mock.patch.dict(os.environ, {"COOPAGENTS_UPDATE_REPO": ""}),
            mock.patch.object(update, "DEFAULT_REPO", ""),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_the_app_uses_its_own_repository_by_default(self):
        with mock.patch.object(update, "DEFAULT_REPO", "liamgaster/CoopAgents"):
            self.assertEqual(update.repo_slug(), "liamgaster/CoopAgents")
            self.assertEqual(
                update.repo_slug("me/CoopAgents"), "me/CoopAgents"
            )

    def test_none_turns_the_check_off(self):
        with mock.patch.dict(os.environ, {"COOPAGENTS_UPDATE_REPO": "none"}):
            self.assertEqual(update.repo_slug(), "")

    def test_a_slug_or_a_github_url_names_the_repository(self):
        self.assertEqual(update.repo_slug("example/CoopAgents"), "example/CoopAgents")
        self.assertEqual(
            update.repo_slug("https://github.com/example/CoopAgents.git"),
            "example/CoopAgents",
        )
        self.assertEqual(
            update.repo_slug("github.com/example/CoopAgents/"), "example/CoopAgents"
        )

    def test_a_missing_or_odd_value_names_nothing(self):
        for value in ("", "   ", "example", "a/b/c", "https://example.com/x"):
            self.assertEqual(update.repo_slug(value), "")

    def test_the_environment_names_it_too(self):
        with mock.patch.dict(os.environ, {"COOPAGENTS_UPDATE_REPO": "me/CoopAgents"}):
            self.assertEqual(update.repo_slug(), "me/CoopAgents")


class VersionTest(unittest.TestCase):
    def test_versions_compare_as_numbers(self):
        self.assertGreater(
            update.parse_version("0.10.0"), update.parse_version("0.9.0")
        )
        self.assertEqual(update.parse_version("v1.0.0"), update.parse_version("1.0"))
        self.assertTrue(update.is_newer("0.2.0", "0.1.9"))
        self.assertFalse(update.is_newer("0.1.0", "0.1.0"))
        self.assertFalse(update.is_newer("", "0.1.0"))


class ReleaseTest(unittest.TestCase):
    def test_the_tag_url_and_notes_are_read(self):
        with mock.patch.object(update, "_get_json", return_value=dict(RELEASE)):
            found = update.fetch_latest("example/CoopAgents")
        self.assertEqual(found["version"], "0.2.0")
        self.assertTrue(found["url"].startswith("https://github.com/"))
        self.assertNotIn("\r", found["notes"])

    def test_a_release_without_a_tag_is_an_error(self):
        with mock.patch.object(update, "_get_json", return_value={"html_url": "x"}):
            with self.assertRaises(update.UpdateError):
                update.fetch_latest("example/CoopAgents")

    def test_a_link_to_anywhere_but_github_is_dropped(self):
        payload = dict(RELEASE, html_url="https://example.com/setup.exe")
        with mock.patch.object(update, "_get_json", return_value=payload):
            self.assertEqual(update.fetch_latest("example/CoopAgents")["url"], "")

    def test_the_setup_and_the_checksum_github_computed_are_read(self):
        payload = dict(RELEASE, assets=[{
            "name": update.SETUP_NAME,
            "state": "uploaded",
            "browser_download_url": (
                "https://github.com/example/CoopAgents/releases/download/"
                "v0.2.0/CoopAgents-Setup.exe"
            ),
            "size": 10,
            "digest": "sha256:abc",
        }])
        with mock.patch.object(update, "_get_json", return_value=payload):
            found = update.fetch_latest("example/CoopAgents")
        self.assertEqual(found["asset"]["name"], update.SETUP_NAME)
        self.assertEqual(found["asset"]["digest"], "sha256:abc")
        self.assertEqual(found["asset"]["size"], 10)

    def test_a_release_without_a_setup_has_no_asset(self):
        with mock.patch.object(update, "_get_json", return_value=dict(RELEASE)):
            self.assertEqual(update.fetch_latest("example/CoopAgents")["asset"], {})


class CheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        for patcher in (
            mock.patch.dict(os.environ, {"COOPAGENTS_UPDATE_REPO": ""}),
            mock.patch.object(update, "DEFAULT_REPO", ""),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_newer_release_is_an_update(self):
        with mock.patch.object(update, "fetch_latest", return_value=latest()):
            result = update.check(self.data, current="0.1.0",
                                  repo="example/CoopAgents")
        self.assertEqual(result["status"], "update")
        self.assertEqual(result["latest"], "0.2.0")
        self.assertTrue(result["url"].startswith("https://github.com/"))

    def test_the_same_release_is_current(self):
        with mock.patch.object(update, "fetch_latest", return_value=latest()):
            result = update.check(self.data, current="0.2.0",
                                  repo="example/CoopAgents")
        self.assertEqual(result["status"], "current")

    def test_the_answer_is_reused_for_a_day(self):
        with mock.patch.object(update, "fetch_latest",
                               return_value=latest()) as fetch:
            update.check(self.data, current="0.1.0", repo="example/CoopAgents")
            again = update.check(self.data, current="0.1.0",
                                 repo="example/CoopAgents")
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(again["status"], "update")
        self.assertTrue((self.data / update.CACHE_NAME).is_file())

    def test_force_asks_again(self):
        with mock.patch.object(update, "fetch_latest",
                               return_value=latest()) as fetch:
            update.check(self.data, current="0.1.0", repo="example/CoopAgents")
            update.check(self.data, current="0.1.0", repo="example/CoopAgents",
                         force=True)
        self.assertEqual(fetch.call_count, 2)

    def test_a_newer_version_than_the_cache_is_checked_again(self):
        with mock.patch.object(update, "fetch_latest",
                               return_value=latest()) as fetch:
            update.check(self.data, current="0.1.0", repo="example/CoopAgents")
            update.check(self.data, current="0.2.0", repo="example/CoopAgents")
        self.assertEqual(fetch.call_count, 2)

    def test_an_empty_argument_falls_back_to_the_setting(self):
        with mock.patch.dict(os.environ,
                             {"COOPAGENTS_UPDATE_REPO": "me/CoopAgents"}):
            with mock.patch.object(update, "fetch_latest",
                                   return_value=latest()) as fetch:
                result = update.check(self.data, current="0.1.0", repo="")
        fetch.assert_called_once()
        self.assertEqual(result["repo"], "me/CoopAgents")
        self.assertEqual(result["status"], "update")

    def test_no_repository_is_reported_not_guessed(self):
        with mock.patch.object(update, "fetch_latest") as fetch:
            result = update.check(self.data, current="0.1.0", repo="")
        fetch.assert_not_called()
        self.assertEqual(result["status"], "unconfigured")

    def test_a_failure_is_reported_and_not_cached(self):
        with mock.patch.object(update, "fetch_latest",
                               side_effect=update.UpdateError("offline")):
            result = update.check(self.data, current="0.1.0",
                                  repo="example/CoopAgents")
        self.assertEqual(result["status"], "unknown")
        self.assertIn("offline", result["error"])
        self.assertFalse((self.data / update.CACHE_NAME).is_file())

    def test_the_cached_answer_can_be_read_without_asking(self):
        with mock.patch.object(update, "fetch_latest", return_value=latest()):
            update.check(self.data, current="0.1.0", repo="example/CoopAgents")
        self.assertEqual(update.cached(self.data)["latest"], "0.2.0")
        self.assertEqual(update.cached(self.data / "nowhere"), {})


class DownloadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)

    def asset(self, payload, digest=None, size=None):
        return {
            "latest": "0.2.0",
            "asset": {
                "name": update.SETUP_NAME,
                "url": (
                    "https://github.com/example/CoopAgents/releases/download/"
                    "v0.2.0/CoopAgents-Setup.exe"
                ),
                "size": len(payload) if size is None else size,
                "digest": "sha256:" + (
                    hashlib.sha256(payload).hexdigest() if digest is None else digest
                ),
            },
        }

    def serve(self, payload):
        return mock.patch.object(
            update.urllib.request, "urlopen", return_value=io.BytesIO(payload)
        )

    def test_the_setup_is_downloaded_under_its_version(self):
        payload = b"MZ" + b"0" * 4096
        with self.serve(payload):
            path = update.download(self.asset(payload), dest_dir=self.data)
        self.assertEqual(path.read_bytes(), payload)
        self.assertEqual(path.name, "CoopAgents-Setup-0.2.0.exe")
        self.assertFalse(path.with_suffix(".part").exists())

    def test_a_file_that_does_not_match_the_checksum_is_refused(self):
        result = self.asset(b"the real setup")
        with self.serve(b"something else"):
            with self.assertRaises(update.UpdateError) as caught:
                update.download(result, dest_dir=self.data)
        self.assertIn("checksum", str(caught.exception))
        self.assertEqual(list(self.data.iterdir()), [])

    def test_a_truncated_download_is_refused(self):
        payload = b"abc"
        with self.serve(payload):
            with self.assertRaises(update.UpdateError):
                update.download(
                    self.asset(payload, size=len(payload) + 1), dest_dir=self.data
                )
        self.assertEqual(list(self.data.iterdir()), [])

    def test_a_release_without_a_checksum_is_not_downloaded(self):
        result = self.asset(b"x")
        result["asset"]["digest"] = ""
        with self.assertRaises(update.UpdateError):
            update.download(result, dest_dir=self.data)

    def test_a_release_without_a_setup_is_not_downloaded(self):
        with self.assertRaises(update.UpdateError):
            update.download({"latest": "0.2.0", "asset": {}}, dest_dir=self.data)


class InstallTest(unittest.TestCase):
    def test_the_verified_setup_is_opened_for_the_person(self):
        opened = []
        setup = Path("C:/tmp/CoopAgents-Setup-0.2.0.exe")
        with mock.patch.object(update.os, "name", "nt"), \
                mock.patch.object(update, "download", return_value=setup):
            path = update.install({"latest": "0.2.0"}, launcher=opened.append)
        self.assertEqual(path, setup)
        self.assertEqual(opened, [[str(setup)]])

    def test_only_windows_can_run_the_setup(self):
        with mock.patch.object(update.os, "name", "posix"):
            with self.assertRaises(update.UpdateError):
                update.install({"latest": "0.2.0"})


if __name__ == "__main__":
    unittest.main()
