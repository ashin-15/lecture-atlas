"""The update check behind Check for updates, against the stand-in GitHub over real HTTPS.

Intent: "add a check updates in the application", and the approved plan for it: one request to the latest-release
link, no redirect followed, and an answer of newer, current, ahead, offline or unavailable.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent / "standin"))

from github_https import REPO, GitHub  # noqa: E402

from lecture_atlas import updates  # noqa: E402

LATEST = ("github.com", f"/{REPO}/releases/latest")


class UpdateCheckTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.github = self.enterContext(GitHub(self.fixture))
        self.enterContext(mock.patch.dict(os.environ, self.github.env()))

    def publish(self, *tags):
        (self.fixture / "releases.json").write_text(json.dumps({tag: {"tag_name": tag} for tag in tags}))

    def test_compares_the_latest_release_with_the_running_version_as_numbers(self):
        for latest, running, status in (("0.5.0", "0.4.0", "newer"), ("0.4.0", "0.4.0", "current"),
                                        ("0.4.0", "0.10.0", "ahead"), ("0.10.0", "0.9.0", "newer")):
            with self.subTest(latest=latest, running=running):
                self.publish(f"v{latest}")
                self.github.requests.clear()
                self.assertEqual(updates.check(running), {"status": status, "latest": latest})
                # Following the redirect would be a second request.
                self.assertEqual([(host, path) for host, path, _ in self.github.requests], [LATEST])

    def test_an_answer_that_names_no_stable_release_of_this_project_is_unavailable(self):
        elsewhere = "https://example.com/ashin-15/lecture-atlas/releases/tag/v9.0.0"
        replies = {"404": (404, {}, b""), "429": (429, {}, b""), "503": (503, {}, b""),
                   "another host": (302, {"Location": elsewhere}, b""),
                   "no release yet": (302, {"Location": f"https://github.com/{REPO}/releases"}, b"")}
        for name, reply in replies.items():
            with self.subTest(name):
                self.github.replies[LATEST] = reply
                self.assertEqual(updates.check("0.4.0"), {"status": "unavailable"})

    def test_a_refused_connection_is_offline(self):
        # Port 9 on loopback has no listener.
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:9"}):
            self.assertEqual(updates.check("0.4.0"), {"status": "offline"})
