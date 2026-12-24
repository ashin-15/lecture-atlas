"""Release tooling checks for the approved plan: reproducible model-free archive, version
consistency guard, workflow policy, and refusal of bad versions, missing assets, reused tags,
untrusted writes and unapproved publication. Real files and a real git repository in a temp
folder; the GitHub CLI is a recording stand-in, so nothing is published or authenticated."""

import copy
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import archive  # noqa: E402
import release  # noqa: E402
import versions  # noqa: E402
import workflows  # noqa: E402

import yaml  # noqa: E402

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
    "GIT_AUTHOR_DATE": "2026-01-02T03:04:05+00:00",
    "GIT_COMMITTER_DATE": "2026-01-02T03:04:05+00:00",
}
COPIED = ("CHANGELOG.md", "README.md", "pyproject.toml", "setup-asr", "lecture_atlas", ".github")
VERSION = versions.read_versions(ROOT)["pyproject.toml"]


def git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, env=GIT_ENV)


def make_repo(dest: Path) -> Path:
    """A throwaway git repository holding the real shipped files."""
    dest.mkdir()
    for name in COPIED:
        source = ROOT / name
        if source.is_dir():
            shutil.copytree(source, dest / name, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copy2(source, dest / name)
    shutil.copytree(ROOT / "tools", dest / "tools", ignore=shutil.ignore_patterns("__pycache__"))
    git(dest, "init", "-q", "-b", "main")
    git(dest, "add", "-A")
    git(dest, "commit", "-q", "-m", "fixture")
    return dest


def commit_all(root: Path):
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "change")


