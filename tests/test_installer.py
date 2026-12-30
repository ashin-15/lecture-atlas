"""One-link Linux installer: release verification, strict extraction, system packages, per-user
integration, upgrades, rollback, uninstall and data preservation.

Intent: the approved single-link Linux plan. Real release archives are built from the shipped files
by tools/archive.py and installed by the real install.py in a disposable HOME. GitHub is the loopback
HTTPS stand-in tests/standin/github_https.py and no GitHub CLI is on PATH, so there is no network, no
sign-in and no model."""

import hashlib
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests/standin"))

import archive  # noqa: E402
import bootstrap_command  # noqa: E402
from github_https import CDN, GitHub  # noqa: E402
from lecture_atlas import DATA_FORMAT  # noqa: E402
from test_release_tools import FIXVER, commit_all, git, head, make_repo  # noqa: E402

spec = importlib.util.spec_from_file_location("install_under_test", ROOT / "install.py")
inst = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inst)

CACHYOS_OS_RELEASE = 'NAME="CachyOS Linux"\nID=cachyos\nID_LIKE=arch\nPRETTY_NAME="CachyOS"\n'
# The book icon exactly as the 0.2.0 installer wrote it.
ICON_0_2_0 = """<?xml version="1.0" encoding="UTF-8"?>
<!-- lecture-atlas managed file -->
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128" width="128" height="128">
  <rect width="128" height="128" rx="24" fill="#24324a"/>
  <path d="M24 30h34a10 10 0 0 1 6 2v68a10 10 0 0 0-6-2H24z" fill="#f2efe6"/>
  <path d="M104 30H70a10 10 0 0 0-6 2v68a10 10 0 0 1 6-2h34z" fill="#d9d3c1"/>
  <circle cx="64" cy="22" r="7" fill="#e0a43a"/>
</svg>
"""
LOGO = (ROOT / "lecture_atlas/web/lecture-atlas.svg").read_text()
UBUNTU_OS_RELEASE = 'PRETTY_NAME="Ubuntu 24.04.2 LTS"\nNAME="Ubuntu"\nVERSION_ID="24.04"\nID=ubuntu\nID_LIKE=debian\n'


def build_release(tmp: Path, version: str, data_format: int = DATA_FORMAT, broken: bool = False) -> dict:
    repo = make_repo(tmp / f"repo-{version}")
    for rel in ("lecture_atlas/__init__.py", "pyproject.toml"):
        path = repo / rel
        path.write_text(path.read_text().replace(FIXVER, version))
    if data_format != DATA_FORMAT:
        init = repo / "lecture_atlas/__init__.py"
        text = init.read_text().replace(f"DATA_FORMAT = {DATA_FORMAT}", f"DATA_FORMAT = {data_format}")
        assert f"DATA_FORMAT = {data_format}" in text
        init.write_text(text)
    if broken:
        with (repo / "lecture_atlas/library.py").open("a") as handle:
            handle.write("\nraise RuntimeError('this release cannot start')\n")
    commit_all(repo)
    out = tmp / f"assets-{version}"
    manifest = archive.build(repo, out, version)
    return {"version": version, "dir": out, "commit": manifest["commit"], "manifest": manifest}


class Releases:
    """Built once: the same bytes serve every test."""

    cache = None

    @classmethod
    def get(cls):
        if cls.cache is None:
            tmp = TemporaryDirectory()
            base = Path(tmp.name)
            cls.cache = {"tmp": tmp, "0.1.0": build_release(base, "0.1.0"), "0.2.0": build_release(base, "0.2.0"),
                         "0.3.0": build_release(base, "0.3.0", data_format=DATA_FORMAT + 1),
                         "0.2.1": build_release(base, "0.2.1", broken=True)}
        return cls.cache


def tearDownModule():
    if Releases.cache:
        Releases.cache["tmp"].cleanup()


