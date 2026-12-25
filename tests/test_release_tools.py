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
COPIED = ("LICENSE", "README.md", "setup-asr", "lecture_atlas", ".github")
# Real metadata for the checks of the repository itself; a fixed fixture version for everything
# else, so a real release bump or dated changelog cannot change what these tests mean.
VERSION = versions.read_versions(ROOT)["pyproject.toml"]
FIXVER = "0.3.0"
FIXTURE_CHANGELOG = """# Changelog

## [Unreleased]

- Pending work that belongs to no release.

## [0.3.0] - 2026-01-03

### Added

- Fixture feature.

## [0.2.0] - 2026-01-02

### Added

- Earlier fixture feature.
"""
REPO = "example/lecture-atlas"
ARCHIVE = archive.archive_name(FIXVER)


def git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, env=GIT_ENV)


def head(root) -> str:
    return subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()


def make_repo(dest: Path) -> Path:
    """A throwaway git repository holding the real shipped files under fixed fixture metadata."""
    dest.mkdir()
    for name in COPIED:
        source = ROOT / name
        if source.is_dir():
            shutil.copytree(source, dest / name, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copy2(source, dest / name)
    shutil.copytree(ROOT / "tools", dest / "tools", ignore=shutil.ignore_patterns("__pycache__"))
    pyproject = (ROOT / "pyproject.toml").read_text()
    (dest / "pyproject.toml").write_text(pyproject.replace(f'version = "{VERSION}"', f'version = "{FIXVER}"'))
    init = (dest / "lecture_atlas/__init__.py")
    init.write_text(init.read_text().replace(f'"{VERSION}"', f'"{FIXVER}"'))
    (dest / "CHANGELOG.md").write_text(FIXTURE_CHANGELOG)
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
    # Intent: "reproducible Linux app archive" with an allowlist and no weights; the approved
    # linux-x86_64 asset contract with an external manifest describing the finished archive.
    def test_two_builds_are_byte_identical_and_complete(self):
        first = self.tmp / "a"
        archive.build(self.repo, first, FIXVER)
        second_repo = self.tmp / "copy"
        shutil.copytree(self.repo, second_repo)
        os.utime(second_repo / "README.md", (1, 1))  # a different file clock must not matter
        archive.build(second_repo, self.tmp / "b", FIXVER)
        for name in (ARCHIVE, "MANIFEST.json", "SHA256SUMS"):
            self.assertEqual((first / name).read_bytes(), (self.tmp / "b" / name).read_bytes(), name)
        self.assertEqual(ARCHIVE, "lecture-atlas-0.3.0-linux-x86_64.tar.gz")
        digest, manifest = archive.verify_assets(first, FIXVER)
        raw = (first / ARCHIVE).read_bytes()
        self.assertEqual(raw[4:8], b"\0\0\0\0", "the gzip header must not carry a build time")
        self.assertEqual(manifest["archive"], {"name": ARCHIVE, "size": len(raw), "sha256": digest})
        self.assertEqual(manifest["target"], "linux-x86_64")
        with tarfile.open(first / ARCHIVE) as tar:
            names = [m.name for m in tar.getmembers()]
            self.assertEqual({m.mtime for m in tar.getmembers()}, {1767323045})
            self.assertEqual({(m.uid, m.gid) for m in tar.getmembers()}, {(0, 0)})
        top = f"lecture-atlas-{FIXVER}/"
        self.assertEqual(names, sorted(names))
        self.assertIn(top + "lecture_atlas/samples/history.wav", names)
        self.assertIn(top + "MANIFEST.json", names)
        self.assertFalse([n for n in names if "/tests/" in n or "/.github/" in n or "/tools/" in n])
        modes = {m["path"]: m["mode"] for m in manifest["files"]}
        self.assertEqual(modes["setup-asr"], "0755")
        self.assertEqual(modes["lecture_atlas/__main__.py"], "0644")

    def refused(self, pattern, **changes):
        out = self.tmp / "out"
        with self.assertRaisesRegex(archive.ArchiveError, pattern):
            archive.build(self.repo, out, FIXVER)
        self.assertFalse((out / ARCHIVE).exists())

    def test_refuses_dirty_tree(self):
        (self.repo / "README.md").write_text("changed\n")
        self.refused("not clean")

    def test_refuses_unlisted_files_under_the_app_folder(self):
        # A weight, a credential and a personal recording must not ride along.
        for rel, data in (
            ("lecture_atlas/gemma.gguf", b"GGUF"),
            ("lecture_atlas/token.json", b"{}"),
            ("lecture_atlas/samples/personal.wav", b"RIFF"),
            ("lecture_atlas/web/secret.js", b"x"),
            ("lecture_atlas/sub/extra.py", b"x"),
        ):
            with self.subTest(rel):
                path = self.repo / rel
                path.parent.mkdir(exist_ok=True)
                path.write_bytes(data)
                commit_all(self.repo)
                self.refused("not an allowed file")
                git(self.repo, "rm", "-q", "-f", rel)
                git(self.repo, "commit", "-q", "-m", "drop")

    def test_refuses_oversize_missing_and_wrong_mode_files(self):
        (self.repo / "lecture_atlas/big.py").write_bytes(b"#" * (archive.MAX_FILE + 1))
        commit_all(self.repo)
        self.refused("limit")
        git(self.repo, "rm", "-q", "-f", "lecture_atlas/big.py")
        git(self.repo, "commit", "-q", "-m", "drop")
        os.chmod(self.repo / "setup-asr", 0o644)
        git(self.repo, "update-index", "--chmod=-x", "setup-asr")
        git(self.repo, "commit", "-q", "-m", "mode")
        self.refused("setup-asr must be a regular file with mode 755")
        os.chmod(self.repo / "setup-asr", 0o755)
        git(self.repo, "update-index", "--chmod=+x", "setup-asr")
        git(self.repo, "commit", "-q", "-m", "mode back")
        git(self.repo, "rm", "-q", "lecture_atlas/samples/math.wav")
        git(self.repo, "commit", "-q", "-m", "drop")
        self.refused("math.wav")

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
        archive.build(self.repo, assets, FIXVER)
        for name in (ARCHIVE, "MANIFEST.json", "SHA256SUMS"):
            with self.subTest(missing=name):
                broken = self.tmp / f"no-{name}"
                shutil.copytree(assets, broken)
                (broken / name).unlink()
                with self.assertRaisesRegex(archive.ArchiveError, "missing release asset"):
                    archive.verify_assets(broken, FIXVER)
        altered = self.tmp / "altered"
        shutil.copytree(assets, altered)
        (altered / ARCHIVE).write_bytes(b"not an archive")
        with self.assertRaisesRegex(archive.ArchiveError, "does not match SHA256SUMS"):
            archive.verify_assets(altered, FIXVER)
        with self.assertRaisesRegex(archive.ArchiveError, "missing release asset"):
            archive.verify_assets(assets, "9.9.9")

    def test_verify_assets_rejects_a_manifest_that_describes_other_bytes(self):
        assets = self.tmp / "dist"
        archive.build(self.repo, assets, FIXVER)
        manifest = json.loads((assets / "MANIFEST.json").read_text())
        manifest["archive"]["sha256"] = "0" * 64
        (assets / "MANIFEST.json").write_text(json.dumps(manifest))
        digest = hashlib.sha256((assets / "MANIFEST.json").read_bytes()).hexdigest()
        lines = (assets / "SHA256SUMS").read_text().splitlines()
        (assets / "SHA256SUMS").write_text(f"{lines[0]}\n{digest}  MANIFEST.json\n")
        with self.assertRaisesRegex(archive.ArchiveError, "does not describe this archive"):
            archive.verify_assets(assets, FIXVER)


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
        self.assertEqual(versions.check_versions(self.repo, f"v{FIXVER}"), [])

    def test_rejects_incorrect_versions(self):
        cases = {
            "pyproject differs": dict(pyproject="0.3.1"),
            "package differs": dict(init="0.4.0"),
            "not semver": dict(pyproject="1.0", init="1.0"),
            "no changelog entry": dict(pyproject="0.3.1", init="0.3.1"),
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                self.set_versions(**kwargs)
                self.assertTrue(versions.check_versions(self.repo), name)
                git(self.repo, "checkout", "-q", ".")
        self.assertTrue(versions.check_versions(self.repo, f"v{FIXVER}.1"))
        self.assertTrue(versions.check_versions(self.repo, FIXVER))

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

    def test_pending_notes_are_not_a_release_entry(self):
        sections = versions.changelog_sections((self.repo / "CHANGELOG.md").read_text())
        self.assertEqual([s[0] for s in sections], [FIXVER, "0.2.0"])
        self.assertNotIn("Pending work", versions.release_notes(self.repo, FIXVER))
        # Even placed between releases, pending notes stay out of the entry above them.
        text = (self.repo / "CHANGELOG.md").read_text()
        moved = text.replace("## [0.2.0]", "## [Unreleased]\n\n- Misplaced pending note.\n\n## [0.2.0]")
        self.assertNotIn("Misplaced", versions.release_notes_from(moved, FIXVER))


CLAUSES = (
    ("a digest", "inputs.approved_sha256 != ''"),
    ("manual dispatch", "github.event_name == 'workflow_dispatch'"),
    ("main only", "github.ref == 'refs/heads/main'"),
    ("protection confirmation", "vars.RELEASE_ENVIRONMENTS_PROTECTED == 'true'"),
)
REVERSALS = (
    ("the digest", "inputs.approved_sha256 != ''", "inputs.approved_sha256 == ''"),
    ("manual dispatch", "github.event_name == 'workflow_dispatch'", "github.event_name != 'workflow_dispatch'"),
    ("main only", "github.ref == 'refs/heads/main'", "github.ref != 'refs/heads/main'"),
    ("protection confirmation", "vars.RELEASE_ENVIRONMENTS_PROTECTED == 'true'", "vars.RELEASE_ENVIRONMENTS_PROTECTED != 'true'"),
)


class WorkflowTests(unittest.TestCase):
    # Intent: pin actions, contents read, separate authorized publisher, timeouts, short retention,
    # no automatic release, never run proposed code with write access.
    def docs(self):
        return {
            p.name: yaml.safe_load(p.read_text())
            for p in (ROOT / ".github/workflows").glob("*.yml")
        }

    def test_real_workflows_pass_and_release_is_manual_with_gated_writers(self):
        self.assertEqual(workflows.check_all(ROOT), [])
        release_doc = self.docs()["release.yml"]
        self.assertEqual(set(release_doc.get("on", release_doc.get(True))), {"workflow_dispatch"})
        jobs = release_doc["jobs"]
        self.assertEqual([j for j, v in jobs.items() if v.get("permissions")], ["stage", "publish"])
        self.assertEqual((jobs["stage"]["environment"], jobs["publish"]["environment"]), ("release", "release-publish"))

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
            "environment in a check job": ("ci.yml", mutate(ci, lambda d: d["jobs"]["checks"].__setitem__("environment", "release"))),
            "no timeout": ("ci.yml", mutate(ci, lambda d: d["jobs"]["checks"].pop("timeout-minutes"))),
            "floating runner": ("ci.yml", mutate(ci, lambda d: d["jobs"]["checks"].__setitem__("runs-on", "ubuntu-latest"))),
            "credentials persisted": ("ci.yml", mutate(ci, lambda d: step(d)["with"].__setitem__("persist-credentials", True))),
            "long retention": ("ci.yml", mutate(ci, lambda d: step(d, index=3)["with"].__setitem__("retention-days", 90))),
            "script injection": ("ci.yml", mutate(ci, lambda d: step(d, index=2).__setitem__("run", "echo ${{ github.event.pull_request.title }}"))),
            "secrets in checks": ("ci.yml", mutate(ci, lambda d: step(d, index=2)["env"].__setitem__("T", "${{ secrets.TOKEN }}"))),
            "release on push": ("release.yml", mutate(rel, lambda d: d.__setitem__("on", {"push": {"tags": ["v*"]}}))),
            "release on dispatch and push": ("release.yml", mutate(rel, lambda d: d.__setitem__("on", {"workflow_dispatch": None, "push": None}))),
            "stage without environment": ("release.yml", mutate(rel, lambda d: d["jobs"]["stage"].pop("environment"))),
            "stage with a made-up environment": ("release.yml", mutate(rel, lambda d: d["jobs"]["stage"].__setitem__("environment", "anything"))),
            "publish reusing the stage approval": ("release.yml", mutate(rel, lambda d: d["jobs"]["publish"].__setitem__("environment", "release"))),
            "publish without needs": ("release.yml", mutate(rel, lambda d: d["jobs"]["publish"].pop("needs"))),
            "publish needing the wrong job": ("release.yml", mutate(rel, lambda d: d["jobs"]["publish"].__setitem__("needs", "verify"))),
            "writer without a digest and protection gate": ("release.yml", mutate(rel, lambda d: d["jobs"]["stage"].pop("if"))),
            "writer without a digest in its gate": ("release.yml", mutate(rel, lambda d: d["jobs"]["stage"].__setitem__("if", "vars.RELEASE_ENVIRONMENTS_PROTECTED == 'true'"))),
            "writer without the protection variable": ("release.yml", mutate(rel, lambda d: d["jobs"]["stage"].__setitem__("if", "inputs.approved_sha256 != ''"))),
            **{
                f"{job}: writer condition without {name}": ("release.yml", mutate(rel, lambda d, a=part, job=job: d["jobs"][job].__setitem__("if", d["jobs"][job]["if"].replace(a, "true"))))
                for job in ("stage", "publish")
                for name, part in CLAUSES
            },
            **{
                f"{job}: writer condition with {name} reversed": ("release.yml", mutate(rel, lambda d, a=part, b=flipped, job=job: d["jobs"][job].__setitem__("if", d["jobs"][job]["if"].replace(a, b))))
                for job in ("stage", "publish")
                for name, part, flipped in REVERSALS
            },
            "writer condition joined with or": ("release.yml", mutate(rel, lambda d: d["jobs"]["stage"].__setitem__("if", d["jobs"]["stage"]["if"].replace("&& github.ref", "|| github.ref")))),
            "verify job can write": ("release.yml", mutate(rel, lambda d: d["jobs"]["verify"].__setitem__("permissions", {"contents": "write"}))),
            "post-publication job can write": ("release.yml", mutate(rel, lambda d: d["jobs"]["verify-published"].__setitem__("permissions", {"contents": "write"}))),
        }
        for name, (file, doc) in cases.items():
            with self.subTest(name):
                self.assertTrue(workflows.check_workflow(file, doc), name)

    def test_every_workflow_file_is_checked_and_only_release_yml_is_privileged(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp) / ".github/workflows"
            folder.mkdir(parents=True)
            shutil.copy(ROOT / ".github/workflows/ci.yml", folder / "ci.yml")
            self.assertEqual(workflows.check_all(Path(tmp)), [])
            rogue = (ROOT / ".github/workflows/release.yml").read_text()
            for name in ("rogue.yaml", "my-release.yml"):
                shutil.copy(ROOT / ".github/workflows/release.yml", folder / name)
                self.assertTrue(workflows.check_all(Path(tmp)), name)
                (folder / name).unlink()
            (folder / "unpinned.yaml").write_text(
                rogue.replace("actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1", "actions/checkout@v4")
            )
            self.assertTrue(any("unpinned.yaml" in e for e in workflows.check_all(Path(tmp))))


class FakeGh:
    """GitHub stand-in with release state; records every call so tests can prove no write happened."""

    def __init__(self, commit, tags=(), private=True, mutable=False, tamper=False, tag_error=None,
                 main="identical", signed=True, releases=(), locked=True, reviewers=True, lock_error=None):
        self.commit, self.private, self.mutable, self.tamper = commit, private, mutable, tamper
        self.tag_error, self.main, self.signed = tag_error, main, signed
        self.locked, self.reviewers, self.lock_error = locked, reviewers, lock_error
        self.tags = {t: commit for t in tags}
        self.releases = list(releases)  # {"id", "tag", "draft", "target", "assets", "notes"}
        self.calls = []
        self.next_id = 40

    @property
    def writes(self):
        return [c for c in self.calls if c[:2] == ["release", "create"] or "PATCH" in c]

    def release(self, tag):
        return next(r for r in self.releases if r["tag"] == tag)

    def __call__(self, args):
        self.calls.append(args)
        verb = args[:2]
        if args[0] == "api" and args[1] == f"repos/{REPO}":
            return 0, json.dumps({"private": self.private}), ""
        if args[0] == "api" and args[1] in (f"repos/{REPO}/immutable-releases", f"repos/{REPO}/environments/release", f"repos/{REPO}/environments/release-publish"):
            if self.lock_error:
                return 1, "", self.lock_error
            if args[1].endswith("immutable-releases"):
                return 0, str(self.locked).lower() + "\n", ""
            return 0, ("required_reviewers,branch_policy" if self.reviewers else "branch_policy") + "\n", ""
        if args[0] == "api" and "/git/ref/tags/" in args[1]:
            tag = args[1].rsplit("/", 1)[1]
            if self.tag_error:
                return 1, "", self.tag_error
            if tag in self.tags:
                return 0, json.dumps({"object": {"sha": self.tags[tag]}}), ""
            return 1, "", "gh: Not Found (HTTP 404)"
        if args[:2] == ["api", "--paginate"]:
            tag = re.search(r'tag_name == "([^"]+)"', args[4]).group(1)
            found = [r for r in self.releases if r["tag"] == tag]
            if "| .id" in args[4]:
                return 0, "".join(f"{r['id']}\n" for r in found), ""
            return 0, "".join(("draft" if r["draft"] else "published") + "\n" for r in found), ""
        if args[0] == "api" and "/compare/" in args[1]:
            return 0, self.main + "\n", ""
        if args[0] == "api" and "/releases/tags/" in args[1]:
            r = self.release(args[1].rsplit("/", 1)[1])
            return 0, json.dumps({"draft": r["draft"], "immutable": not self.mutable}), ""
        if args[0] == "api" and re.fullmatch(rf"repos/{REPO}/releases/\d+", args[1]):
            found = [r for r in self.releases if str(r["id"]) == args[1].rsplit("/", 1)[1]]
            if not found:
                return 1, "", "gh: Not Found (HTTP 404)"
            r = found[0]
            return 0, json.dumps({"id": r["id"], "tag_name": r["tag"], "draft": r["draft"], "target_commitish": r["target"]}), ""
        if args[:3] == ["api", "--method", "PATCH"]:
            r = next(r for r in self.releases if str(r["id"]) == args[3].rsplit("/", 1)[1])
            r["draft"] = False
            self.tags[r["tag"]] = r["target"]
            return 0, "", ""
        if verb == ["release", "create"]:
            assets = {Path(a).name: Path(a).read_bytes() for a in args[3 : args.index("--repo")]}
            self.next_id += 1
            self.releases.append({
                "id": self.next_id, "tag": args[2], "draft": True, "assets": assets,
                "target": args[args.index("--target") + 1],
                "notes": Path(args[args.index("--notes-file") + 1]).read_text(),
            })
            return 0, "", ""
        if verb == ["release", "download"]:
            directory = Path(args[args.index("--dir") + 1])
            for name, data in self.release(args[2])["assets"].items():
                if self.tamper and name.endswith(".tar.gz"):
                    data = data + b"x"
                (directory / name).write_bytes(data)
            return 0, "", ""
        if verb[0] == "release" and verb[1] in ("verify", "verify-asset"):
            return (0, "", "") if self.signed else (1, "", "no valid attestation")
        raise AssertionError(f"unexpected gh call {args}")


class ReleaseTests(TempCase):
    # Intent: prove rejection of incorrect versions, missing assets, reused tags, untrusted writes
    # and publication without approval; rehearse without publishing; draft checked before a second
    # approval; verification after publication of signatures and the approved bytes.
    def setUp(self):
        super().setUp()
        changelog = self.repo / "CHANGELOG.md"
        self.assertIn("[0.3.0] - 2026-01-03", changelog.read_text())
        self.assets = self.tmp / "dist"
        archive.build(self.repo, self.assets, FIXVER)
        self.digest, self.manifest = archive.verify_assets(self.assets, FIXVER)
        self.commit = head(self.repo)
        self.args = dict(
            root=self.repo, version=FIXVER, assets=self.assets, event="workflow_dispatch",
            ref="refs/heads/main", repo=REPO, commit=self.commit,
        )
        self.approval = dict(approved_sha256=self.digest)

    def gh(self, **kwargs):
        return FakeGh(self.commit, **kwargs)

    def stage(self, gh, **override):
        return release.stage(**{**self.args, **self.approval, **override}, gh=gh)

    def publish(self, gh, release_id=None, **override):
        if release_id is None:
            release_id = str(gh.release(f"v{FIXVER}")["id"]) if gh.releases else "99"
        return release.publish(**{**self.args, **self.approval, **override}, release_id=release_id, gh=gh)

    def test_rehearsal_passes_guards_and_never_writes(self):
        gh = self.gh()
        digest, _manifest = release.preflight(gh=gh, **self.args)
        self.assertEqual(digest, self.digest)
        self.assertEqual(gh.writes, [])

    def test_staging_is_refused_without_approval_and_writes_nothing(self):
        cases = {
            "no approval": dict(approved_sha256=""),
            "malformed approval": dict(approved_sha256="abc"),
            "approval for other bytes": dict(approved_sha256="0" * 64),
        }
        for name, change in cases.items():
            with self.subTest(name):
                gh = self.gh()
                with self.assertRaises(release.Refused):
                    self.stage(gh, **change)
                self.assertEqual(gh.writes, [], name)

    def test_unreleased_changelog_blocks_staging(self):
        gh = self.gh()
        path = self.repo / "CHANGELOG.md"
        path.write_text(path.read_text().replace("[0.3.0] - 2026-01-03", "[0.3.0] - Unreleased"))
        with self.assertRaisesRegex(release.Refused, "Unreleased"):
            self.stage(gh)
        self.assertEqual(gh.writes, [])

    def test_untrusted_events_and_refs_are_refused_before_any_call(self):
        for override in (
            dict(event="pull_request"), dict(event="push"), dict(event="pull_request_target"),
            dict(ref="refs/pull/7/merge"), dict(ref="refs/heads/feature"), dict(ref="refs/tags/v0.3.0"),
        ):
            with self.subTest(override):
                gh = self.gh()
                with self.assertRaises(release.Refused):
                    self.stage(gh, **override)
                self.assertEqual(gh.calls, [])

    def test_incorrect_version_is_refused(self):
        for version in ("9.9.9", "0.3", "v0.3.0"):
            with self.subTest(version):
                with self.assertRaisesRegex(release.Refused, "does not match version|not a stable"):
                    release.preflight(gh=self.gh(), **{**self.args, "version": version})

    def test_metadata_that_no_longer_agrees_with_the_tag_is_refused(self):
        path = self.repo / "pyproject.toml"
        path.write_text(path.read_text().replace(f'version = "{FIXVER}"', 'version = "0.3.1"'))
        with self.assertRaisesRegex(release.Refused, "disagree|CHANGELOG"):
            release.preflight(gh=self.gh(), **self.args)

    def test_missing_asset_is_refused(self):
        (self.assets / "SHA256SUMS").unlink()
        with self.assertRaisesRegex(release.Refused, "SHA256SUMS"):
            release.preflight(gh=self.gh(), **self.args)

    def test_reused_tag_existing_release_and_unverifiable_state_are_refused(self):
        draft = dict(tag=f"v{FIXVER}", draft=True, target=self.commit, assets={}, notes="")
        for name, gh, pattern in (
            ("tag exists", self.gh(tags={f"v{FIXVER}"}), "already exists"),
            ("draft exists", self.gh(releases=[draft]), "existing releases"),
            ("published release exists", self.gh(releases=[{**draft, "draft": False}]), "existing releases"),
            ("tag lookup fails", self.gh(tag_error="gh: HTTP 502"), "cannot verify"),
        ):
            with self.subTest(name):
                with self.assertRaisesRegex(release.Refused, pattern):
                    release.preflight(gh=gh, **self.args)

    def test_a_public_repository_can_be_released_and_verified(self):
        # Intent: "tools/release.py must accept a public repository instead of requiring a private one".
        gh = self.published(private=False)
        self.verify(gh)

    def test_the_commit_must_be_on_main(self):
        for status in ("behind", "diverged"):
            with self.subTest(status):
                with self.assertRaisesRegex(release.Refused, "not on main"):
                    release.preflight(gh=self.gh(main=status), **self.args)

    def test_one_commit_is_bound_across_checkout_archive_and_target(self):
        other = "f" * 40
        for override, pattern in (
            (dict(commit=other), "not the commit being released"),
            (dict(commit="abc123"), "40-character"),
        ):
            with self.subTest(override):
                with self.assertRaisesRegex(release.Refused, pattern):
                    release.preflight(gh=self.gh(), **{**self.args, **override})
        # A checkout that moved after the archive was built no longer matches the archive.
        (self.repo / "README.md").write_text("later\n")
        commit_all(self.repo)
        with self.assertRaisesRegex(release.Refused, "different commit"):
            release.preflight(gh=self.gh(), **{**self.args, "commit": head(self.repo)})

    def test_staging_creates_only_a_draft_with_the_tested_bytes_and_full_notes(self):
        gh = self.gh()
        fingerprints = self.stage(gh)
        self.assertEqual([c[1] for c in gh.writes], ["create"])
        self.assertEqual(fingerprints["release_id"], str(gh.release(f"v{FIXVER}")["id"]))
        create = gh.writes[0]
        self.assertIn("--draft", create)
        self.assertEqual(create[create.index("--target") + 1], self.commit)
        draft = gh.release(f"v{FIXVER}")
        self.assertTrue(draft["draft"])
        self.assertNotIn(f"v{FIXVER}", gh.tags)
        self.assertEqual(fingerprints[ARCHIVE], self.digest)
        self.assertEqual(fingerprints["target"], self.commit)
        for fact in (self.commit, self.digest, "Prerequisites", "Rollback", "Migration", "tools/check.sh", "Fixture feature"):
            self.assertIn(fact, draft["notes"])
        self.assertNotIn("Pending work", draft["notes"])

    def test_writing_needs_current_locking_and_reviewer_protection(self):
        cases = {
            "immutable releases off": dict(locked=False),
            "environment without reviewers": dict(reviewers=False),
            "settings unreadable": dict(lock_error="gh: HTTP 403"),
        }
        for name, state in cases.items():
            with self.subTest(name):
                gh = self.gh(**state)
                with self.assertRaisesRegex(release.Refused, "operator fallback"):
                    self.stage(gh)
                self.assertEqual(gh.writes, [])
        gh = self.gh()
        self.stage(gh)
        gh.locked = False  # disabled after staging: publication must notice
        with self.assertRaisesRegex(release.Refused, "operator fallback"):
            self.publish(gh)
        self.assertEqual([c for c in gh.calls if "PATCH" in c], [])

    def test_publishing_needs_the_staged_draft_and_locks_exactly_that_id(self):
        gh = self.gh()
        with self.assertRaisesRegex(release.Refused, "existing releases"):
            self.publish(gh)  # nothing staged
        self.assertEqual(gh.writes, [])
        fingerprints = self.stage(gh)
        self.publish(gh, fingerprints["release_id"])
        patch = [c for c in gh.calls if "PATCH" in c]
        self.assertEqual(len(patch), 1)
        self.assertIn(f"repos/{REPO}/releases/{fingerprints['release_id']}", patch[0])
        self.assertFalse(gh.release(f"v{FIXVER}")["draft"])
        self.assertEqual(gh.tags[f"v{FIXVER}"], self.commit)
        with self.assertRaisesRegex(release.Refused, "already exists"):
            self.publish(gh, fingerprints["release_id"])

    def test_publishing_refuses_a_draft_that_is_not_the_staged_one(self):
        other = self.tmp / "other"
        other_repo = make_repo(self.tmp / "other-repo")
        (other_repo / "README.md").write_text("another build\n")
        commit_all(other_repo)
        archive.build(other_repo, other, FIXVER)  # internally consistent, but not the tested bytes
        replacement = {p.name: p.read_bytes() for p in other.iterdir()}
        for name, change, pattern in (
            ("tampered asset", lambda r: r["assets"].__setitem__(ARCHIVE, r["assets"][ARCHIVE] + b"x"), "byte-identical"),
            ("extra asset", lambda r: r["assets"].__setitem__("extra.bin", b"x"), "byte-identical"),
            ("self-consistent replacement bytes", lambda r: r.__setitem__("assets", replacement), "byte-identical"),
            ("other target", lambda r: r.__setitem__("target", "e" * 40), "not a draft targeting"),
        ):
            with self.subTest(name):
                gh = self.gh()
                self.stage(gh)
                change(gh.release(f"v{FIXVER}"))
                with self.assertRaisesRegex(release.Refused, pattern):
                    self.publish(gh)
                self.assertEqual([c for c in gh.calls if "PATCH" in c], [])
        # A different release's id, even a draft, is not the staged draft for this tag.
        gh = self.gh()
        self.stage(gh)
        gh.releases.append(dict(id=77, tag="v9.9.9", draft=True, target=self.commit, assets={}, notes=""))
        with self.assertRaisesRegex(release.Refused, "not the staged draft"):
            self.publish(gh, "77")
        self.assertEqual([c for c in gh.calls if "PATCH" in c], [])
        # A draft recreated after approval has a new id and is not the one that was approved.
        gh = self.gh()
        approved = self.stage(gh)["release_id"]
        gh.releases.clear()
        self.stage(gh)
        with self.assertRaisesRegex(release.Refused, "not the staged draft|cannot verify the staged draft"):
            self.publish(gh, approved)
        self.assertEqual([c for c in gh.calls if "PATCH" in c], [])

    def published(self, **kwargs):
        gh = self.gh(**kwargs)
        staged = self.stage(gh)
        self.publish(gh, staged["release_id"])
        gh.calls.clear()
        return gh

    def verify(self, gh, **override):
        arguments = dict(version=FIXVER, repo=REPO, approved_sha256=self.digest, commit=self.commit)
        release.verify_published(**{**arguments, **override}, gh=gh)

    def test_post_publication_verification_accepts_the_approved_release(self):
        gh = self.published()
        keep = self.tmp / "kept"
        self.verify(gh, keep=keep)
        self.assertEqual(sorted(p.name for p in keep.iterdir()), sorted([ARCHIVE, "MANIFEST.json", "SHA256SUMS"]))
        verified = [c for c in gh.calls if c[:2] == ["release", "verify-asset"]]
        self.assertEqual(len(verified), 3)
        self.assertIn(["release", "verify", f"v{FIXVER}", "--repo", REPO], gh.calls)

    def test_post_publication_verification_rejects_untrusted_releases(self):
        cases = {
            "tampered download": (dict(tamper=True), {}),
            "mutable release": (dict(mutable=True), {}),
            "unsigned": (dict(signed=False), {}),
            "other approved bytes": ({}, dict(approved_sha256="0" * 64)),
            "tag moved to another commit": (dict(tags={f"v{FIXVER}": "e" * 40}), {}),
            "tag at another commit": ({}, dict(commit="e" * 40)),
        }
        for name, (state, override) in cases.items():
            with self.subTest(name):
                gh = self.published()
                for key, value in state.items():
                    getattr(gh, key).update(value) if isinstance(value, dict) else setattr(gh, key, value)
                with self.assertRaises((release.Refused, archive.ArchiveError)):
                    self.verify(gh, **override)

    def test_rehearsal_cli_end_to_end_with_recording_gh(self):
        log = self.tmp / "gh.log"
        env = {**os.environ, "FAKE_GH_LOG": str(log), "PATH": f"{ROOT / 'tests/standin'}:{os.environ['PATH']}"}
        tool = [sys.executable, str(self.repo / "tools/release.py")]
        argv = ["--version", FIXVER, "--repo", REPO, "--assets", str(self.assets),
                "--event", "workflow_dispatch", "--ref", "refs/heads/main", "--commit", self.commit]

        def run(command, **extra):
            return subprocess.run([*tool, command, *argv], env={**env, **extra}, capture_output=True, text=True)

        ok = run("preflight")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn(self.digest, ok.stdout)
        refused = run("stage")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("approved archive sha256", refused.stderr)
        reused = run("preflight", FAKE_GH_TAGS=f"v{FIXVER}")
        self.assertEqual(reused.returncode, 1)
        self.assertIn("already exists", reused.stderr)
        self.assertNotRegex(log.read_text(), r"(?m)^release ")


class NetGuardTests(unittest.TestCase):
    # Intent: the approved loopback-only gate for tests. The real socket calls are replaced by
    # recorders beneath the guard, so a broken guard records a call instead of reaching a network.
    PRELUDE = (
        "import socket, runpy, sys\n"
        "seen = []\n"
        "socket.socket.connect = lambda self, address: seen.append(('connect', address))\n"
        "socket.socket.connect_ex = lambda self, address: seen.append(('connect_ex', address)) or 0\n"
        "socket.socket.sendto = lambda self, data, address: seen.append(('sendto', address))\n"
        "socket.getaddrinfo = lambda host, *a, **k: seen.append(('resolve', host)) or []\n"
        f"runpy.run_path({str(ROOT / 'tools/netguard/sitecustomize.py')!r})\n"
    )

    def attempt(self, call):
        code = self.PRELUDE + (
            "try:\n"
            f" {call}\n"
            "except OSError as e:\n"
            " print('refused', e)\n"
            "print('seen', seen)\n"
        )
        result = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_outside_addresses_and_names_are_refused_before_reaching_the_socket(self):
        for call in (
            "socket.socket().connect(('192.0.2.1', 80))",
            "socket.socket().connect_ex(('203.0.113.9', 443))",
            "socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b'x', ('198.51.100.7', 53))",
            "socket.getaddrinfo('example.com', 80)",
            "socket.socket(socket.AF_INET6).connect(('2001:db8::1', 80, 0, 0))",
        ):
            with self.subTest(call):
                out = self.attempt(call)
                self.assertIn("netguard", out)
                self.assertIn("seen []", out)

    def test_loopback_and_local_names_pass_through(self):
        out = self.attempt("socket.socket().connect(('127.0.0.1', 8080)); socket.socket().connect(('localhost', 80)); socket.socket(socket.AF_INET6).connect(('::1', 80, 0, 0))")
        self.assertNotIn("refused", out)
        self.assertEqual(out.count("connect"), 3)


class IsolationEntryTests(unittest.TestCase):
    # Intent: the approved isolated gate carries no inherited token or account variable into
    # the process tree, on the entry every script uses. Harmless sentinels stand in for real tokens.
    def test_entry_drops_inherited_variables_and_keeps_gate_variables(self):
        if subprocess.run(["unshare", "--net", "--map-root-user", "true"], capture_output=True).returncode:
            self.skipTest("unprivileged network namespaces are unavailable here")
        env = {**os.environ, "LA_SENTINEL_TOKEN": "sentinel", "GH_TOKEN": "sentinel", "CI": "true", "CHECK_DIST_DIR": "/a b/dist"}
        result = subprocess.run(
            ["sh", str(ROOT / "tools/isolate.sh"), "sh", "-c",
             'echo "${LA_SENTINEL_TOKEN-unset}|${GH_TOKEN-unset}|${CI-unset}|${CHECK_DIST_DIR-unset}|${HOME-unset}"'],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "unset|unset|true|/a b/dist|unset")


if __name__ == "__main__":
    unittest.main()