class TempCase(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = make_repo(self.tmp / "repo")


class ArchiveTests(TempCase):
    # Intent: "reproducible Linux app archive" with an allowlist and no weights.
    def test_two_builds_are_byte_identical_and_complete(self):
        first = self.tmp / "a"
        archive.build(self.repo, first, VERSION)
        second_repo = self.tmp / "copy"
        shutil.copytree(self.repo, second_repo)
        os.utime(second_repo / "README.md", (1, 1))  # a different file clock must not matter
        archive.build(second_repo, self.tmp / "b", VERSION)
        for name in (archive.archive_name(VERSION), "MANIFEST.json", "SHA256SUMS"):
            self.assertEqual((first / name).read_bytes(), (self.tmp / "b" / name).read_bytes(), name)
        archive.verify_assets(first, VERSION)
        raw = (first / archive.archive_name(VERSION)).read_bytes()
        self.assertEqual(raw[4:8], b"\0\0\0\0", "the gzip header must not carry a build time")
        with tarfile.open(first / archive.archive_name(VERSION)) as tar:
            names = [m.name for m in tar.getmembers()]
            self.assertEqual({m.mtime for m in tar.getmembers()}, {1767323045})
            self.assertEqual({(m.uid, m.gid) for m in tar.getmembers()}, {(0, 0)})
        top = f"lecture-atlas-{VERSION}/"
        self.assertEqual(names, sorted(names))
        self.assertIn(top + "lecture_atlas/samples/history.wav", names)
        self.assertIn(top + "MANIFEST.json", names)
        self.assertFalse([n for n in names if "/tests/" in n or "/.github/" in n or "/tools/" in n])
        modes = {m["path"]: m["mode"] for m in json.loads((first / "MANIFEST.json").read_text())["files"]}
        self.assertEqual(modes["setup-asr"], "0755")
        self.assertEqual(modes["lecture_atlas/__main__.py"], "0644")

    def test_refuses_dirty_tree_weights_oversize_and_missing_files(self):
        out = self.tmp / "out"
        (self.repo / "README.md").write_text("changed\n")
        with self.assertRaisesRegex(archive.ArchiveError, "not clean"):
            archive.build(self.repo, out, VERSION)
        git(self.repo, "checkout", "README.md")

        weights = self.repo / "lecture_atlas/gemma.gguf"
        weights.write_bytes(b"GGUF")
        commit_all(self.repo)
        with self.assertRaisesRegex(archive.ArchiveError, "allowed file type"):
            archive.build(self.repo, out, VERSION)
        git(self.repo, "rm", "-q", "-f", "lecture_atlas/gemma.gguf")

        big = self.repo / "lecture_atlas/samples/big.wav"
        big.write_bytes(b"\0" * (archive.MAX_FILE + 1))
        commit_all(self.repo)
        with self.assertRaisesRegex(archive.ArchiveError, "limit"):
            archive.build(self.repo, out, VERSION)
        git(self.repo, "rm", "-q", "-f", "lecture_atlas/samples/big.wav")

        git(self.repo, "rm", "-q", "lecture_atlas/samples/math.wav")
        git(self.repo, "commit", "-q", "-m", "drop")
        with self.assertRaisesRegex(archive.ArchiveError, "math.wav"):
            archive.build(self.repo, out, VERSION)
        self.assertFalse((out / archive.archive_name(VERSION)).exists())

    def test_extract_refuses_escaping_paths_and_links(self):
        for member in ("../evil", "/abs", "top/../../evil", "other/file"):
            with self.subTest(member=member):
                path = self.tmp / "bad.tar.gz"
                with tarfile.open(path, "w:gz") as tar:
                    for name in ("top/ok", member):
                        info = tarfile.TarInfo(name)
                        info.size = 1
                        tar.addfile(info, io.BytesIO(b"x"))
                with self.assertRaises(archive.ArchiveError):
                    archive.extract(path, self.tmp / "dest")
                self.assertFalse((self.tmp / "evil").exists())
        link = self.tmp / "link.tar.gz"
        with tarfile.open(link, "w:gz") as tar:
            info = tarfile.TarInfo("top/l")
            info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
            tar.addfile(info)
        with self.assertRaises(archive.ArchiveError):
            archive.extract(link, self.tmp / "dest2")

    def test_verify_assets_rejects_missing_and_altered_assets(self):
        assets = self.tmp / "dist"
        archive.build(self.repo, assets, VERSION)
        for name in (archive.archive_name(VERSION), "MANIFEST.json", "SHA256SUMS"):
            with self.subTest(missing=name):
                broken = self.tmp / f"no-{name}"
                shutil.copytree(assets, broken)
                (broken / name).unlink()
                with self.assertRaisesRegex(archive.ArchiveError, "missing release asset"):
                    archive.verify_assets(broken, VERSION)
        altered = self.tmp / "altered"
        shutil.copytree(assets, altered)
        (altered / archive.archive_name(VERSION)).write_bytes(b"not an archive")
        with self.assertRaisesRegex(archive.ArchiveError, "does not match SHA256SUMS"):
            archive.verify_assets(altered, VERSION)
        with self.assertRaisesRegex(archive.ArchiveError, "missing release asset"):
            archive.verify_assets(assets, "9.9.9")


class VersionTests(TempCase):
    # Intent: "version consistency guard"; "vX.Y.Z tags match both metadata locations and changelog";
    # patch for fixes, minor for features and flagged pre-1.0 breaks, major for breaks after 1.0.
    def set_versions(self, pyproject=None, init=None, changelog=None):
        if pyproject:
            path = self.repo / "pyproject.toml"
            path.write_text(re.sub(r'^version = ".*"', f'version = "{pyproject}"', path.read_text(), flags=re.M))
        if init:
            path = self.repo / "lecture_atlas/__init__.py"
            path.write_text(re.sub(r'__version__ = ".*"', f'__version__ = "{init}"', path.read_text()))
        if changelog is not None:
            (self.repo / "CHANGELOG.md").write_text(changelog)

    def test_real_metadata_agrees_and_matching_tag_passes(self):
        self.assertEqual(versions.check_versions(ROOT), [])
        self.assertEqual(versions.check_versions(ROOT, f"v{VERSION}"), [])

    def test_rejects_incorrect_versions(self):
        cases = {
            "pyproject differs": dict(pyproject="0.1.1"),
            "package differs": dict(init="0.2.0"),
            "not semver": dict(pyproject="1.0", init="1.0"),
            "no changelog entry": dict(pyproject="0.1.1", init="0.1.1"),
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                shutil.rmtree(self.repo)
                self.repo = make_repo(self.tmp / f"r-{name.replace(' ', '-')}")
                self.set_versions(**kwargs)
                self.assertTrue(versions.check_versions(self.repo), name)
        self.assertTrue(versions.check_versions(ROOT, f"v{VERSION}.1"))
        self.assertTrue(versions.check_versions(ROOT, VERSION))

    def changelog(self, new, new_body, old="0.1.0", old_body="### Added\n\n- First.\n"):
        return (
            f"# Changelog\n\n## [{new}] - Unreleased\n\n{new_body}\n"
            f"## [{old}] - 2026-01-01\n\n{old_body}"
        )

    def test_bump_rules_follow_the_change_kind(self):
        ok = [
            ("0.1.1", "### Fixed\n\n- A fix.\n"),
            ("0.2.0", "### Added\n\n- A feature.\n"),
            ("0.2.0", "### Breaking\n\n- A pre-1.0 break.\n"),
        ]
        bad = [
            ("0.1.0", "### Fixed\n\n- Same version.\n"),
            ("0.0.9", "### Fixed\n\n- Downgrade.\n"),
            ("0.1.1", "### Added\n\n- A feature on a patch.\n"),
            ("0.1.1", "### Breaking\n\n- A break on a patch.\n"),
        ]
        for version, body in ok + bad:
            with self.subTest(version=version, body=body[:12]):
                self.set_versions(pyproject=version, init=version, changelog=self.changelog(version, body))
                errors = versions.check_versions(self.repo)
                self.assertEqual(not errors, (version, body) in ok, errors)
        self.set_versions(
            pyproject="1.1.0", init="1.1.0",
            changelog=self.changelog("1.1.0", "### Breaking\n\n- Post-1.0 break.\n", old="1.0.0"),
        )
        self.assertIn("major", " ".join(versions.check_versions(self.repo)))


class WorkflowTests(unittest.TestCase):
    # Intent: pin actions, contents read, separate authorized publisher, timeouts, short retention,
    # no automatic release, never run proposed code with write access.
    def docs(self):
        return {
            p.name: yaml.safe_load(p.read_text())
            for p in (ROOT / ".github/workflows").glob("*.yml")
        }

    def test_real_workflows_pass_and_release_is_manual_with_a_gated_publisher(self):
        self.assertEqual(workflows.check_all(ROOT), [])
        docs = self.docs()
        self.assertEqual(set(docs["release.yml"]["on"] if "on" in docs["release.yml"] else docs["release.yml"][True]), {"workflow_dispatch"})
        jobs = docs["release.yml"]["jobs"]
        self.assertEqual([j for j, v in jobs.items() if v.get("permissions")], ["publish"])
        self.assertEqual(jobs["publish"]["environment"], "release")

    def test_rejects_unsafe_workflows(self):
        ci, rel = self.docs()["ci.yml"], self.docs()["release.yml"]

        def mutate(doc, edit):
            doc = copy.deepcopy(doc)
            edit(doc)
            return doc

        def step(doc, job="checks", index=0):
            return doc["jobs"][job]["steps"][index]

        cases = {
            "unpinned action": ("ci.yml", mutate(ci, lambda d: step(d).update(uses="actions/checkout@v4"))),
            "branch-pinned action": ("ci.yml", mutate(ci, lambda d: step(d).update(uses="actions/checkout@main"))),
            "pull_request_target": ("ci.yml", mutate(ci, lambda d: d.__setitem__("on", {"pull_request_target": None}))),
            "workflow_run": ("ci.yml", mutate(ci, lambda d: d.__setitem__("on", {"workflow_run": {}}))),
            "broad permissions": ("ci.yml", mutate(ci, lambda d: d.__setitem__("permissions", "write-all"))),
            "write in a check job": ("ci.yml", mutate(ci, lambda d: d["jobs"]["checks"].__setitem__("permissions", {"contents": "write"}))),
            "no timeout": ("ci.yml", mutate(ci, lambda d: d["jobs"]["checks"].pop("timeout-minutes"))),
            "floating runner": ("ci.yml", mutate(ci, lambda d: d["jobs"]["checks"].__setitem__("runs-on", "ubuntu-latest"))),
            "credentials persisted": ("ci.yml", mutate(ci, lambda d: step(d)["with"].__setitem__("persist-credentials", True))),
            "long retention": ("ci.yml", mutate(ci, lambda d: step(d, index=3)["with"].__setitem__("retention-days", 90))),
            "script injection": ("ci.yml", mutate(ci, lambda d: step(d, index=2).__setitem__("run", "echo ${{ github.event.pull_request.title }}"))),
            "secrets in checks": ("ci.yml", mutate(ci, lambda d: step(d, index=2)["env"].__setitem__("T", "${{ secrets.TOKEN }}"))),
            "release on push": ("release.yml", mutate(rel, lambda d: d.__setitem__("on", {"push": {"tags": ["v*"]}}))),
            "release on dispatch and push": ("release.yml", mutate(rel, lambda d: d.__setitem__("on", {"workflow_dispatch": None, "push": None}))),
            "publisher without approval gate": ("release.yml", mutate(rel, lambda d: d["jobs"]["publish"].pop("environment"))),
            "publisher without needs": ("release.yml", mutate(rel, lambda d: d["jobs"]["publish"].pop("needs"))),
            "verify job can write": ("release.yml", mutate(rel, lambda d: d["jobs"]["verify"].__setitem__("permissions", {"contents": "write"}))),
        }
        for name, (file, doc) in cases.items():
            with self.subTest(name):
                self.assertTrue(workflows.check_workflow(file, doc), name)


class FakeGh:
    """GitHub stand-in with release state; records every call so tests can prove no write happened."""

    WRITES = ("release create", "release edit")

    def __init__(self, tags=(), mutable=False, tamper=False, tag_error=None, commit="c" * 40):
        self.tags, self.calls, self.assets, self.draft = set(tags), [], {}, None
        self.mutable, self.tamper, self.tag_error, self.commit = mutable, tamper, tag_error, commit

    @property
    def writes(self):
        return [c for c in self.calls if " ".join(c[:2]) in self.WRITES]

    def __call__(self, args):
        self.calls.append(args)
        if args[0] == "api" and "/git/ref/tags/" in args[1]:
            tag = args[1].rsplit("/", 1)[1]
            if self.tag_error:
                return 1, "", self.tag_error
            if tag in self.tags:
                return 0, json.dumps({"object": {"sha": self.commit}}), ""
            return 1, "", "gh: Not Found (HTTP 404)"
        if args[:2] == ["release", "create"]:
            self.tag = args[2]
            self.assets = {Path(a).name: Path(a).read_bytes() for a in args[3 : args.index("--repo")]}
            self.draft = True
            self.target = args[args.index("--target") + 1]
            return 0, "", ""
        if args[:2] == ["release", "edit"]:
            self.draft = False
            self.tags.add(self.tag)
            self.commit = self.target
            return 0, "", ""
        if args[0] == "api" and "/releases/tags/" in args[1]:
            return 0, json.dumps({"draft": bool(self.draft), "immutable": not self.mutable}), ""
        if args[:2] == ["release", "download"]:
            directory = Path(args[args.index("--dir") + 1])
            for name, data in self.assets.items():
                if self.tamper and name.endswith(".tar.gz"):
                    data = data + b"x"
                (directory / name).write_bytes(data)
            return 0, "", ""
        raise AssertionError(f"unexpected gh call {args}")


class ReleaseTests(TempCase):
    # Intent: prove rejection of incorrect versions, missing assets, reused tags, untrusted writes
    # and publication without approval; rehearse without publishing.
    def setUp(self):
        super().setUp()
        changelog = self.repo / "CHANGELOG.md"
        changelog.write_text(changelog.read_text().replace("- Unreleased", "- 2026-01-03"))
        commit_all(self.repo)
        self.assets = self.tmp / "dist"
        archive.build(self.repo, self.assets, VERSION)
        self.digest = archive.verify_assets(self.assets, VERSION)[0]
        self.args = dict(
            root=self.repo, version=VERSION, assets=self.assets,
            event="workflow_dispatch", ref="refs/heads/main", repo="example/lecture-atlas",
        )

    def preflight(self, gh, **override):
        return release.preflight(gh=gh, **{**self.args, **override})

    def test_rehearsal_passes_guards_and_never_writes(self):
        gh = FakeGh()
        digest, manifest = self.preflight(gh)
        self.assertEqual(digest, self.digest)
        self.assertEqual(gh.writes, [])

    def test_publication_is_refused_without_approval_and_writes_nothing(self):
        cases = {
            "no approval": ("", True),
            "malformed approval": ("abc", True),
            "approval for other bytes": ("0" * 64, True),
            "immutability unconfirmed": (self.digest, False),
        }
        for name, (approved, immutable) in cases.items():
            with self.subTest(name):
                gh = FakeGh()
                with self.assertRaises(release.Refused):
                    release.publish(approved_sha256=approved, immutability_confirmed=immutable, gh=gh, **self.args)
                self.assertEqual(gh.writes, [], name)

    def test_unreleased_changelog_blocks_publication(self):
        gh = FakeGh()
        path = self.repo / "CHANGELOG.md"
        path.write_text(path.read_text().replace("- 2026-01-03", "- Unreleased"))
        with self.assertRaisesRegex(release.Refused, "Unreleased"):
            release.publish(approved_sha256=self.digest, immutability_confirmed=True, gh=gh, **self.args)
        self.assertEqual(gh.writes, [])

    def test_untrusted_events_and_refs_are_refused(self):
        for override in (
            dict(event="pull_request"), dict(event="push"), dict(event="pull_request_target"),
            dict(ref="refs/pull/7/merge"), dict(ref="refs/heads/feature"), dict(ref="refs/tags/v0.1.0"),
        ):
            with self.subTest(override):
                gh = FakeGh()
                with self.assertRaises(release.Refused):
                    release.publish(approved_sha256=self.digest, immutability_confirmed=True, gh=gh, **{**self.args, **override})
                self.assertEqual(gh.calls, [])

    def test_incorrect_version_is_refused(self):
        for version in ("9.9.9", "0.1", "v0.1.0"):
            with self.subTest(version):
                with self.assertRaises(release.Refused):
                    self.preflight(FakeGh(), version=version)

    def test_missing_asset_is_refused(self):
        (self.assets / "SHA256SUMS").unlink()
        with self.assertRaisesRegex(release.Refused, "SHA256SUMS"):
            self.preflight(FakeGh())

    def test_reused_or_unverifiable_tag_is_refused(self):
        with self.assertRaisesRegex(release.Refused, "already exists"):
            self.preflight(FakeGh(tags={f"v{VERSION}"}))
        with self.assertRaisesRegex(release.Refused, "cannot verify"):
            self.preflight(FakeGh(tag_error="gh: HTTP 502"))

    def test_approved_publication_publishes_exactly_the_tested_bytes(self):
        digest, manifest = archive.verify_assets(self.assets, VERSION)
        gh = FakeGh()
        got = release.publish(approved_sha256=digest, immutability_confirmed=True, gh=gh, **self.args)
        self.assertEqual(got, digest)
        self.assertEqual([c[1] for c in gh.writes], ["create", "edit"])
        create = gh.writes[0]
        self.assertIn("--draft", create)
        self.assertEqual(create[create.index("--target") + 1], manifest["commit"])
        self.assertEqual(hashlib.sha256(gh.assets[archive.archive_name(VERSION)]).hexdigest(), digest)
        # A second attempt for the same version is a reused tag.
        with self.assertRaisesRegex(release.Refused, "already exists"):
            release.publish(approved_sha256=digest, immutability_confirmed=True, gh=gh, **self.args)

    def test_post_publication_verification_rejects_tampering_and_mutable_releases(self):
        gh = FakeGh(commit="d" * 40)
        gh.tag, gh.target, gh.draft = f"v{VERSION}", "d" * 40, False
        gh.tags.add(gh.tag)
        gh.assets = {n.name: n.read_bytes() for n in self.assets.iterdir()}
        release.verify_published(VERSION, "example/lecture-atlas", self.digest, "d" * 40, gh)
        for name, bad, commit, digest in (
            ("tampered", FakeGh(tamper=True), "d" * 40, self.digest),
            ("mutable", FakeGh(mutable=True), "d" * 40, self.digest),
            ("wrong commit", FakeGh(), "e" * 40, self.digest),
            ("other bytes", FakeGh(), "d" * 40, "0" * 64),
        ):
            with self.subTest(name):
                bad.tag, bad.target, bad.draft, bad.commit = f"v{VERSION}", "d" * 40, False, "d" * 40
                bad.tags.add(bad.tag)
                bad.assets = dict(gh.assets)
                with self.assertRaises((release.Refused, archive.ArchiveError)):
                    release.verify_published(VERSION, "example/lecture-atlas", digest, commit, bad)

    def test_rehearsal_script_end_to_end_with_recording_gh(self):
        log = self.tmp / "gh.log"
        env = {**os.environ, "FAKE_GH_LOG": str(log), "PATH": f"{ROOT / 'tests/standin'}:{os.environ['PATH']}"}
        common = [
            sys.executable, str(ROOT / "tools/release.py"), "--version", VERSION,
        ]
        argv = ["--repo", "example/lecture-atlas", "--assets", str(self.assets),
                "--event", "workflow_dispatch", "--ref", "refs/heads/main"]
        ok = subprocess.run([*common[:2], "preflight", *common[2:], *argv], env=env, capture_output=True, text=True)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn(self.digest, ok.stdout)
        refused = subprocess.run([*common[:2], "publish", *common[2:], *argv], env=env, capture_output=True, text=True)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("approved archive sha256", refused.stderr)
        reused = subprocess.run(
            [*common[:2], "preflight", *common[2:], *argv],
            env={**env, "FAKE_GH_TAGS": f"v{VERSION}"}, capture_output=True, text=True,
        )
        self.assertEqual(reused.returncode, 1)
        self.assertIn("already exists", reused.stderr)
        self.assertNotRegex(log.read_text(), r"(?m)^release ")


if __name__ == "__main__":
    unittest.main()