class InstallerCase(unittest.TestCase):
    def setUp(self):
        self.rel = Releases.get()
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.fixture = self.tmp / "github"
        (self.fixture / "assets").mkdir(parents=True)
        self.github = GitHub(self.fixture).__enter__()
        self.addCleanup(self.github.__exit__)
        bindir = self.tmp / "bin"
        bindir.mkdir()
        # An empty PATH folder: there is no GitHub CLI to sign in with.
        self.env = {"PATH": str(bindir), "HOME": str(self.home), "LANG": "C.UTF-8",
                    "XDG_DATA_HOME": str(self.home / ".local/share"), "XDG_CACHE_HOME": str(self.home / ".cache"),
                    **self.github.env()}
        self.opt = self.home / ".local/opt/lecture-atlas"
        self.library = self.home / ".local/share/lecture-atlas"

    # -- fixture helpers
    def publish(self, version, **changes):
        """Serve a release the way GitHub would: assets and a tag at the built commit."""
        built = self.rel[version]
        tag = f"v{version}"
        folder = self.fixture / "assets" / tag
        folder.mkdir(parents=True, exist_ok=True)
        assets = []
        for path in sorted(built["dir"].iterdir()):
            shutil.copy(path, folder / path.name)
            assets.append({"name": path.name, "size": path.stat().st_size})
        release = {"tag_name": tag, "draft": False, "prerelease": False, "immutable": True, "assets": assets}
        release.update(changes)
        for name, value in (("releases.json", release), ("refs.json", built["commit"])):
            self.save(name, {**self.github.load(name), tag: value})

    def save(self, name, data):
        (self.fixture / name).write_text(json.dumps(data))

    def run_installer(self, *args, env=None, stdin=subprocess.DEVNULL):
        return subprocess.run([sys.executable, "-I", str(ROOT / "install.py"), *args], capture_output=True,
                              text=True, env={**self.env, **(env or {})}, stdin=stdin, timeout=300)

    def install(self, *args):
        result = self.run_installer(*args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def refused(self, *args, text, launcher_absent=True):
        result = self.run_installer(*args)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(text, result.stderr)
        self.assertFalse((self.opt / "current").exists(), "a refused install must leave no version")
        if launcher_absent:
            self.assertFalse((self.home / ".local/bin/lecture-atlas").exists())
        self.assertEqual([p for p in self.opt.glob(".staging-*")], [])
        return result

    def current(self):
        return os.readlink(self.opt / "current")

    def snapshot(self, folder: Path):
        return {str(p.relative_to(folder)): (p.read_bytes() if p.is_file() else None)
                for p in sorted(folder.rglob("*"))} if folder.exists() else {}

    def make_library(self):
        from lecture_atlas.library import Library
        Library(self.library)
        (self.library / "models/gemma-4/rev").mkdir(parents=True)
        (self.library / "models/gemma-4/rev/model.gguf").write_bytes(b"not a real model")
        (self.library / "speech/faster-whisper-1.2.1/base.en").mkdir(parents=True)
        (self.library / "speech/faster-whisper-1.2.1/base.en/model.bin").write_bytes(b"speech stand-in")
        (self.library / "accounts.json").write_text('{"account": "fixture"}')
        (self.library / "notes").mkdir()
        (self.library / "notes/n1.txt").write_text("my own notes")


class ReleaseSelectionTests(InstallerCase):
    # Intent: "latest stable release or an explicit version"; "require ... immutable status ... matching
    # tag and commit"; "download over HTTPS without gh or any sign-in"; "allow only HTTPS redirects to
    # GitHub's download hosts"; "tampered, missing, oversized, draft and non-immutable releases refused".
    def archive_path(self):
        return self.fixture / "assets/v0.1.0" / archive.archive_name("0.1.0")

    def test_installs_the_newest_stable_release_without_the_github_cli(self):
        self.publish("0.1.0")
        self.publish("0.2.0")
        self.publish("0.3.0", draft=True)
        self.publish("0.2.1", prerelease=True)
        self.assertIsNone(shutil.which("gh", path=self.env["PATH"]))
        self.install()
        self.assertEqual(self.current(), "versions/0.2.0")
        self.assertEqual(sorted(p.rsplit("/", 2)[1:] for p in self.github.downloads()), sorted(
            ["v0.2.0", name] for name in ("MANIFEST.json", "SHA256SUMS", archive.archive_name("0.2.0"))))

    def test_no_sign_in_is_read_or_sent(self):
        self.publish("0.1.0")
        result = self.run_installer(env={"GH_TOKEN": "ghp_secret", "GITHUB_TOKEN": "ghp_secret"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([r for r in self.github.requests if "authorization" in r[2]], [])

    def test_explicit_version_is_installed(self):
        self.publish("0.1.0")
        self.publish("0.2.0")
        self.install("--version", "0.1.0")
        self.assertEqual(self.current(), "versions/0.1.0")

    def test_refuses_a_mutable_release(self):
        self.publish("0.1.0", immutable=False)
        self.refused(text="not an immutable release")

    def test_refuses_a_draft_asked_for_by_version(self):
        self.publish("0.1.0", draft=True)
        self.refused("--version", "0.1.0", text="draft or prerelease")

    def test_refuses_a_tampered_archive(self):
        self.publish("0.1.0")
        blob = bytearray(self.archive_path().read_bytes())
        blob[-5] ^= 1
        self.archive_path().write_bytes(bytes(blob))
        self.refused(text="does not match SHA256SUMS")

    def test_refuses_sums_that_disagree_with_the_files(self):
        self.publish("0.1.0")
        sums = self.fixture / "assets/v0.1.0/SHA256SUMS"
        first, rest = sums.read_text()[0], sums.read_text()[1:]
        sums.write_text(("1" if first == "0" else "0") + rest)
        self.refused(text="does not match SHA256SUMS")

    def test_refuses_a_tag_that_points_at_another_commit(self):
        self.publish("0.1.0")
        self.save("refs.json", {"v0.1.0": "0" * 40})
        self.refused(text="does not point at the commit")

    def test_refuses_duplicate_and_missing_assets(self):
        self.publish("0.1.0")
        releases = self.github.load("releases.json")
        releases["v0.1.0"]["assets"].append(releases["v0.1.0"]["assets"][0])
        self.save("releases.json", releases)
        self.refused(text="more than once")
        releases["v0.1.0"]["assets"] = releases["v0.1.0"]["assets"][:1]
        self.save("releases.json", releases)
        self.refused(text="exactly the archive")

    def test_refuses_a_missing_release_and_a_listed_file_that_is_not_there(self):
        self.publish("0.1.0")
        self.refused("--version", "9.9.9", text="release v9.9.9: HTTP 404")
        self.archive_path().unlink()
        self.refused(text="HTTP 404")

    def test_refuses_a_size_that_differs_from_the_release_listing(self):
        self.publish("0.1.0")
        releases = self.github.load("releases.json")
        releases["v0.1.0"]["assets"][0]["size"] += 1
        self.save("releases.json", releases)
        self.refused(text="different size")

    def test_refuses_a_file_that_is_larger_than_listed_or_than_accepted(self):
        self.publish("0.1.0")
        with self.archive_path().open("ab") as handle:
            handle.write(b"x")
        self.refused(text="is larger than this installer accepts")
        releases = self.github.load("releases.json")
        for asset in releases["v0.1.0"]["assets"]:
            asset["size"] = 17 * 1024 * 1024
        self.save("releases.json", releases)
        before = len(self.github.downloads())
        self.refused(text="larger than this installer accepts")
        self.assertEqual(len(self.github.downloads()), before, "an oversized listing must not be downloaded")

    def test_refuses_redirects_off_the_download_hosts_and_over_plain_http(self):
        self.publish("0.1.0")
        name = archive.archive_name("0.1.0")
        asset = ("github.com", f"/ashin-15/lecture-atlas/releases/download/v0.1.0/{name}")
        latest = ("api.github.com", "/repos/ashin-15/lecture-atlas/releases/latest")
        for where, location in (
            (asset, f"https://example.com/{name}"),
            (asset, f"http://{CDN}/v0.1.0/{name}"),
            (asset, f"https://{CDN}:8443/v0.1.0/{name}"),
            (asset, f"https://{CDN}@example.com/{name}"),
            (asset, f"https://raw.githubusercontent.com/{name}"),
            (latest, "https://api.github.com/repositories/1/releases/latest"),
        ):
            with self.subTest(location=location):
                self.github.replies = {where: (302, {"Location": location}, b"")}
                self.github.requests, self.github.tunnels = [], []
                # MANIFEST.json and SHA256SUMS may come first; nothing may follow the refused redirect.
                self.refused(text="Refusing a redirect")
                self.assertEqual(self.github.requests[-1][:2], where)
                self.assertNotIn("example.com", self.github.tunnels)

    def test_github_refusing_an_unsigned_in_address_is_explained(self):
        self.publish("0.1.0")
        self.github.replies = {("api.github.com", "/repos/ashin-15/lecture-atlas/releases/latest"):
                               (403, {}, b'{"message": "API rate limit exceeded"}')}
        self.refused(text="try again in an hour")

    def test_check_only_reports_and_changes_nothing(self):
        self.publish("0.1.0")
        before = self.snapshot(self.home)
        result = self.install("--check")
        self.assertIn("would install 0.1.0", result.stdout)
        self.assertEqual(self.snapshot(self.home), before)
        self.assertEqual(self.github.downloads(), [])


class IntegrationTests(InstallerCase):
    # Intent: "per-user launcher, icon and desktop entry", "reruns", "never overwrite what is not ours".
    def test_installs_launcher_entry_and_icon_with_absolute_paths(self):
        self.publish("0.1.0")
        result = self.install()
        launcher = self.home / ".local/bin/lecture-atlas"
        entry = self.library.parent / "applications/lecture-atlas.desktop"
        icon = self.library.parent / "icons/hicolor/scalable/apps/lecture-atlas.svg"
        self.assertTrue(os.access(launcher, os.X_OK))
        text = launcher.read_text()
        self.assertIn(f"opt={self.opt}\n", text)
        self.assertIn("exec \"$python\" -s -m lecture_atlas", text)
        self.assertEqual(subprocess.run(["sh", "-n", str(launcher)]).returncode, 0)
        self.assertIn(f'Exec="{launcher}"', entry.read_text())
        self.assertIn(f"Icon={icon}", entry.read_text())
        self.assertTrue(icon.read_text().endswith(LOGO), "the launcher icon is the release's own logo")
        # A desktop matches the open window to this entry by the name the installed app gives it.
        window = subprocess.run([sys.executable, "-c", "import lecture_atlas.__main__\n"
                                 "from gi.repository import GLib\nprint(GLib.get_prgname())"],
                                env={**self.env, "PYTHONPATH": str(self.opt / "current"), "PYTHONDONTWRITEBYTECODE": "1"},
                                capture_output=True, text=True, check=True)
        self.assertIn(f"StartupWMClass={window.stdout.strip()}\n", entry.read_text())
        self.assertIn("is not on your PATH", result.stdout)
        self.assertTrue((self.opt / "install.py").is_file())
        self.assertEqual(sorted(p.name for p in (self.opt / "versions/0.1.0").rglob("*") if p.name == "__pycache__"), [])

    def test_updating_from_the_0_2_0_icon_installs_the_logo_and_uninstall_removes_it(self):
        self.publish("0.1.0")
        self.install()
        icon = self.library.parent / "icons/hicolor/scalable/apps/lecture-atlas.svg"
        # What a 0.2.0 install left behind: its icon, recorded by digest in the state file.
        icon.write_text(ICON_0_2_0)
        state = json.loads((self.opt / "state.json").read_text())
        state["files"]["icon"] = hashlib.sha256(ICON_0_2_0.encode()).hexdigest()
        (self.opt / "state.json").write_text(json.dumps(state))
        self.publish("0.2.0")
        self.install()
        self.assertTrue(icon.read_text().endswith(LOGO))
        self.install("--uninstall")
        self.assertFalse(icon.exists())

    def test_never_overwrites_or_removes_an_icon_it_did_not_write(self):
        self.publish("0.1.0")
        icon = self.library.parent / "icons/hicolor/scalable/apps/lecture-atlas.svg"
        icon.parent.mkdir(parents=True)
        icon.write_text("<svg><!-- mine --></svg>")
        self.refused(text="was not created by this installer")
        self.assertEqual(icon.read_text(), "<svg><!-- mine --></svg>")
        icon.unlink()
        self.install()
        icon.write_text("<svg><!-- mine --></svg>")
        result = self.install("--uninstall")
        self.assertEqual(icon.read_text(), "<svg><!-- mine --></svg>")
        self.assertIn(str(icon), result.stdout)

    def test_launcher_names_the_interpreter_as_invoked_not_its_versioned_target(self):
        # A system Python minor upgrade removes python3.N; the launcher must keep working.
        self.publish("0.1.0")
        versioned = self.tmp / "python3.99"
        versioned.symlink_to(os.path.realpath(sys.executable))
        alias = self.tmp / "python3"
        alias.symlink_to(versioned)
        result = subprocess.run([str(alias), "-I", str(ROOT / "install.py")], capture_output=True, text=True,
                                env=self.env, stdin=subprocess.DEVNULL, timeout=300)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        launcher = (self.home / ".local/bin/lecture-atlas").read_text()
        self.assertIn(f"python={alias}\n", launcher)
        self.assertNotIn("python3.99", launcher)

    def test_rerun_is_a_no_op_and_repairs_a_deleted_launcher(self):
        self.publish("0.1.0")
        self.install()
        launcher = self.home / ".local/bin/lecture-atlas"
        launcher.unlink()
        downloads = len(self.github.downloads())
        result = self.install()
        self.assertIn("already installed", result.stdout)
        self.assertTrue(launcher.is_file())
        self.assertEqual(len(self.github.downloads()), downloads)

    def test_never_overwrites_a_launcher_it_did_not_write(self):
        self.publish("0.1.0")
        launcher = self.home / ".local/bin/lecture-atlas"
        launcher.parent.mkdir(parents=True)
        launcher.write_text("#!/bin/sh\necho mine\n")
        self.refused(text="was not created by this installer", launcher_absent=False)
        self.assertEqual(launcher.read_text(), "#!/bin/sh\necho mine\n")

    def test_concurrent_installer_is_refused(self):
        self.publish("0.1.0")
        import fcntl
        self.opt.mkdir(parents=True)
        with open(self.opt / ".lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            result = self.run_installer()
        self.assertEqual(result.returncode, 1)
        self.assertIn("already running", result.stderr)

    def test_stale_staging_from_a_killed_run_is_cleaned(self):
        self.publish("0.1.0")
        (self.opt / ".staging-dead/tree").mkdir(parents=True)
        self.install()
        self.assertEqual(list(self.opt.glob(".staging-*")), [])

    def test_refuses_to_run_with_too_little_disk(self):
        self.publish("0.1.0")
        layout = inst.Layout(self.env)
        args = mock.Mock(version=None, check=False)
        with mock.patch.dict(os.environ, self.env), mock.patch.object(inst, "free_bytes", return_value=1024):
            with self.assertRaisesRegex(inst.Failure, "Not enough free disk space"):
                inst.install(layout, sys.executable, args)
        self.assertFalse((self.opt / "current").exists())
        self.assertEqual(list(self.opt.glob(".staging-*")), [])


class UpgradeAndRollbackTests(InstallerCase):
    # Intent: "staged atomic upgrades", "previous-version rollback with database safeguards",
    # "downgrade protection", "interrupted updates", "require the app to close before switching".
    def test_upgrade_keeps_previous_backs_up_library_and_preserves_data(self):
        self.publish("0.1.0")
        self.install()
        self.make_library()
        before = {k: v for k, v in self.snapshot(self.library).items() if not k.startswith("library.sqlite3")}
        self.publish("0.2.0")
        result = self.install()
        self.assertEqual(self.current(), "versions/0.2.0")
        self.assertEqual(os.readlink(self.opt / "previous"), "versions/0.1.0")
        backups = list(self.library.glob("backups/*-before-0.2.0/library.sqlite3"))
        self.assertEqual(len(backups), 1)
        with sqlite3.connect(backups[0]) as db:
            self.assertGreater(db.execute("SELECT count(*) FROM lectures").fetchone()[0], 0)
        after = {k: v for k, v in self.snapshot(self.library).items()
                 if not k.startswith(("library.sqlite3", "backups"))}
        self.assertEqual(after, before)
        self.assertIn("Library backup", result.stdout)

    def test_only_current_and_previous_are_kept(self):
        for version in ("0.1.0", "0.2.0"):
            self.publish(version)
        self.publish("0.3.0")
        self.install("--version", "0.1.0")
        self.install("--version", "0.2.0")
        self.install("--version", "0.3.0")
        self.assertEqual(sorted(p.name for p in (self.opt / "versions").iterdir()), ["0.2.0", "0.3.0"])

    def test_a_release_that_cannot_start_leaves_the_working_version(self):
        self.publish("0.1.0")
        self.install()
        self.publish("0.2.1")
        result = self.run_installer("--version", "0.2.1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("failed its start-up check", result.stderr)
        self.assertEqual(self.current(), "versions/0.1.0")
        self.assertEqual(sorted(p.name for p in (self.opt / "versions").iterdir()), ["0.1.0"])
        self.assertEqual(list(self.opt.glob(".staging-*")), [])

    def test_older_release_is_not_installed_unless_requested(self):
        self.publish("0.1.0")
        self.publish("0.2.0")
        self.install("--version", "0.2.0")
        self.remove_release("v0.2.0")
        result = self.install()
        self.assertIn("newer than the latest release", result.stdout)
        self.assertEqual(self.current(), "versions/0.2.0")
        self.install("--version", "0.1.0")
        self.assertEqual(self.current(), "versions/0.1.0")

    def remove_release(self, tag):
        data = self.github.load("releases.json")
        data.pop(tag)
        self.save("releases.json", data)

    def test_explicit_downgrade_is_blocked_when_the_library_is_newer(self):
        self.publish("0.2.0")
        self.publish("0.3.0")
        self.install("--version", "0.3.0")
        self.make_library()
        with sqlite3.connect(self.library / "library.sqlite3") as db:
            db.execute("UPDATE library_meta SET value = ? WHERE key = 'data_format'", (str(DATA_FORMAT + 1),))
        self.refused_keep_version("0.2.0", "newer format")

    def refused_keep_version(self, version, text):
        before = (self.library / "library.sqlite3").read_bytes()
        result = self.run_installer("--version", version)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(text, result.stderr)
        self.assertEqual((self.library / "library.sqlite3").read_bytes(), before)

    def test_rollback_switches_back_without_touching_the_library(self):
        self.publish("0.1.0")
        self.publish("0.2.0")
        self.install("--version", "0.1.0")
        self.install()
        self.make_library()
        before = self.snapshot(self.library)
        self.install("--rollback")
        self.assertEqual(self.current(), "versions/0.1.0")
        self.assertEqual(os.readlink(self.opt / "previous"), "versions/0.2.0")
        self.assertEqual(self.snapshot(self.library), before)

    def test_rollback_is_blocked_when_the_library_format_is_newer(self):
        self.publish("0.2.0")
        self.publish("0.3.0")
        self.install("--version", "0.2.0")
        self.install("--version", "0.3.0")
        self.make_library()
        with sqlite3.connect(self.library / "library.sqlite3") as db:
            db.execute("UPDATE library_meta SET value = ? WHERE key = 'data_format'", (str(DATA_FORMAT + 1),))
        before = self.snapshot(self.library)
        result = self.run_installer("--rollback")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Rollback is blocked", result.stderr)
        self.assertEqual(self.current(), "versions/0.3.0")
        self.assertEqual(self.snapshot(self.library), before)

    def test_rollback_without_a_previous_version_is_refused(self):
        self.publish("0.1.0")
        self.install()
        result = self.run_installer("--rollback")
        self.assertEqual(result.returncode, 1)
        self.assertIn("no previous version", result.stderr)

    def test_an_open_app_blocks_switching_and_rollback(self):
        self.publish("0.1.0")
        self.publish("0.2.0")
        self.install("--version", "0.1.0")
        running = subprocess.Popen(["sleep", "60"], env={**os.environ, "LECTURE_ATLAS_INSTALL": str(self.opt)})
        self.addCleanup(running.kill)
        result = self.run_installer()
        self.assertEqual(result.returncode, 1)
        self.assertIn("is open", result.stderr)
        self.assertEqual(self.current(), "versions/0.1.0")
        self.assertEqual(self.run_installer("--uninstall").returncode, 1)
        running.kill()
        running.wait()
        self.install()


class UninstallTests(InstallerCase):
    # Intent: "uninstall preserving libraries, accounts, audio, notes, models and system packages".
    def test_removes_only_the_app_and_keeps_every_user_file(self):
        self.publish("0.1.0")
        self.install()
        self.make_library()
        (self.library / "audio").mkdir()
        (self.library / "audio/lecture.wav").write_bytes(b"RIFF fixture")
        unrelated = self.home / ".local/bin/other-tool"
        unrelated.write_text("keep me")
        before = self.snapshot(self.library)
        result = self.install("--uninstall")
        self.assertEqual(self.snapshot(self.library), before)
        self.assertEqual(unrelated.read_text(), "keep me")
        self.assertFalse(self.opt.exists())
        self.assertFalse((self.home / ".local/bin/lecture-atlas").exists())
        self.assertFalse((self.library.parent / "applications/lecture-atlas.desktop").exists())
        self.assertFalse((self.library.parent / "icons/hicolor/scalable/apps/lecture-atlas.svg").exists())
        self.assertIn("Left untouched", result.stdout)

    def test_modified_files_are_kept_and_reported(self):
        self.publish("0.1.0")
        self.install()
        launcher = self.home / ".local/bin/lecture-atlas"
        launcher.write_text(launcher.read_text() + "# my edit\n")
        readme = self.opt / "versions/0.1.0/README.md"
        readme.write_text("changed by hand")
        (self.opt / "versions/0.1.0/lecture_atlas/__pycache__").mkdir()
        (self.opt / "versions/0.1.0/lecture_atlas/__pycache__/x.pyc").write_bytes(b"cache")
        result = self.install("--uninstall")
        self.assertTrue(launcher.exists())
        self.assertEqual(readme.read_text(), "changed by hand")
        self.assertFalse((self.opt / "versions/0.1.0/lecture_atlas/__pycache__").exists())
        self.assertIn(str(launcher), result.stdout)
        self.assertIn(str(readme), result.stdout)

    def test_uninstall_when_nothing_is_installed(self):
        self.assertIn("not installed", self.install("--uninstall").stdout)


class ExtractionTests(unittest.TestCase):
    # Intent: "strict extraction ... reject unsafe paths, links, devices, duplicate names and
    # oversized archives".
    def setUp(self):
        self.rel = Releases.get()["0.1.0"]
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # One level down, so an escape lands in a folder no other program writes to.
        self.tmp = Path(tmp.name) / "work"
        self.tmp.mkdir()
        self.top = "lecture-atlas-0.1.0"
        with tarfile.open(self.rel["dir"] / archive.archive_name("0.1.0")) as tar:
            self.members = [(m, tar.extractfile(m).read()) for m in tar.getmembers()]

    def craft(self, mutate) -> Path:
        members = [(tarfile.TarInfo(m.name), data) for m, data in self.members]
        for info, (original, _data) in zip((i for i, _ in members), self.members):
            info.size, info.mode, info.mtime = original.size, original.mode, 0
        members = mutate(members)
        path = self.tmp / "crafted.tar.gz"
        with tarfile.open(path, "w:gz") as tar:
            for info, data in members:
                info.size = len(data) if info.isreg() else 0
                tar.addfile(info, io.BytesIO(data))
        return path

    def refuse(self, mutate, text):
        self.attempts = getattr(self, "attempts", 0) + 1
        dest = self.tmp / f"dest{self.attempts}"
        outside = self.snapshot_outside()
        with self.assertRaisesRegex(inst.Failure, text):
            inst.extract(self.craft(mutate), self.rel["manifest"], dest)
        self.assertEqual(self.snapshot_outside(), outside)

    def snapshot_outside(self):
        return sorted(str(p) for p in self.tmp.parent.glob("*") if p.is_file()) + \
            sorted(p.name for p in self.tmp.iterdir() if not p.name.startswith("dest") and p.name != "crafted.tar.gz")

    def member(self, info_name, typ=tarfile.SYMTYPE, link="/etc/passwd"):
        info = tarfile.TarInfo(info_name)
        info.type, info.linkname = typ, link
        return info

    def test_accepts_the_real_archive_and_only_its_files(self):
        dest = self.tmp / "dest"
        inst.extract(self.craft(lambda m: m), self.rel["manifest"], dest)
        listed = sorted(str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file())
        self.assertEqual(listed, sorted([f["path"] for f in self.rel["manifest"]["files"]] + ["MANIFEST.json"]))
        self.assertEqual(oct((dest / "setup-asr").stat().st_mode & 0o777), "0o755")

    def test_refuses_symlink_hardlink_and_device(self):
        for typ in (tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE, tarfile.DIRTYPE):
            with self.subTest(typ=typ):
                self.refuse(lambda m, t=typ: m + [(self.member(f"{self.top}/evil", t), b"")], "not a regular file")

    def test_refuses_traversal_absolute_and_odd_names(self):
        for name in (f"{self.top}/../escape", "/etc/passwd", f"{self.top}/a b", f"{self.top}//x", "other/x",
                     f"{self.top}/.hidden/../x"):
            with self.subTest(name=name):
                self.refuse(lambda m, n=name: m + [(self.member(n, tarfile.REGTYPE), b"x")], "Unsafe archive member")

    def test_refuses_duplicate_extra_and_missing_members(self):
        first = self.members[1][0].name
        self.refuse(lambda m: m + [(self.member(first, tarfile.REGTYPE), b"y")], "Duplicate")
        self.refuse(lambda m: m + [(self.member(f"{self.top}/extra.py", tarfile.REGTYPE), b"y")], "not in the manifest")
        self.refuse(lambda m: [x for x in m if not x[0].name.endswith("README.md")], "missing files")

    def test_refuses_changed_content_and_wrong_mode(self):
        def edit(members):
            return [(i, d + b"x" if i.name.endswith("README.md") else d) for i, d in members]
        self.refuse(edit, "does not match the manifest")

        def chmod(members):
            for info, _ in members:
                if info.name.endswith("setup-asr"):
                    info.mode = 0o644
            return members
        self.refuse(chmod, "unexpected file mode")

    def test_refuses_an_oversized_member(self):
        with mock.patch.object(inst, "MAX_FILE", 1000):
            self.refuse(lambda m: m, "too large")


class DependencyTests(unittest.TestCase):
    # Intent: the approved choice to offer missing packages and install them after confirmation, using
    # administrator access; "show the exact apt or pacman transaction, then elevate only the fixed package-manager
    # command"; declining, missing privileges or noninteractive input stops safely; check never elevates.
    def os_release(self, text):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "os-release"
        path.write_text(text)
        return inst.os_release(path)

    def fix(self, release, missing, mode="prompt", interactive=True, answer="y"):
        found = {name: name not in missing for name in inst.LABELS}
        later = {name: True for name in inst.LABELS}
        out = io.StringIO()
        with mock.patch.object(inst, "probe", side_effect=[found, later]), \
                mock.patch.object(inst, "elevate", return_value=0) as elevate, \
                mock.patch("builtins.input", return_value=answer) as asked, \
                mock.patch("sys.stdout", out):
            ok = inst.ensure_dependencies(sys.executable, mode, interactive, release)
        return ok, elevate, asked, out.getvalue()

    def test_distribution_mapping_matches_the_approved_package_names(self):
        cachy = self.os_release(CACHYOS_OS_RELEASE)
        ubuntu = self.os_release(UBUNTU_OS_RELEASE)
        self.assertEqual(inst.package_manager(cachy), "pacman")
        self.assertEqual(inst.package_manager(ubuntu), "apt")
        self.assertIsNone(inst.package_manager({"ID": "fedora"}))
        self.assertEqual(inst.install_command("pacman", ["gtk", "webkit"]),
                         ["pacman", "-S", "--needed", "gtk3", "webkit2gtk-4.1"])
        self.assertEqual(inst.install_command("apt", ["gi", "gstreamer"]),
                         ["apt-get", "install", "--no-install-recommends", "python3-gi", "gir1.2-gstreamer-1.0",
                          "gstreamer1.0-plugins-base", "gstreamer1.0-plugins-good"])

    def test_confirmed_command_is_shown_and_elevated_once(self):
        ok, elevate, asked, out = self.fix(self.os_release(UBUNTU_OS_RELEASE), ["webkit"])
        self.assertTrue(ok)
        elevate.assert_called_once_with(["apt-get", "install", "--no-install-recommends", "gir1.2-webkit2-4.1"])
        self.assertIn("sudo apt-get install --no-install-recommends gir1.2-webkit2-4.1", out)
        asked.assert_called_once()

    def test_declining_changes_nothing(self):
        ok, elevate, _asked, out = self.fix(self.os_release(CACHYOS_OS_RELEASE), ["gtk"], answer="n")
        self.assertFalse(ok)
        elevate.assert_not_called()
        self.assertIn("Declined", out)

    def test_no_terminal_stops_with_instructions(self):
        ok, elevate, asked, out = self.fix(self.os_release(CACHYOS_OS_RELEASE), ["gtk"], interactive=False)
        self.assertFalse(ok)
        elevate.assert_not_called()
        asked.assert_not_called()
        self.assertIn("sudo pacman -S --needed gtk3", out)

    def test_check_mode_never_elevates_or_asks(self):
        ok, elevate, asked, out = self.fix(self.os_release(UBUNTU_OS_RELEASE), ["gi"], mode="check")
        self.assertFalse(ok)
        elevate.assert_not_called()
        asked.assert_not_called()
        self.assertIn("Check only", out)

    def test_nothing_missing_needs_nothing(self):
        ok, elevate, asked, _out = self.fix(self.os_release(UBUNTU_OS_RELEASE), [])
        self.assertTrue(ok)
        elevate.assert_not_called()

    def test_unsupported_system_and_missing_fts5_get_instructions_only(self):
        ok, elevate, _asked, out = self.fix({"ID": "fedora"}, ["gtk"])
        self.assertFalse(ok)
        elevate.assert_not_called()
        self.assertIn("not supported for automatic setup", out)
        ok, elevate, _asked, out = self.fix(self.os_release(UBUNTU_OS_RELEASE), ["fts5"])
        self.assertFalse(ok)
        self.assertIn("FTS5", out)

    def test_failed_package_manager_leaves_things_as_they_are(self):
        found = {name: name != "gtk" for name in inst.LABELS}
        with mock.patch.object(inst, "probe", return_value=found), mock.patch.object(inst, "elevate", return_value=100), \
                mock.patch("builtins.input", return_value="y"), mock.patch("sys.stdout", io.StringIO()):
            self.assertFalse(inst.ensure_dependencies(sys.executable, "prompt", True,
                                                      self.os_release(CACHYOS_OS_RELEASE)))

    def test_elevation_runs_only_the_fixed_tool_with_a_clean_environment(self):
        calls = []
        with mock.patch.dict(os.environ, {"GH_TOKEN": "ghp_secret", "AWS_SECRET_ACCESS_KEY": "x"}), \
                mock.patch.object(inst.shutil, "which", side_effect=lambda n, path=None: f"/usr/bin/{n}"), \
                mock.patch.object(inst.subprocess, "run",
                                  side_effect=lambda argv, env=None: calls.append((argv, env)) or mock.Mock(returncode=0)):
            inst.elevate(["pacman", "-S", "--needed", "gtk3"])
        argv, env = calls[0]
        self.assertEqual(argv, ["/usr/bin/sudo", "--", "/usr/bin/pacman", "-S", "--needed", "gtk3"])
        self.assertTrue(set(env) <= {"PATH", "LANG", "TERM", "DEBIAN_FRONTEND"}, env)


class OptionalReportTests(unittest.TestCase):
    """Claude API keys are saved through the Secret 1 typelib, which Ubuntu does not install with the
    required packages, so the installer must say so instead of leaving a 'keyring not available' surprise."""

    def report(self, found: dict) -> str:
        with TemporaryDirectory() as tmp:
            fake = Path(tmp) / "python"
            fake.write_text("#!/bin/sh\necho '" + json.dumps(found) + "'\n")
            fake.chmod(0o755)
            out = io.StringIO()
            with mock.patch("sys.stdout", out):
                inst.optional_report(str(fake))
        return out.getvalue()

    def test_missing_secret_typelib_is_named_for_both_distributions(self):
        text = self.report({"ffmpeg": True, "cryptography": True, "secret": False})
        self.assertIn("gir1.2-secret-1", text)
        self.assertIn("libsecret", text)

    def test_present_secret_typelib_is_silent(self):
        self.assertEqual(self.report({"ffmpeg": True, "cryptography": True, "secret": True}), "")

    def test_real_probe_reports_the_secret_key(self):
        out = subprocess.run([sys.executable, "-I", "-c", inst.OPTIONAL_PROBE], capture_output=True, text=True)
        self.assertIn("secret", json.loads(out.stdout))


class BootstrapCommandTests(unittest.TestCase):
    # Intent: the user's words "the curl installation doesn't need the sha checking. Just a single line curl
    # installation command is needed", and "download over HTTPS without gh or any sign-in". The printed
    # command runs with the real sh and curl against the loopback stand-in for GitHub.
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        (self.repo / "install.py").write_text("import sys\nprint('installer ran', sys.argv[1:])\n")
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "installer")
        self.commit = head(self.repo)
        self.served = self.tmp / "github/raw" / self.commit / "install.py"
        self.served.parent.mkdir(parents=True)
        shutil.copy(self.repo / "install.py", self.served)
        self.github = GitHub(self.tmp / "github").__enter__()
        self.addCleanup(self.github.__exit__)
        bindir = self.tmp / "bin"
        bindir.mkdir()
        for name in ("curl",):
            (bindir / name).symlink_to(shutil.which(name))
        self.env = {"PATH": str(bindir), "HOME": str(self.tmp), "GH_TOKEN": "ghp_secret", **self.github.env()}

    def run_command(self, args=""):
        text = bootstrap_command.command(self.repo, self.commit, args=args)
        return subprocess.run(["/bin/sh", "-c", text], capture_output=True, text=True, env=self.env), text

    def test_command_is_one_line_pinned_to_the_reviewed_commit(self):
        _result, text = self.run_command()
        self.assertEqual(len(text.splitlines()), 1)
        self.assertIn(f"https://raw.githubusercontent.com/ashin-15/lecture-atlas/{self.commit}/install.py", text)
        self.assertNotIn("sha256sum", text)

    def test_downloaded_installer_runs_with_no_github_cli_and_no_credential(self):
        result, _text = self.run_command(" --check")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("installer ran ['--check']", result.stdout)
        [(host, path, headers)] = self.github.requests
        self.assertEqual((host, path), ("raw.githubusercontent.com",
                                        f"/ashin-15/lecture-atlas/{self.commit}/install.py"))
        self.assertNotIn("authorization", headers)

    def test_a_redirect_is_not_followed(self):
        path = f"/ashin-15/lecture-atlas/{self.commit}/install.py"
        self.github.replies["raw.githubusercontent.com", path] = (
            302, {"Location": f"https://raw.githubusercontent.com{path}?elsewhere"}, b"")
        result, _text = self.run_command()
        self.assertEqual([asked for _host, asked, _headers in self.github.requests], [path])
        self.assertNotIn("installer ran", result.stdout)

    def test_a_missing_download_runs_nothing_not_even_an_older_copy(self):
        older = self.tmp / ".cache/lecture-atlas-install.py"
        older.parent.mkdir()
        shutil.copy(self.served, older)
        self.served.unlink()
        result, _text = self.run_command()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("installer ran", result.stdout)

    def test_a_cut_off_download_runs_nothing(self):
        # What arrives is itself a runnable script, so only curl's failure can keep it from running.
        body = self.served.read_bytes()
        self.github.replies["raw.githubusercontent.com", f"/ashin-15/lecture-atlas/{self.commit}/install.py"] = (
            200, {"Content-Length": str(len(body) + 100)}, body)
        result, _text = self.run_command()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("installer ran", result.stdout)

    def test_rejects_malformed_commit_and_arguments(self):
        with self.assertRaises(SystemExit):
            bootstrap_command.command(self.repo, "main")
        with self.assertRaises(SystemExit):
            bootstrap_command.command(self.repo, self.commit, args="; rm -rf ~")
        with self.assertRaises(SystemExit):
            bootstrap_command.command(self.repo, "0" * 40)


if __name__ == "__main__":
    unittest.main()
